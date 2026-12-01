from datetime import datetime, timezone

import httpx
import pytest

from kis_fake import (
    BALANCE_PATH, PRESENT_PATH, QUOTE_PATH, FakeKis, balance_body, present_balance_body, quote_body,
)
from stockbot.broker.kis import KisBroker
from stockbot.broker.kis_client import KisAuthError, KisClient, KisError, KisSchemaError
from stockbot.settings_store import get_kv

T0 = 1_800_000_000.0
APP_KEY = "APPKEY-1234567890"


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def make(session_factory, name="kis_mock"):
    clock = Clock()
    fake = FakeKis(now=clock)
    c = KisClient("mock", APP_KEY, "APPSECRET-1234567890", "12345678-01",
                  client=httpx.Client(transport=fake.transport), clock=clock, sleep=lambda s: None)
    fake.set("GET", QUOTE_PATH, body=quote_body())
    fake.set("GET", BALANCE_PATH, body=balance_body([("AAPL", 3, "150.0", "187.25"), ("MSFT", 0, "0", "400")]))
    fake.set("GET", PRESENT_PATH, body=present_balance_body())
    b = KisBroker(c, session_factory, None, name,
                  now_fn=lambda: datetime.fromtimestamp(clock.t, timezone.utc))
    return b, fake, clock


def test_quote_parsed(session_factory):
    b, fake, _ = make(session_factory)
    q = b.get_quote("AAPL")
    assert (q.ticker, q.price, q.prev_close) == ("AAPL", 187.25, 185.0)
    call = fake.calls_to(QUOTE_PATH)[0]
    assert call.params["EXCD"] == "NAS" and call.params["SYMB"] == "AAPL"
    assert call.tr_id == "HHDFS00000300"


def test_unmapped_ticker_raises_without_request(session_factory):
    b, fake, _ = make(session_factory)
    with pytest.raises(KisError):
        b.get_quote("ZZZZNOPE")
    assert fake.calls_to(QUOTE_PATH) == []


def test_positions_and_cash(session_factory):
    b, _, _ = make(session_factory)
    pos = b.positions()
    assert list(pos) == ["AAPL"]
    assert (pos["AAPL"].qty, pos["AAPL"].avg_price, pos["AAPL"].last_price) == (3, 150.0, 187.25)
    assert b.cash() == 512.3
    assert b.equity() == pytest.approx(512.3 + 3 * 187.25)


def test_positions_cached(session_factory):
    b, fake, clock = make(session_factory)
    b.positions()
    clock.t += 29
    b.positions()
    assert len(fake.calls_to(BALANCE_PATH)) == 3  # one refresh = 3 mock exchanges
    clock.t += 2
    b.positions()
    assert len(fake.calls_to(BALANCE_PATH)) == 6


def test_missing_field_is_schema_error(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, body=quote_body(last=None))
    with pytest.raises(KisSchemaError):
        b.get_quote("AAPL")
    fake.set("GET", QUOTE_PATH, body=quote_body(last=""))
    with pytest.raises(KisSchemaError):
        b.get_quote("AAPL")


def test_check_success_records_kv(session_factory):
    b, _, _ = make(session_factory)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rep = b.check(now)
    assert rep.ok and rep.at == now
    assert any("$512.30" in ln for ln in rep.lines)
    with session_factory() as s:
        kv = get_kv(s, "kis_check_ok")
    assert kv["env"] == "kis_mock" and kv["at"] == now.isoformat()


