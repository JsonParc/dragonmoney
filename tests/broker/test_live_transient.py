"""Final review I2: temporary KIS trouble must not need a PIN /resume.

Credential / API-shape problems still pause buys until /resume (spec 5.7). Temporary trouble (5xx, gateway pages,
timeouts, rate limits, token service down) only blocks new live buys until the next good account sync, which
lifts the block by itself."""
from datetime import timedelta

import pytest
from kis_fake import BALANCE_PATH, ORDER_PATH, PRESENT_PATH, QUOTE_PATH, order_body, order_error_body
from sqlalchemy import select
from test_switching import NOW, build, buy, posts, read_kv, sell, texts

from stockbot.broker.kis_client import KisTransientError
from stockbot.broker.switching import BLOCK_KEY, BLOCK_REASON
from stockbot.models import OrderRow
from stockbot.telegram.commands import resume_trading


def _status(d, key):
    with d.session_factory() as s:
        return s.execute(select(OrderRow.status).where(OrderRow.idempotency_key == key)).scalar_one()


def _three_transient_reads(sw, fake):
    fake.set("GET", PRESENT_PATH, status=503, text="<html>Service Unavailable</html>")
    for _ in range(3):
        sw.live.invalidate()
        with pytest.raises(KisTransientError):
            sw.cash()


def test_one_server_error_page_on_a_read_neither_pauses_nor_blocks():
    d, sw, fake = build()
    sw.sync(NOW)
    sw.live.invalidate()
    fake.set("GET", PRESENT_PATH, status=500, text="Internal Server Error")
    with pytest.raises(KisTransientError):
        sw.cash()
    assert not d.runtime().mode.paused
    assert read_kv(d, BLOCK_KEY) is None


def test_successful_read_resets_the_consecutive_error_count():
    d, sw, fake = build()
    sw.sync(NOW)
    fake.set("POST", ORDER_PATH, body=order_error_body())
    sw.place(buy("b1", ticker="AAPL"), NOW)
    sw.place(buy("b2", ticker="MSFT"), NOW)
    sw.live.invalidate()
    sw.cash()                                                  # a good read in between
    sw.place(buy("b3", ticker="NVDA"), NOW)
    assert not d.runtime().mode.paused


def test_three_transient_errors_block_buys_without_a_pin_pause():
    d, sw, fake = build()
    sw.sync(NOW)
    _three_transient_reads(sw, fake)
    assert not d.runtime().mode.paused                         # no /resume (PIN) needed
    assert read_kv(d, BLOCK_KEY)
    assert texts(d, "자동으로 풀립니다")
    res = sw.place(buy("b1"), NOW)
    assert res.status == "deferred" and BLOCK_REASON in res.message   # kept for a later run
    assert _status(d, "b1") == "staged" and posts(fake) == []


def test_sells_still_go_out_while_blocked():
    from test_switching import add_bot_buy
    d, sw, fake = build(holdings=[("AAPL", 3, "150.00", "150.00")])
    add_bot_buy(d, qty=3)
    sw.sync(NOW)
    _three_transient_reads(sw, fake)
    assert sw.place(sell("s1", qty=1), NOW).status == "open"


def test_next_good_sync_lifts_the_block_and_the_staged_buy_runs():
    d, sw, fake = build()
    sw.sync(NOW)
    _three_transient_reads(sw, fake)
    sw.place(buy("b1"), NOW)
    fake.set("GET", PRESENT_PATH, body=__import__("kis_fake").present_balance_body("512.30"))
    assert sw.ensure_synced(NOW) is False                     # resync attempts stay rate limited (5 min)
    later = NOW + timedelta(minutes=6)
    assert sw.ensure_synced(later) is True                    # synced already, but the block asks for a re-sync
    assert read_kv(d, BLOCK_KEY) is None
    assert texts(d, "해제")
    assert sw.place(buy("b1"), later).status == "open"


def test_mixed_streak_with_a_real_api_error_still_pauses():
    d, sw, fake = build()
    sw.sync(NOW)
    fake.set("POST", ORDER_PATH, body=order_error_body())
    sw.place(buy("b1", ticker="AAPL"), NOW)                   # KIS_API (not temporary)
    fake.set("GET", PRESENT_PATH, status=503, text="down")
    for _ in range(2):
        sw.live.invalidate()
        with pytest.raises(KisTransientError):
            sw.cash()
    cfg = d.runtime()
    assert cfg.mode.paused and "연속" in cfg.mode.pause_reason


def test_transient_sync_failure_blocks_instead_of_pausing():
    d, sw, fake = build()
    fake.set("GET", BALANCE_PATH, status=502, text="Bad Gateway")
    assert sw.sync(NOW) is False and not sw.synced
    assert not d.runtime().mode.paused
    assert read_kv(d, BLOCK_KEY)
    assert texts(d, "동기화")


def test_schema_sync_failure_still_pauses():
    d, sw, fake = build()
    fake.set("GET", PRESENT_PATH, body={"rt_cd": "0", "msg_cd": "x", "msg1": "ok", "output2": "garbage"})
    assert sw.sync(NOW) is False
    cfg = d.runtime()
    assert cfg.mode.paused and cfg.mode.pause_reason.startswith("실전 연결 오류")


def test_transient_trouble_inside_the_connection_check_blocks_not_pauses():
    d, sw, fake = build()
    fake.set("GET", QUOTE_PATH, status=504, text="Gateway Timeout")  # check() asks for an AAPL quote
    assert sw.sync(NOW) is False
    assert not d.runtime().mode.paused and read_kv(d, BLOCK_KEY)


def test_resume_clears_the_block():
    d, sw, fake = build()
    sw.sync(NOW)
    _three_transient_reads(sw, fake)
    resume_trading(d)
    assert read_kv(d, BLOCK_KEY) is None


def test_unreadable_block_record_blocks_buys():
    from test_switching import kv
    d, sw, fake = build()
    sw.sync(NOW)
    kv(d, BLOCK_KEY, "garbage")
    res = sw.place(buy("b1"), NOW)
    assert res.status in ("deferred", "rejected") and posts(fake) == []


def test_token_service_down_at_send_rejects_without_unknown():
    """post() asks for the token before sending: a token outage there means nothing went out."""
    d, sw, fake = build()
    sw.sync(NOW)
    client = sw.live.client
    real_post, real_token = client.post, client.token
    at_send = {"on": False}

    def token():
        if at_send["on"]:
            raise KisTransientError("token issuance failed: HTTP 500")
        return real_token()

    def post(path, tr_id, body):
        at_send["on"] = True
        try:
            return real_post(path, tr_id, body)
        finally:
            at_send["on"] = False

    client.token, client.post = token, post
    res = sw.place(buy("b1"), NOW)
    assert res.status == "rejected" and res.guard == "KIS_TRANSIENT"
    assert _status(d, "b1") == "rejected" and posts(fake) == []


def test_status_lines_show_the_block():
    from stockbot.broker.ops import kis_status_lines
    d, sw, fake = build()
    sw.sync(NOW)
    assert not any(BLOCK_REASON in x for x in kis_status_lines(d, NOW))
    _three_transient_reads(sw, fake)
    assert any(BLOCK_REASON in x for x in kis_status_lines(d, NOW))
