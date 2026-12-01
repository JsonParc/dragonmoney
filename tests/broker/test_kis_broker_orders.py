from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from kis_fake import (
    BALANCE_PATH, CANCEL_PATH, CCNL_PATH, ORDER_PATH, PRESENT_PATH, QUOTE_PATH, FakeKis, balance_body,
    ccnl_body, ccnl_row, order_body, order_error_body, present_balance_body, quote_body,
)
import stockbot.broker.kis as kis_mod
from stockbot.broker.kis import KisBroker, limit_price, odno_of, odt_of
from stockbot.broker.kis_client import KisClient, KisError, KisSchemaError
from stockbot.broker.kis_parse import parse_fills
from stockbot.models import OrderRow
from stockbot.notify import ListNotifier
from stockbot.orders_store import row_from_intent
from stockbot.risk.rules import OrderIntent

T0 = 1_800_000_000.0
APP_KEY = "APPKEY-1234567890"
UTC = timezone.utc
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)          # Tue 10:00 ET = 00:00 KST Dec 2 (market open)
BEFORE_OPEN = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)  # 08:00 ET
AFTER_CLOSE = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)  # 17:00 ET = 07:00 KST Dec 2


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def make(session_factory, name="kis_mock", t0=None):
    clock = Clock(NOW.timestamp() if t0 is None else t0)  # broker wall clock = test NOW unless given
    fake = FakeKis(now=clock)
    c = KisClient("mock", APP_KEY, "APPSECRET-1234567890", "12345678-01",
                  client=httpx.Client(transport=fake.transport), clock=clock, sleep=lambda s: None)
    fake.set("GET", QUOTE_PATH, body=quote_body())
    fake.set("GET", BALANCE_PATH, body=balance_body([("AAPL", 3, "150.0", "187.25")]))
    fake.set("GET", PRESENT_PATH, body=present_balance_body())
    fake.set("POST", ORDER_PATH, body=order_body("0000123"))
    fake.set("POST", CANCEL_PATH, body=order_body("0000999"))
    fake.set("GET", CCNL_PATH, body=ccnl_body([]))
    notifier = ListNotifier()
    b = KisBroker(c, session_factory, notifier, name,
                  now_fn=lambda: datetime.fromtimestamp(clock.t, UTC))
    return b, fake, notifier


def intent(key="d1:new_buy:AAPL", ticker="AAPL", side="buy", qty=1, kind=None, expires_at=None):
    return OrderIntent(ticker=ticker, side=side, qty=qty, kind=kind or ("new_buy" if side == "buy" else "sell"),
                       reason="test", idempotency_key=key, expires_at=expires_at)


def row_of(session_factory, key="d1:new_buy:AAPL") -> OrderRow:
    with session_factory() as s:
        return s.execute(select(OrderRow).where(OrderRow.idempotency_key == key)).scalar_one()


def alerts(notifier, word):
    return [m.text for m in notifier.messages if word in m.text]


# ---------------------------------------------------------------- pricing
def test_limit_price_rounding():
    assert limit_price("buy", 187.2) == 188.14
    assert limit_price("sell", 187.2) == 186.26
    assert limit_price("buy", 0.5123) == 0.5149
    assert limit_price("sell", 0.5123) == 0.5097
    # exact x.xx5 products that floats get wrong
    assert limit_price("buy", 200.0) == 201.0
    assert limit_price("sell", 200.0) == 199.0
    assert limit_price("buy", 100.0) == 100.5
    assert limit_price("sell", 1.0) == 0.995
    assert limit_price("buy", 0.995) == 1.0


# ---------------------------------------------------------------- place
def test_place_sends_one_limit_order_with_exchange(session_factory):
    b, fake, _ = make(session_factory)
    res = b.place(intent(), NOW)
    assert res.status == "open"
    calls = fake.calls_to(ORDER_PATH)
    assert len(calls) == 1
    body = calls[0].body
    assert body["ORD_DVSN"] == "00" and body["OVRS_EXCG_CD"] == "NASD" and body["PDNO"] == "AAPL"
    assert body["ORD_QTY"] == "1" and body["OVRS_ORD_UNPR"] == "188.19"  # ceil(187.25 * 1.005)
    assert body["CANO"] == "12345678" and body["ACNT_PRDT_CD"] == "01" and body["SLL_TYPE"] == ""
    assert body["ORD_SVR_DVSN_CD"] == "0" and body["CTAC_TLNO"] == "" and body["MGCO_APTM_ODNO"] == ""
    assert calls[0].tr_id == "VTTT1002U"
    row = row_of(session_factory)
    assert row.status == "open" and row.message == "ODNO=0000123;ODT=20261202"
    assert odno_of(row) == "0000123" and odt_of(row) == "20261202"  # KST date of the send
    assert row.limit_price == 188.19 and row.broker == "kis_mock"


