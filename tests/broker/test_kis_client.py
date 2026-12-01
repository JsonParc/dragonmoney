import threading

import httpx
import pytest

from kis_fake import FakeKis
from stockbot.broker.kis_client import (
    LIVE_URL, MOCK_URL, KisApiError, KisAuthError, KisClient, KisRateLimited, KisSchemaError, KisTimeout,
    KisTransientError,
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
    fake.token_fails = True  # 500: temporary trouble (I2), still at most one issuance a minute
    with pytest.raises(KisTransientError):
        c.get(PATH, "TTTS3012R", {})
    with pytest.raises(KisTransientError):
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


@pytest.mark.parametrize("tr,mock", [
    ("JTTT1002U", "VTTT1002U"), ("CTRP6504R", "VTRP6504R"), ("TTTS3012R", "VTTS3012R"), ("HHDFS00000300", "HHDFS00000300"),
])
def test_mock_tr_prefix_rules(tr, mock):
    assert KisClient("mock", "k" * 10, "s" * 10, "1234567801").tr(tr) == mock
    assert KisClient("live", "k" * 10, "s" * 10, "1234567801").tr(tr) == tr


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
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t += 61
    fake.fail_next(PATH, "auth")
    c.get(PATH, "TTTS3012R", {})
    assert fake.token_issues == 2


def test_auth_error_within_60s_of_issuance_raises_without_hitting_token_endpoint():
    c, fake, *_ = make()
    fake.fail_next(PATH, "auth")
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.token_calls) == 1


def test_token_inside_refresh_margin_does_not_reissue_every_call():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t = T0 + 86400 - 4 * 60
    c.get(PATH, "TTTS3012R", {})  # reissue (gap long past)
    fake.token_ttl_s = 120  # next token is already inside the margin
    clock.t += 61
    c.get(PATH, "TTTS3012R", {})
    n = len(fake.token_calls)
    c.get(PATH, "TTTS3012R", {})
    c.get(PATH, "TTTS3012R", {})
    assert len(fake.token_calls) == n


def test_auth_error_twice_raises():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t += 61
    fake.fail_next(PATH, "auth")
    fake.fail_next(PATH, "auth")
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.calls) == 3  # initial call + two rejected attempts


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
    with pytest.raises(KisSchemaError):
        c.get_all("/loop", "TR1", {}, max_pages=3)
    assert len(fake.calls_to("/loop")) == 3


def test_non_json_body_is_schema_error():
    c, fake, *_ = make()
    fake.set("GET", PATH, text="<html>oops</html>")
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


def test_post_unusable_responses_are_unknown_outcome():
    cases = [
        dict(status=500, text="boom"),
        dict(status=200, text="<html>"),
        dict(status=502, body={"error": "bad gateway"}),
        dict(status=200, body=["not", "object"]),
        dict(status=200, body={"msg1": "no rt_cd"}),
        dict(status=500, body={"rt_cd": "1", "msg1": "no msg_cd"}),
    ]
    for kw in cases:
        c, fake, *_ = make()
        fake.set("POST", ORDER, **kw)
        with pytest.raises(KisTimeout):
            c.post(ORDER, "TTTT1002U", {})
        assert len(fake.calls_to(ORDER)) == 1, kw


def test_post_non_json_401_stays_auth_error():
    c, fake, *_ = make()
    fake.set("POST", ORDER, status=401, text="unauthorized")
    with pytest.raises(KisAuthError):
        c.post(ORDER, "TTTT1002U", {})


def test_get_all_raises_when_max_pages_truncates():
    c, fake, *_ = make()
    fake.set("GET", "/loop", "TR1", body={"rt_cd": "0", "output1": [{"i": 1}]}, headers={"tr_cont": "M"})
    with pytest.raises(KisSchemaError, match="truncated"):
        c.get_all("/loop", "TR1", {}, max_pages=3)


def test_stale_invalidate_keeps_newer_token():
    c, fake, clock, _ = make()
    old = c.token()
    clock.t += 61
    c._invalidate_token(old)
    new = c.token()
    assert new != old
    c._invalidate_token(old)  # another thread's stale failure
    assert c.token() == new
    assert fake.token_issues == 2