def test_check_failure_reports_without_secrets(session_factory):
    b, fake, _ = make(session_factory)
    fake.token_fails = True
    rep = b.check(datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert rep.ok is False
    assert not any(APP_KEY in ln for ln in rep.lines)
    with session_factory() as s:
        assert get_kv(s, "kis_check_ok") is None


def test_balance_failure_raises_not_zero(session_factory):
    b, fake, clock = make(session_factory)
    b.positions()
    b.cash()
    clock.t += 31
    for _ in range(3):  # one call + two retries all fail
        fake.fail_next(BALANCE_PATH, "http500")
        fake.fail_next(PRESENT_PATH, "http500")
    with pytest.raises(KisError):
        b.positions()
    with pytest.raises(KisError):
        b.cash()


def test_mock_queries_every_exchange(session_factory):
    b, fake, _ = make(session_factory)
    per_ex = {"NASD": [("AAPL", 3, "150.0", "187.25")], "NYSE": [("KO", 5, "60", "62")], "AMEX": []}
    fake.set("GET", BALANCE_PATH, handler=lambda call: (200, balance_body(per_ex[call.params["OVRS_EXCG_CD"]]), {}))
    assert set(b.positions()) == {"AAPL", "KO"}
    assert [c.params["OVRS_EXCG_CD"] for c in fake.calls_to(BALANCE_PATH)] == ["NASD", "NYSE", "AMEX"]


def test_mock_one_exchange_failure_fails_whole_call(session_factory):
    b, fake, _ = make(session_factory)

    def h(call):
        if call.params["OVRS_EXCG_CD"] == "NYSE":
            return 500, {"rt_cd": "1", "msg_cd": "X", "msg1": "boom"}, {}
        return 200, balance_body([("AAPL", 3, "150.0", "187.25")]), {}
    fake.set("GET", BALANCE_PATH, handler=h)
    with pytest.raises(KisError):
        b.positions()


def test_live_queries_nasd_only(session_factory):
    clock = Clock()
    fake = FakeKis(now=clock)
    c = KisClient("live", APP_KEY, "APPSECRET-1234567890", "12345678-01",
                  client=httpx.Client(transport=fake.transport), clock=clock, sleep=lambda s: None)
    fake.set("GET", BALANCE_PATH, body=balance_body([("AAPL", 1, "1", "2")]))
    KisBroker(c, session_factory, None, "kis_live", now_fn=lambda: datetime.fromtimestamp(clock.t, timezone.utc)).positions()
    assert [x.params["OVRS_EXCG_CD"] for x in fake.calls_to(BALANCE_PATH)] == ["NASD"]


def test_missing_output1_is_schema_error_but_empty_is_fine(session_factory):
    b, fake, _ = make(session_factory)
    body = balance_body([])
    del body["output1"]
    fake.set("GET", BALANCE_PATH, body=body)
    with pytest.raises(KisSchemaError):
        b.positions()
    fake.set("GET", BALANCE_PATH, body=balance_body([]))
    assert b.positions() == {}


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
def test_non_finite_values_are_schema_errors(session_factory, bad):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, body=quote_body(last=bad))
    with pytest.raises(KisSchemaError):
        b.get_quote("AAPL")
    fake.set("GET", QUOTE_PATH, body=quote_body(base=bad))
    with pytest.raises(KisSchemaError):
        b.get_quote("AAPL")
    fake.set("GET", BALANCE_PATH, body=balance_body([("AAPL", bad, "1", "2")]))
    with pytest.raises(KisSchemaError):
        b.positions()
    fake.set("GET", BALANCE_PATH, body=balance_body([("AAPL", 1, "1", bad)]))
    with pytest.raises(KisSchemaError):
        b.positions()


@pytest.mark.parametrize("base", ["0", "-1"])
def test_prev_close_must_be_positive(session_factory, base):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, body=quote_body(base=base))
    with pytest.raises(KisSchemaError):
        b.get_quote("AAPL")


def test_invalidate_drops_caches(session_factory):
    b, fake, _ = make(session_factory)
    b.positions()
    b.cash()
    b.invalidate()
    b.positions()
    b.cash()
    assert len(fake.calls_to(PRESENT_PATH)) == 2
    assert len(fake.calls_to(BALANCE_PATH)) == 6  # 3 mock exchanges x 2