def test_order_date_taken_from_response_when_given(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("POST", ORDER_PATH, body=order_body("0000123", ord_dt="20261201"))
    b.place(intent(), NOW)
    assert row_of(session_factory).message == "ODNO=0000123;ODT=20261201"


def test_send_time_is_broker_clock_not_caller_now(session_factory):
    b, fake, _ = make(session_factory, t0=(NOW + timedelta(minutes=2)).timestamp())
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    assert row_of(session_factory).message == f"SENT={(NOW + timedelta(minutes=2)).isoformat()}"


def test_intent_limit_rounded_in_the_safe_direction(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, body=quote_body(last="187.00", base="186.00"))
    seen = []
    res = b.place(intent(key="r1", kind="rebuy").model_copy(update={"limit_price": 187.126}), NOW,
                  pre_send_check=lambda i, p: seen.append(p))
    assert res.status == "open"
    assert fake.calls_to(ORDER_PATH)[0].body["OVRS_ORD_UNPR"] == "187.12"  # floored, never 187.13
    assert row_of(session_factory, "r1").limit_price == 187.12 and seen == [187.12]
    # last between the floored tick and the raw limit: refused, never sent at 187.13
    fake.set("GET", QUOTE_PATH, body=quote_body(last="187.125", base="186.00"))
    res = b.place(intent(key="r2", kind="rebuy").model_copy(update={"limit_price": 187.126}), NOW)
    assert res.status == "rejected" and res.guard == "KIS_LIMIT_NOT_REACHED"
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_sub_dollar_intent_limit_uses_four_decimals(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, body=quote_body(last="0.999", base="1.0"))
    res = b.place(intent(key="r1", kind="rebuy").model_copy(update={"limit_price": 0.99995}), NOW)
    assert res.status == "open"
    assert fake.calls_to(ORDER_PATH)[0].body["OVRS_ORD_UNPR"] == "0.9999"
    assert row_of(session_factory, "r1").limit_price == 0.9999


def test_place_is_idempotent(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(), NOW)
    again = b.place(intent(), NOW)
    assert again.status == "open"
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_place_claims_executor_staged_row(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        s.add(row_from_intent(intent(), "staged", False))
        s.commit()
    assert b.place(intent(), NOW).status == "open"
    assert row_of(session_factory).broker == "kis_mock"
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_staged_row_differing_from_intent_is_refused(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        s.add(row_from_intent(intent(qty=1), "staged", False))
        s.commit()
    res = b.place(intent(qty=5), NOW)
    assert res.status == "rejected" and res.guard == "KIS_INTENT_MISMATCH"
    assert fake.calls_to(ORDER_PATH) == []


def test_timeout_marks_unknown_and_never_resends(session_factory):
    b, fake, n = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    r1 = b.place(intent(), NOW)
    assert r1.status == "deferred" and r1.guard == "KIS_UNKNOWN"
    assert row_of(session_factory).status == "unknown"
    same = b.place(intent(), NOW)
    assert same.status == "deferred" and same.guard == "KIS_UNKNOWN"
    other = b.place(intent(key="d2:add:AAPL"), NOW)
    assert other.status == "rejected" and other.guard == "KIS_UNKNOWN_PENDING"
    assert len(fake.calls_to(ORDER_PATH)) == 1
    assert len(alerts(n, "응답 유실")) == 1


@pytest.mark.parametrize("kind", ["http500", "rate"])
def test_unusable_order_answer_is_unknown(session_factory, kind):
    b, fake, _ = make(session_factory)
    fake.fail_next(ORDER_PATH, kind)
    assert b.place(intent(), NOW).guard == "KIS_UNKNOWN"
    assert row_of(session_factory).status == "unknown"
    assert b.place(intent(key="d2:add:AAPL"), NOW).guard == "KIS_UNKNOWN_PENDING"
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_success_without_odno_is_unknown(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("POST", ORDER_PATH, body={"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "ok", "output": {}})
    assert b.place(intent(), NOW).guard == "KIS_UNKNOWN"
    assert row_of(session_factory).status == "unknown"


def test_auth_error_on_order_is_rejected(session_factory):
    b, fake, _ = make(session_factory)
    fake.fail_next(ORDER_PATH, "auth")
    res = b.place(intent(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_AUTH"
    assert row_of(session_factory).status == "rejected"


def test_unexpected_exception_after_send_is_unknown(session_factory, monkeypatch):
    b, fake, _ = make(session_factory)

    def boom(*a, **k):
        raise RuntimeError("bug after send")
    monkeypatch.setattr(b.client, "post", boom)
    res = b.place(intent(), NOW)
    assert res.guard == "KIS_UNKNOWN"
    assert row_of(session_factory).status == "unknown"


def test_unexpected_exception_before_send_is_rejected(session_factory, monkeypatch):
    b, fake, _ = make(session_factory)

    def boom(*a, **k):
        raise RuntimeError("bug before send")
    monkeypatch.setattr(b, "get_quote", boom)
    res = b.place(intent(), NOW)
    assert res.status == "rejected"
    assert row_of(session_factory).status == "rejected"
    assert fake.calls_to(ORDER_PATH) == []


def test_unexpected_exception_while_executing_leaves_row_rejected(session_factory, monkeypatch):
    import stockbot.broker.kis as kis_mod

    b, fake, _ = make(session_factory)

    def boom(*a, **k):
        raise RuntimeError("bug in a guard")
    monkeypatch.setattr(kis_mod, "check_quote", boom)
    res = b.place(intent(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_ERROR"
    assert row_of(session_factory).status == "rejected"
    assert fake.calls_to(ORDER_PATH) == []


def test_sending_row_blocks_same_ticker(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        s.add(row_from_intent(intent(key="old"), "sending", False, "kis_mock"))
        s.commit()
    res = b.place(intent(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_UNKNOWN_PENDING"
    assert fake.calls_to(ORDER_PATH) == []


def test_pre_send_check_can_refuse(session_factory):
    b, fake, _ = make(session_factory)
    seen = []

    def check(i, price):
        seen.append(price)
        return "too big"
    res = b.place(intent(), NOW, pre_send_check=check)
    assert res.status == "rejected" and "too big" in res.message
    assert seen == [188.19]
    assert fake.calls_to(ORDER_PATH) == []
    assert row_of(session_factory).status == "rejected"


def test_market_closed_defers_without_sending(session_factory):
    b, fake, _ = make(session_factory)
    res = b.place(intent(), BEFORE_OPEN)
    assert res.status == "deferred"
    assert row_of(session_factory).status == "staged"
    assert fake.calls == []
    assert b.place(intent(), NOW).status == "open"
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_no_symbol_rejected_and_alerted_once(session_factory):
    b, fake, n = make(session_factory)
    r1 = b.place(intent(key="k1", ticker="BRK.B"), NOW)
    r2 = b.place(intent(key="k2", ticker="BRK.B"), NOW)
    assert r1.status == r2.status == "rejected"
    assert r1.guard == r2.guard == "KIS_NO_SYMBOL"
    assert fake.calls == []
    assert len(alerts(n, "BRK.B")) == 1
    assert b.place(intent(key="k3", ticker="ZZZZNOPE"), NOW).guard == "KIS_NO_SYMBOL"


def test_api_error_message_is_redacted(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("POST", ORDER_PATH, body=order_error_body(msg1=f"invalid appkey {APP_KEY}"))
    res = b.place(intent(), NOW)
    assert res.status == "rejected"
    row = row_of(session_factory)
    assert row.status == "rejected" and "***" in row.message and APP_KEY not in row.message
    assert APP_KEY not in res.message


def test_quote_failure_rejects_without_sending(session_factory):
    b, fake, _ = make(session_factory)
    fake.set("GET", QUOTE_PATH, status=500, text="Internal Server Error")  # lasting outage (one 500 is retried)
    res = b.place(intent(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_TRANSIENT"
    assert fake.calls_to(ORDER_PATH) == []


def test_sell_records_avg_and_realized_pnl(session_factory):
    b, fake, _ = make(session_factory)
    res = b.place(intent(key="s1", side="sell", qty=3), NOW)
    assert res.status == "open"
    call = fake.calls_to(ORDER_PATH)[0]
    assert call.tr_id == "VTTT1006U"
    assert call.body["SLL_TYPE"] == "00" and call.body["OVRS_ORD_UNPR"] == "186.31"  # floor(187.25 * 0.995)
    assert row_of(session_factory, "s1").message == "ODNO=0000123;ODT=20261202;AVG=150.0"
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", side="sell", ord_qty=3, filled=3,
                                                        price="186.40")]))
    out = b.process_open_orders(NOW + timedelta(minutes=5))
    assert [r.status for r in out] == ["filled"]
    assert b.realized_pnls() == [pytest.approx((186.40 - 150.0) * 3)]
    fills = b.fills_since(NOW - timedelta(days=1))
    assert [(f.ticker, f.side, f.qty, f.price) for f in fills] == [("AAPL", "sell", 3, 186.40)]


def test_sell_without_holding_rejected(session_factory):
    b, fake, _ = make(session_factory)
    res = b.place(intent(key="s1", ticker="MSFT", side="sell", qty=1), NOW)
    assert res.status == "rejected"
    assert fake.calls_to(ORDER_PATH) == []


# ---------------------------------------------------------------- sync / reconciliation
def test_open_order_fills_from_ccnl(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", filled=1, price="188.00")]))
    out = b.process_open_orders(NOW + timedelta(minutes=5))
    assert [(r.status, r.fill_qty, r.fill_price) for r in out] == [("filled", 1, 188.0)]
    call = fake.calls_to(CCNL_PATH)[0]
    assert call.tr_id == "VTTS3035R"
    p = call.params
    # exactly the session's two KST dates (open 23:30 Dec 1, close 06:00 Dec 2)
    assert (p["ORD_STRT_DT"], p["ORD_END_DT"]) == ("20261201", "20261202")
    assert p["PDNO"] == "" and p["OVRS_EXCG_CD"] == "" and p["SLL_BUY_DVSN"] == "00"
    assert p["CCLD_NCCS_DVSN"] == "00" and p["SORT_SQN"] == "DS" and p["CANO"] == "12345678"
    row = row_of(session_factory)
    assert row.filled_at is not None and row.commission == 0.0
    # nothing left to sync: no further ccnl call
    assert b.process_open_orders(NOW + timedelta(minutes=10)) == []
    assert len(fake.calls_to(CCNL_PATH)) == 1


@pytest.mark.parametrize("filled,status", [(1, "filled"), (0, "open")])
def test_unknown_reconciled_from_ccnl(session_factory, filled, status):
    b, fake, n = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([
        ccnl_row("0000555", ord_dt="20261201", tmd="232000"),       # before our send time
        ccnl_row("0000554", ord_dt="20261201", tmd="013000"),       # previous session, after KST midnight
        ccnl_row("0000553", tmd="000011", orgn_odno="0000700"),     # a cancel/amend row
        ccnl_row("0000556", side="sell", tmd="000011"),             # other side
        ccnl_row("0000557", ord_qty=2, tmd="000012"),               # other qty
        ccnl_row("0000558", pdno="MSFT", tmd="000013"),             # other ticker
        ccnl_row("0000777", filled=filled, price="188.00" if filled else "0", tmd="000010"),
    ]))
    b.process_open_orders(NOW + timedelta(minutes=1))
    row = row_of(session_factory)
    assert row.status == status and odno_of(row) == "0000777"
    assert len(fake.calls_to(ORDER_PATH)) == 1
    p = fake.calls_to(CCNL_PATH)[0].params
    assert (p["ORD_STRT_DT"], p["ORD_END_DT"]) == ("20261201", "20261202")  # KST dates of open and close


def test_previous_session_order_is_not_adopted(session_factory):
    """I1: an after-midnight order of the previous session (KST date Dec 1, 01:30) must not be read as
    Dec 2 01:30 and adopted by a lost order sent Dec 2 00:00 KST."""
    b, fake, _ = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000554", ord_dt="20261201", tmd="013000")]))
    b.process_open_orders(NOW + timedelta(hours=2))
    row = row_of(session_factory)
    assert row.status == "unknown" and odno_of(row) is None


def test_amendment_row_is_not_adopted(session_factory):
    b, fake, _ = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000553", tmd="000011", orgn_odno="0000700")]))
    b.process_open_orders(NOW + timedelta(hours=2))
    row = row_of(session_factory)
    assert row.status == "unknown" and odno_of(row) is None


def test_same_odno_on_another_date_is_a_different_order(session_factory):
    """I2: odno is unique per date only."""
    b, fake, _ = make(session_factory)
    with session_factory() as s:  # an old, finished order that used odno 0000777 on another day
        old = row_from_intent(intent(key="old"), "filled", False, "kis_mock")
        old.message = "ODNO=0000777;ODT=20261127"
        s.add(old)
        s.commit()
    b.place(intent(key="open1", ticker="MSFT"), NOW)            # open as 0000123 / 20261202
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)                                       # AAPL lost
    fake.set("GET", CCNL_PATH, body=ccnl_body([
        ccnl_row("0000123", pdno="MSFT", ord_dt="20261201", tmd="013000", filled=1, price="400"),
        ccnl_row("0000123", pdno="MSFT", tmd="000001"),           # ours: same odno, our date, unfilled
        ccnl_row("0000777", tmd="000010"),                        # same odno as the old row, new date
    ]))
    b.process_open_orders(NOW + timedelta(hours=2))              # no duplicate-odno schema error
    assert row_of(session_factory, "open1").status == "open"
    assert row_of(session_factory, "open1").fill_qty is None
    lost = row_of(session_factory)
    assert lost.status == "open" and (odno_of(lost), odt_of(lost)) == ("0000777", "20261202")


def test_unknown_ambiguous_stays_unknown_with_one_alert(session_factory):
    b, fake, n = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000777", tmd="000010"),
                                               ccnl_row("0000778", tmd="000020")]))
    b.process_open_orders(NOW + timedelta(minutes=1))
    b.process_open_orders(AFTER_CLOSE)
    assert row_of(session_factory).status == "unknown"
    assert len(alerts(n, "후보")) == 1


def test_unknown_skips_odno_linked_to_another_row(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(key="first"), NOW)                 # open with 0000123
    with session_factory() as s:                       # resolve it so it does not block the ticker
        r = s.execute(select(OrderRow).where(OrderRow.idempotency_key == "first")).scalar_one()
        r.status = "filled"
        s.commit()
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(key="second"), NOW + timedelta(seconds=5))
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", filled=1, price="188", tmd="000010"),
                                               ccnl_row("0000124", tmd="000010")]))
    b.process_open_orders(NOW + timedelta(minutes=1))
    assert odno_of(row_of(session_factory, "second")) == "0000124"


def test_unknown_unmatched_after_close_stays_unknown_with_manual_alert(session_factory):
    b, fake, n = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    b.process_open_orders(NOW + timedelta(hours=1))
    assert len(alerts(n, "수동 정리")) == 0                     # session still open: keep waiting
    b.process_open_orders(AFTER_CLOSE)
    b.process_open_orders(AFTER_CLOSE + timedelta(hours=1))
    assert row_of(session_factory).status == "unknown"
    assert len(alerts(n, "주문 결과 확인 불가 — 앱에서 확인 후 수동 정리 필요")) == 1
    nxt = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    assert b.place(intent(key="d2:add:AAPL"), nxt).guard == "KIS_UNKNOWN_PENDING"  # ticker stays blocked
    assert len(fake.calls_to(ORDER_PATH)) == 1


def test_unknown_unmatched_after_close_is_rejected_with_alert_when_enabled(session_factory, monkeypatch):
    monkeypatch.setattr(kis_mod, "AUTO_CLOSE_UNMATCHED", True)
    b, fake, n = make(session_factory)
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(), NOW)
    b.process_open_orders(NOW + timedelta(hours=1))
    assert row_of(session_factory).status == "unknown"          # session still open: keep waiting
    out = b.process_open_orders(AFTER_CLOSE)
    row = row_of(session_factory)
    assert row.status == "rejected" and row.message == "미접수 확인"
    assert [r.status for r in out] == ["rejected"]
    b.process_open_orders(AFTER_CLOSE + timedelta(hours=1))
    assert len(alerts(n, "미접수")) == 1


def test_interrupted_sending_becomes_unknown_on_startup(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        mine = row_from_intent(intent(key="mine"), "sending", False, "kis_mock")
        mine.message = f"SENT={NOW.isoformat()}"
        s.add(mine)
        s.add(row_from_intent(intent(key="theirs"), "sending", False, "kis_live"))
        s.add(row_from_intent(intent(key="open1"), "open", False, "kis_mock"))
        s.commit()
    assert b.mark_interrupted() == 1
    assert row_of(session_factory, "mine").status == "unknown"
    assert row_of(session_factory, "theirs").status == "sending"
    assert row_of(session_factory, "open1").status == "open"
    assert b.place(intent(key="new"), NOW).guard == "KIS_UNKNOWN_PENDING"
    assert fake.calls_to(ORDER_PATH) == []


def test_interrupted_claim_is_rejected_without_resending_or_blocking_next_order(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        s.add(row_from_intent(intent(key="crashed"), "executing", False, "kis_mock"))
        s.commit()
    assert b.mark_interrupted() == 1
    r = row_of(session_factory, "crashed")
    assert r.status == "rejected" and r.guard_code == "INTERRUPTED_BEFORE_SEND"
    assert fake.calls_to(ORDER_PATH) == []
    assert b.mark_interrupted() == 0
    assert b.place(intent(key="stop-after-crash", side="sell", kind="stop_loss"), NOW).status == "open"
    assert len(fake.calls_to(ORDER_PATH)) == 1


@pytest.mark.parametrize("ord_dt", [None, "20260230", "not-a-date"])
def test_order_without_valid_date_stays_unknown_and_never_guesses(session_factory, ord_dt):
    b, fake, _ = make(session_factory)
    fake.set("POST", ORDER_PATH, body=order_body("0000555", ord_dt=ord_dt))
    assert b.place(intent(), NOW).guard == "KIS_UNKNOWN"
    r = row_of(session_factory)
    assert r.status == "unknown" and odno_of(r) == "0000555" and odt_of(r) is None
    assert b.place(intent(key="again"), NOW).guard == "KIS_UNKNOWN_PENDING"
    assert len(fake.calls_to(ORDER_PATH)) == 1


@pytest.mark.parametrize("marker", ["00", "99", "NORMAL"])
def test_unverified_amendment_marker_is_not_silently_ignored(marker):
    with pytest.raises(KisSchemaError):
        parse_fills([{**ccnl_row("0000125"), "rvse_cncl_dvsn": marker}])


def test_partial_fill_then_expiry_cancels_remainder(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(qty=3, expires_at=NOW + timedelta(minutes=30)), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00")]))
    b.process_open_orders(NOW + timedelta(minutes=10))           # not expired yet: no cancel
    assert fake.calls_to(CANCEL_PATH) == []
    assert row_of(session_factory).fill_qty == 1
    b.process_open_orders(NOW + timedelta(hours=1))
    cancels = fake.calls_to(CANCEL_PATH)
    assert len(cancels) == 1 and cancels[0].tr_id == "VTTT1004U"
    body = cancels[0].body
    assert body["ORGN_ODNO"] == "0000123" and body["ORD_QTY"] == "2" and body["RVSE_CNCL_DVSN_CD"] == "02"
    assert body["OVRS_ORD_UNPR"] == "0" and body["OVRS_EXCG_CD"] == "NASD" and body["PDNO"] == "AAPL"
    assert row_of(session_factory).status == "cancelling"
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00",
                                                        remaining=0)]))
    out = b.process_open_orders(NOW + timedelta(hours=1, minutes=5))
    row = row_of(session_factory)
    assert row.status == "expired" and row.fill_qty == 1 and row.fill_price == 188.0
    assert [r.status for r in out] == ["expired"]
    fills = b.fills_since(NOW - timedelta(days=1))
    assert [(f.ticker, f.qty) for f in fills] == [("AAPL", 1)]
    assert len(fake.calls_to(CANCEL_PATH)) == 1


def test_fill_during_cancel_counts(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(qty=3, expires_at=NOW + timedelta(minutes=30)), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00")]))
    b.process_open_orders(NOW + timedelta(hours=1))
    assert row_of(session_factory).status == "cancelling"
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=2, price="188.05",
                                                        remaining=0)]))
    b.process_open_orders(NOW + timedelta(hours=1, minutes=5))
    row = row_of(session_factory)
    assert row.status == "expired" and row.fill_qty == 2 and row.fill_price == 188.05


