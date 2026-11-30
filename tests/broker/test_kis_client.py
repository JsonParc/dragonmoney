import httpx
import pytest

from kis_fake import FakeKis
from stockbot.broker.kis_client import (
    LIVE_URL, MOCK_URL, KisApiError, KisAuthError, KisClient, KisRateLimited, KisSchemaError, KisTimeout,
)
from stockbot.secrets_filter import redact

PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
ORDER = "/uapi/overseas-stock/v1/trading/order"
T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def make(env="live", account="12345678-01"):
    clock = Clock()
    fake = FakeKis(now=clock)
    sleeps: list[float] = []
    c = KisClient(env, "APPKEY-1234567890", "APPSECRET-1234567890", account,
                  client=httpx.Client(transport=fake.transport), clock=clock, sleep=sleeps.append)
    fake.set("GET", PATH, body={"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "ok", "output1": []})
    fake.set("POST", ORDER, body={"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "ok", "output": {"ODNO": "1"}})
    return c, fake, clock, sleeps


def test_token_issued_once_and_reused():
    c, fake, *_ = make()
    c.get(PATH, "TTTS3012R", {})
    c.get(PATH, "TTTS3012R", {})
    assert fake.token_issues == 1
    assert fake.token_calls[0]["grant_type"] == "client_credentials"


def test_token_refreshed_before_expiry():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t = T0 + 86400 - 4 * 60
    c.get(PATH, "TTTS3012R", {})
    assert fake.token_issues == 2


def test_token_not_refreshed_well_before_expiry():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t = T0 + 86400 - 6 * 60
    c.get(PATH, "TTTS3012R", {})
    assert fake.token_issues == 1


def test_token_issue_never_more_than_once_per_minute():
    c, fake, clock, _ = make()
    fake.token_fails = True
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.token_calls) == 1
    clock.t += 61
    fake.token_fails = False
    c.get(PATH, "TTTS3012R", {})
    assert len(fake.token_calls) == 2


def test_token_registered_as_secret():
    c, fake, *_ = make()
    c.get(PATH, "TTTS3012R", {})
    assert redact(fake.issued_token) == "***"
    assert redact("APPKEY-1234567890 APPSECRET-1234567890") == "*** ***"


def test_mock_tr_id_prefix():
    assert KisClient("mock", "k" * 10, "s" * 10, "1234567801").tr("TTTT1002U") == "VTTT1002U"
    assert KisClient("live", "k" * 10, "s" * 10, "1234567801").tr("TTTT1002U") == "TTTT1002U"


def test_account_parsing():
    a = KisClient("live", "k" * 10, "s" * 10, "12345678-01")
    b = KisClient("live", "k" * 10, "s" * 10, "1234567801")
    assert (a.cano, a.acnt_prdt_cd) == (b.cano, b.acnt_prdt_cd) == ("12345678", "01")
    for bad in ("", "1234567", "12345678-1", "abcdefgh-01", "12345678-012"):
        with pytest.raises(ValueError):
            KisClient("live", "k" * 10, "s" * 10, bad)


@pytest.mark.parametrize("env,base", [("live", LIVE_URL), ("mock", MOCK_URL)])
def test_env_bound_base_url(env, base):
    c, fake, *_ = make(env)
    c.get(PATH, "TTTS3012R", {})
    c.post(ORDER, "TTTT1002U", {"x": 1})
    assert fake.calls and all(call.url.startswith(base) for call in fake.calls)


def test_required_headers_present():
    c, fake, *_ = make()
    c.get(PATH, "TTTS3012R", {"A": "1"})
    c.post(ORDER, "TTTT1002U", {})
    for call in fake.calls:
        h = call.headers
        assert h["appkey"] == "APPKEY-1234567890"
        assert h["appsecret"] == "APPSECRET-1234567890"
        assert h["authorization"] == f"Bearer {fake.issued_token}"
        assert h["tr_id"] and h["custtype"] == "P"
    assert fake.calls[0].params == {"A": "1"}


def test_rate_limited_read_retries_then_succeeds():
    c, fake, _, sleeps = make()
    fake.fail_next(PATH, "rate")
    body, _ = c.get(PATH, "TTTS3012R", {})
    assert body["rt_cd"] == "0"
    assert 1 in sleeps


def test_rate_limited_read_gives_up_after_three_retries():
    c, fake, _, sleeps = make()
    for _ in range(4):
        fake.fail_next(PATH, "rate")
    with pytest.raises(KisRateLimited):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.calls) == 4
    assert [s for s in sleeps if s >= 1] == [1, 2, 4]


def test_auth_error_refreshes_token_once():
    c, fake, *_ = make()
    fake.fail_next(PATH, "auth")
    c.get(PATH, "TTTS3012R", {})
    assert fake.token_issues == 2


def test_auth_error_twice_raises():
    c, fake, *_ = make()
    fake.fail_next(PATH, "auth")
    fake.fail_next(PATH, "auth")
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.calls) == 2


def test_post_timeout_raises_kis_timeout_and_is_not_retried():
    c, fake, *_ = make()
    fake.fail_next(ORDER, "timeout")
    with pytest.raises(KisTimeout):
        c.post(ORDER, "TTTT1002U", {})
    assert len(fake.calls_to(ORDER)) == 1


def test_post_rate_limit_not_retried():
    c, fake, *_ = make()
    fake.fail_next(ORDER, "rate")
    with pytest.raises(KisRateLimited):
        c.post(ORDER, "TTTT1002U", {})
    assert len(fake.calls_to(ORDER)) == 1


def test_post_auth_error_not_retried():
    c, fake, *_ = make()
    fake.fail_next(ORDER, "auth")
    with pytest.raises(KisAuthError):
        c.post(ORDER, "TTTT1002U", {})
    assert len(fake.calls_to(ORDER)) == 1


def test_api_error_carries_codes():
    c, fake, *_ = make()
    fake.set("POST", ORDER, body={"rt_cd": "1", "msg_cd": "APBK0919", "msg1": "bad qty"})
    with pytest.raises(KisApiError) as ei:
        c.post(ORDER, "TTTT1002U", {})
    assert ei.value.msg_cd == "APBK0919" and ei.value.msg == "bad qty"


def test_paging_follows_tr_cont():
    c, fake, *_ = make()
    p = "/paged"
    fake.queue("GET", p, "TR1", body={"rt_cd": "0", "output1": [{"i": 1}], "ctx_area_fk200": "F1", "ctx_area_nk200": "N1"},
               headers={"tr_cont": "M"})
    fake.queue("GET", p, "TR1", body={"rt_cd": "0", "output1": [{"i": 2}], "ctx_area_fk200": "F2", "ctx_area_nk200": "N2"},
               headers={"tr_cont": "M"})
    fake.queue("GET", p, "TR1", body={"rt_cd": "0", "output1": [{"i": 3}]}, headers={"tr_cont": "D"})
    rows = c.get_all(p, "TR1", {"CANO": "1"})
    assert [r["i"] for r in rows] == [1, 2, 3]
    first, second, third = fake.calls_to(p)
    assert "tr_cont" not in first.headers or first.headers["tr_cont"] == ""
    assert second.headers["tr_cont"] == "N" and third.headers["tr_cont"] == "N"
    assert (second.params["CTX_AREA_FK200"], second.params["CTX_AREA_NK200"]) == ("F1", "N1")
    assert (third.params["CTX_AREA_FK200"], third.params["CTX_AREA_NK200"]) == ("F2", "N2")
    assert third.params["CANO"] == "1"


def test_paging_stops_at_max_pages():
    c, fake, *_ = make()
    fake.set("GET", "/loop", "TR1", body={"rt_cd": "0", "output1": [{"i": 1}]}, headers={"tr_cont": "M"})
    assert len(c.get_all("/loop", "TR1", {}, max_pages=3)) == 3
    assert len(fake.calls_to("/loop")) == 3


def test_non_json_body_is_schema_error():
    c, fake, *_ = make()
    fake.set("GET", PATH, text="<html>oops</html>")
    with pytest.raises(KisSchemaError):
        c.get(PATH, "TTTS3012R", {})


def test_http500_non_json_is_schema_error():
    c, fake, *_ = make()
    fake.fail_next(PATH, "http500")
    with pytest.raises(KisSchemaError):
        c.get(PATH, "TTTS3012R", {})


def test_pacing_between_calls():
    c, fake, _, sleeps = make("mock")
    c.get(PATH, "TTTS3012R", {})
    assert sleeps == []
    c.get(PATH, "TTTS3012R", {})
    assert sleeps and max(sleeps) >= 0.5


def test_pacing_not_needed_after_gap():
    c, fake, clock, sleeps = make("mock")
    c.get(PATH, "TTTS3012R", {})
    clock.t += 1.0
    c.get(PATH, "TTTS3012R", {})
    assert sleeps == []


def test_error_text_is_redacted():
    c, fake, *_ = make()
    fake.set("POST", ORDER, body={"rt_cd": "1", "msg_cd": "X1", "msg1": "bad APPSECRET-1234567890"})
    with pytest.raises(KisApiError) as ei:
        c.post(ORDER, "TTTT1002U", {})
    assert "APPSECRET-1234567890" not in str(ei.value) and "APPSECRET-1234567890" not in ei.value.msg