def test_concurrent_auth_errors_issue_at_most_one_new_token():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    clock.t += 61
    barrier = threading.Barrier(2)
    seen = {"n": 0}
    lock = threading.Lock()

    def handler(call):
        # reject whatever token was issued first, accept the refreshed one
        with lock:
            seen["n"] += 1
        if call.headers["authorization"].endswith("0001-abcdef"):
            return httpx.Response(401, json={"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "expired"})
        return (200, {"rt_cd": "0", "output1": []}, {})

    fake.set("GET", PATH, handler=handler)
    errors = []

    def run():
        try:
            barrier.wait(5)
            c.get(PATH, "TTTS3012R", {})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert not errors
    assert fake.token_issues == 2


# ---- I2: transient KIS trouble is not a schema/auth failure (final review I2) ----
def test_http500_non_json_on_read_is_transient_after_retries():
    from stockbot.broker.kis_client import KisTransientError
    c, fake, _, sleeps = make()
    fake.set("GET", PATH, status=500, text="Internal Server Error")
    with pytest.raises(KisTransientError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.calls_to(PATH)) == 3  # one call + two short retries
    assert sleeps.count(1) >= 1


def test_single_http500_on_read_is_retried_and_succeeds():
    c, fake, *_ = make()
    fake.fail_next(PATH, "http500")
    assert c.get(PATH, "TTTS3012R", {})[0]["rt_cd"] == "0"
    assert len(fake.calls_to(PATH)) == 2


def test_single_read_timeout_is_retried_and_succeeds():
    c, fake, *_ = make()
    fake.fail_next(PATH, "timeout")
    assert c.get(PATH, "TTTS3012R", {})[0]["rt_cd"] == "0"
    assert len(fake.calls_to(PATH)) == 2


def test_http502_json_without_rt_cd_on_read_is_transient():
    from stockbot.broker.kis_client import KisTransientError
    c, fake, *_ = make()
    fake.set("GET", PATH, status=502, body={"error": "bad gateway"})
    with pytest.raises(KisTransientError):
        c.get(PATH, "TTTS3012R", {})


def test_http200_html_on_read_stays_schema_error():
    c, fake, *_ = make()
    fake.set("GET", PATH, text="<html>changed</html>")
    with pytest.raises(KisSchemaError):
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.calls_to(PATH)) == 1  # not retried: the API itself looks different


def test_post_is_never_retried_on_transient_trouble():
    c, fake, *_ = make()
    fake.set("POST", ORDER, status=503, text="Service Unavailable")
    with pytest.raises(KisTimeout):
        c.post(ORDER, "TTTT1002U", {})
    assert len(fake.calls_to(ORDER)) == 1


def test_token_service_down_is_transient_not_auth():
    from stockbot.broker.kis_client import KisTransientError
    c, fake, clock, _ = make()
    fake.token_fails = True  # token endpoint answers 500
    with pytest.raises(KisTransientError):
        c.get(PATH, "TTTS3012R", {})
    with pytest.raises(KisTransientError):  # inside the 60 s gap: still transient, no new token call
        c.get(PATH, "TTTS3012R", {})
    assert len(fake.token_calls) == 1


def test_token_rejected_with_4xx_stays_auth_error():
    c, fake, *_ = make()
    fake._token = lambda request: httpx.Response(403, json={"error_code": "EGW00103"})  # noqa: SLF001
    with pytest.raises(KisAuthError):
        c.get(PATH, "TTTS3012R", {})


def test_failed_refresh_keeps_a_still_valid_token():
    c, fake, clock, _ = make()
    c.get(PATH, "TTTS3012R", {})
    old = fake.issued_token
    clock.t = T0 + 86400 - 4 * 60   # inside the refresh margin, token still valid for 4 min
    fake.token_fails = True
    body, _ = c.get(PATH, "TTTS3012R", {})  # refresh fails, the old token is used
    assert body["rt_cd"] == "0"
    assert fake.calls_to(PATH)[-1].headers["authorization"] == f"Bearer {old}"
    clock.t = T0 + 86400 + 1        # now really expired and the service is still down
    from stockbot.broker.kis_client import KisTransientError
    with pytest.raises(KisTransientError):
        c.get(PATH, "TTTS3012R", {})