def test_cancel_timeout_stays_cancelling_until_ccnl_resolves(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(qty=3, expires_at=NOW + timedelta(minutes=30)), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00")]))
    fake.fail_next(CANCEL_PATH, "timeout")
    b.process_open_orders(NOW + timedelta(hours=1))
    assert row_of(session_factory).status == "cancelling"
    b.process_open_orders(NOW + timedelta(hours=1, minutes=5))   # still a remainder: wait, no new cancel
    assert row_of(session_factory).status == "cancelling"
    assert len(fake.calls_to(CANCEL_PATH)) == 1
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=3, price="188.00",
                                                        remaining=0)]))
    b.process_open_orders(NOW + timedelta(hours=1, minutes=10))
    row = row_of(session_factory)
    assert row.status == "filled" and row.fill_qty == 3


def test_cancel_rejected_keeps_open_and_retries(session_factory):
    b, fake, n = make(session_factory)
    b.place(intent(qty=3, expires_at=NOW + timedelta(minutes=30)), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00")]))
    fake.queue("POST", CANCEL_PATH, body=order_error_body("취소 불가"))
    b.process_open_orders(NOW + timedelta(hours=1))
    assert row_of(session_factory).status == "open"
    b.process_open_orders(NOW + timedelta(hours=1, minutes=5))
    assert row_of(session_factory).status == "cancelling"
    assert len(fake.calls_to(CANCEL_PATH)) == 2
    assert len(alerts(n, "취소 실패")) == 1


def test_partial_fill_finalised_after_close(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(qty=3), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00")]))
    b.process_open_orders(NOW + timedelta(minutes=10))
    assert row_of(session_factory).status == "open"
    out = b.process_open_orders(AFTER_CLOSE)                     # day order over: keep the filled part
    row = row_of(session_factory)
    assert row.status == "expired" and row.fill_qty == 1 and row.fill_price == 188.0
    assert [r.status for r in out] == ["expired"]
    assert fake.calls_to(CANCEL_PATH) == []


def test_partial_with_no_remainder_waits_for_close(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(qty=3), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=3, filled=1, price="188.00",
                                                        remaining=0)]))
    b.process_open_orders(NOW + timedelta(minutes=10))
    assert row_of(session_factory).status == "open"              # mid-session: do not finalise early
    b.process_open_orders(AFTER_CLOSE)
    assert row_of(session_factory).status == "expired"


