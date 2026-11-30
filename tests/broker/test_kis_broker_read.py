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
    assert len(fake.calls_to(BALANCE_PATH)) == 1
    clock.t += 2
    b.positions()
    assert len(fake.calls_to(BALANCE_PATH)) == 2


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
    fake.fail_next(BALANCE_PATH, "http500")
    fake.fail_next(PRESENT_PATH, "http500")
    with pytest.raises(KisError):
        b.positions()
    with pytest.raises(KisError):
        b.cash()