def test_open_order_never_in_ccnl_becomes_unknown_after_close(session_factory):
    b, fake, n = make(session_factory)
    b.place(intent(), NOW)
    b.process_open_orders(NOW + timedelta(hours=1))              # not seen yet, session open: wait
    assert row_of(session_factory).status == "open"
    b.process_open_orders(AFTER_CLOSE)
    b.process_open_orders(AFTER_CLOSE + timedelta(hours=1))
    row = row_of(session_factory)
    assert row.status == "unknown" and odno_of(row) == "0000123"
    assert len(alerts(n, "수동 정리")) == 1
    nxt = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    assert b.place(intent(key="d2:add:AAPL"), nxt).guard == "KIS_UNKNOWN_PENDING"


def test_ccnl_range_does_not_grow_across_days(session_factory):
    b, fake, n = make(session_factory)
    b.place(intent(key="o1"), NOW)                               # open, Dec 1 session
    fake.fail_next(ORDER_PATH, "timeout")
    b.place(intent(key="u1", ticker="MSFT"), NOW)                # unknown, Dec 1 session
    later = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)             # Thu 10:00 ET, bot was down meanwhile
    b.process_open_orders(later)
    p = fake.calls_to(CCNL_PATH)[-1].params
    assert (p["ORD_STRT_DT"], p["ORD_END_DT"]) == ("20261203", "20261204")
    assert row_of(session_factory, "o1").status == "unknown"    # its session is not covered: manual
    assert row_of(session_factory, "u1").status == "unknown"
    assert len(alerts(n, "수동 정리")) == 2
    b.process_open_orders(later + timedelta(days=1))
    p = fake.calls_to(CCNL_PATH)[-1].params
    assert (p["ORD_STRT_DT"], p["ORD_END_DT"]) == ("20261204", "20261205")


def test_ccnl_mismatch_marks_unknown(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(), NOW)
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=5, filled=5, price="188")]))
    b.process_open_orders(NOW + timedelta(minutes=5))
    row = row_of(session_factory)
    assert row.status == "unknown" and row.fill_qty is None


def test_failed_alert_is_retried(session_factory):
    b, fake, _ = make(session_factory)

    class Flaky:
        def __init__(self):
            self.fail, self.sent = True, []

        def send(self, text, buttons=None):
            if self.fail:
                self.fail = False
                raise RuntimeError("telegram down")
            self.sent.append(text)
    b._notifier = flaky = Flaky()
    b.place(intent(key="k1", ticker="BRK.B"), NOW)               # alert fails
    b.place(intent(key="k2", ticker="BRK.B"), NOW)               # retried and delivered
    b.place(intent(key="k3", ticker="BRK.B"), NOW)               # delivered once only
    assert len(flaky.sent) == 1


def test_ccnl_failure_raises_and_changes_nothing(session_factory):
    b, fake, _ = make(session_factory)
    b.place(intent(), NOW)
    for _ in range(3):  # one call + two retries all fail
        fake.fail_next(CCNL_PATH, "http500")
    with pytest.raises(KisError):
        b.process_open_orders(NOW + timedelta(minutes=5))
    assert row_of(session_factory).status == "open"


def test_unknown_rows_keep_their_recorded_fills(session_factory):
    # a partly filled order that later went 'unknown' still counts for churn and consecutive-loss checks
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        for key, side, pnl in (("u_buy", "buy", None), ("u_sell", "sell", -7.5)):
            r = row_from_intent(intent(key=key, side=side, qty=3), "unknown", False, "kis_mock")
            r.fill_qty, r.fill_price, r.realized_pnl, r.filled_at = 1, 10.0, pnl, NOW.replace(tzinfo=None)
            s.add(r)
        s.commit()
    fills = b.fills_since(NOW - timedelta(days=1))
    assert sorted((f.side, f.qty) for f in fills) == [("buy", 1), ("sell", 1)]
    assert b.realized_pnls() == [pytest.approx(-7.5)]


def test_reads_only_this_broker(session_factory):
    b, fake, _ = make(session_factory)
    with session_factory() as s:
        r = row_from_intent(intent(key="paper1", side="sell"), "filled", False, "paper")
        r.fill_qty, r.fill_price, r.realized_pnl, r.filled_at = 1, 10.0, 5.0, NOW.replace(tzinfo=None)
        s.add(r)
        s.commit()
    assert b.fills_since(NOW - timedelta(days=1)) == []
    assert b.realized_pnls() == []


# ---------------------------------------------------------------- parser
@pytest.mark.parametrize("patch", [
    {"odno": ""}, {"pdno": None}, {"sll_buy_dvsn_cd": "03"}, {"ft_ord_qty": "x"}, {"ft_ccld_qty": "1.5"},
    {"nccs_qty": "-1"}, {"ord_tmd": "25:00"}, {"ft_ccld_qty": "2", "ft_ord_qty": "1"},
    {"ft_ccld_qty": "1", "ft_ccld_unpr3": "0"},
    {"ft_ord_qty": "1", "ft_ccld_qty": "1", "ft_ccld_unpr3": "5", "nccs_qty": "1"},  # filled + remaining > qty
    {"ord_dt": ""}, {"ord_dt": "2026-12-02"}, {"ord_dt": "20261332"},
])
def test_parse_fills_rejects_garbled_rows(patch):
    row = {**ccnl_row("0000123"), **patch}
    with pytest.raises(KisSchemaError):
        parse_fills([row])


def test_parse_fills_reads_fields():
    [f] = parse_fills([ccnl_row("0000123", side="sell", ord_qty=3, filled=2, price="10.5", tmd="001502")])
    assert (f.odno, f.ticker, f.side, f.ord_qty, f.filled_qty, f.avg_price, f.remaining_qty) == \
        ("0000123", "AAPL", "sell", 3, 2, 10.5, 1)
    assert (f.ord_time.hour, f.ord_time.minute, f.ord_time.second) == (0, 15, 2)
    assert f.ord_dt == "20261202" and f.is_amendment is False
    [g] = parse_fills([ccnl_row("0000124", orgn_odno="0000123")])
    assert g.is_amendment is True
    [h] = parse_fills([{**ccnl_row("0000125"), "rvse_cncl_dvsn": "02"}])
    assert h.is_amendment is True
