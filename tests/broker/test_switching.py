"""SwitchingBroker: paper/live routing, the live double lock, startup sync and live-mode wiring (spec 5.3, 5.6, 5.7)."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from kis_fake import (
    BALANCE_PATH, CANCEL_PATH, CCNL_PATH, ORDER_PATH, PRESENT_PATH, QUOTE_PATH, FakeKis, balance_body, ccnl_body,
    ccnl_row, order_body, order_error_body, present_balance_body, quote_body,
)
from pipe_fakes import make_deps
from sqlalchemy import delete, select

import stockbot.orders_store as orders_store
from stockbot.broker.kis import KisBroker
from stockbot.broker.kis_client import KisClient
from stockbot.broker.live_gate import LiveGate
from stockbot.broker.paper import PaperBroker
from stockbot.broker.switching import SwitchingBroker
from stockbot.config import Settings
from stockbot.market_calendar import trading_session
from stockbot.models import OrderRow, RuntimeSetting
from stockbot.pipeline.daily import DailyCycle
from stockbot.risk.rules import OrderIntent
from stockbot.settings_store import get_kv, set_kv
from stockbot.telegram.commands import CommandService, set_paused

UTC = timezone.utc
SESSION = date(2026, 12, 1)                    # Tue
SESS = trading_session(SESSION)                # open 14:30 UTC, close 21:00 UTC
NOW = SESS.open_kst + timedelta(hours=1)       # market open
OLD = datetime(2020, 1, 1, tzinfo=UTC)
APP_KEY = "LIVEKEY-1234567890abc"
APP_SECRET = "LIVESECRET-1234567890abc"


class FrozenDT(datetime):
    """orders_store stamps created_at with the wall clock; pin it to the test clock."""
    value = NOW

    @classmethod
    def now(cls, tz=None):
        v = cls.value
        return v.astimezone(tz) if tz else v.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def frozen_rows(monkeypatch):
    FrozenDT.value = NOW
    monkeypatch.setattr(orders_store, "datetime", FrozenDT)


def live_settings(**over) -> Settings:
    kw = dict(_env_file=None, web_password="pw", pin="1234", secret_key="k", telegram_chat_ids=[111],
              live_trading_enabled=True, live_max_order_usd=100, live_max_daily_buy_usd=200,
              live_max_daily_loss_usd=30)
    kw.update(over)
    return Settings(**kw)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def kv(d, key, value):
    with d.session_factory() as s:
        set_kv(s, key, value)
        s.commit()


def read_kv(d, key, default=None):
    with d.session_factory() as s:
        return get_kv(s, key, default)


def set_mode(d, broker):
    cfg = d.runtime()
    cfg.mode.broker = broker
    d.save_runtime(cfg)


def new_instance(d, fake, clock):
    """Another process on the same DB: its own KIS client, broker, gate and SwitchingBroker."""
    client = KisClient("live", APP_KEY, APP_SECRET, "12345678-01", client=httpx.Client(transport=fake.transport),
                       clock=clock, sleep=lambda s: None)
    now_fn = lambda: datetime.fromtimestamp(clock.t, UTC)  # noqa: E731
    live = KisBroker(client, d.session_factory, d.notifier, "kis_live", now_fn=now_fn)
    gate = LiveGate(d.settings, d.session_factory, d.runtime, now_fn)
    paper = d.broker if isinstance(d.broker, PaperBroker) else d.broker.paper
    return SwitchingBroker(paper, live, gate, d.runtime, d.settings, d.session_factory, notifier=d.notifier)


def build(*, mode="real", settings=None, check_at=None, holdings=(), cash="512.30", quote="50.00", now=NOW,
          live_since=OLD, deps=None):
    d = deps or make_deps()
    d.settings = settings or live_settings()
    clock = Clock(now.timestamp())
    fake = FakeKis(now=clock)
    fake.set("GET", QUOTE_PATH, body=quote_body(last=quote, base=quote))
    fake.set("GET", BALANCE_PATH, body=balance_body(list(holdings)))
    fake.set("GET", PRESENT_PATH, body=present_balance_body(cash))
    fake.set("POST", ORDER_PATH, body=order_body("0000123"))
    fake.set("POST", CANCEL_PATH, body=order_body("0000999"))
    fake.set("GET", CCNL_PATH, body=ccnl_body([]))
    sw = new_instance(d, fake, clock)
    d.broker = sw
    d.executor.broker = sw
    d.real_broker = sw.live
    d.live_gate = sw.gate
    set_mode(d, mode)
    kv(d, "kis_check_ok", {"env": "kis_live", "at": (check_at or now - timedelta(hours=1)).isoformat()})
    if live_since is not None:
        kv(d, "live_since", live_since.isoformat())
    d.fake, d.kis_clock = fake, clock
    return d, sw, fake


def buy(key="b1", ticker="AAPL", qty=1, **kw):
    return OrderIntent(ticker=ticker, side="buy", qty=qty, kind="new_buy", reason="t", idempotency_key=key, **kw)


def sell(key="s1", ticker="AAPL", qty=1):
    return OrderIntent(ticker=ticker, side="sell", qty=qty, kind="sell", reason="t", idempotency_key=key)


def posts(fake):
    return fake.calls_to(ORDER_PATH)


def add_bot_buy(d, ticker="AAPL", qty=3, price=150.0, status="filled"):
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key=f"bot:{ticker}:{qty}:{status}", ticker=ticker, side="buy", qty=qty,
                       kind="new_buy", limit_price=price, status=status, fill_qty=qty, fill_price=price,
                       created_at=(OLD + timedelta(days=1)).replace(tzinfo=None),
                       filled_at=(OLD + timedelta(days=1)).replace(tzinfo=None),
                       message=f"ODNO=55{qty};ODT=20200102", broker="kis_live"))
        s.commit()


def texts(d, word):
    return [m.text for m in d.notifier.messages if word in m.text]


# ------------------------------------------------------------------ routing
def test_paper_mode_uses_paper_broker():
    d, sw, fake = build(mode="paper")
    d.clock.now = NOW                                         # paper quotes carry the pipeline fake clock
    assert sw.active() is sw.paper and sw.name == "paper"
    res = sw.place(buy(), NOW)
    assert res.status == "filled"
    with d.session_factory() as s:
        assert s.execute(select(OrderRow.broker)).scalar_one() == "paper"
    assert fake.calls == [] and fake.token_issues == 0


def test_missing_runtime_defaults_to_paper():
    d, sw, fake = build()
    d.clock.now = NOW
    sw.sync(NOW)
    with d.session_factory() as s:
        s.execute(delete(RuntimeSetting).where(RuntimeSetting.key == "runtime"))
        s.commit()
    assert sw.active() is sw.paper
    assert sw.place(buy(), NOW).status == "filled"
    assert posts(fake) == []


def test_real_mode_closed_gate_rejects_without_sending():
    d, sw, fake = build(settings=live_settings(live_trading_enabled=False))
    sw.sync(NOW)
    res = sw.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "LIVE_LOCKED"
    assert "STOCKBOT_LIVE_TRADING_ENABLED" in res.message
    assert posts(fake) == []


def test_real_mode_open_gate_sends_to_kis():
    d, sw, fake = build()
    assert sw.sync(NOW) is True
    assert sw.active() is sw.live and sw.name == "kis_live"
    res = sw.place(buy(), NOW)
    assert res.status == "open"
    assert len(posts(fake)) == 1
    with d.session_factory() as s:
        assert s.execute(select(OrderRow.broker)).scalar_one() == "kis_live"


def test_executor_uses_the_switching_broker():
    d, sw, fake = build()
    sw.sync(NOW)
    res = d.executor.execute_now([buy()], NOW)
    assert [r.status for r in res] == ["open"] and len(posts(fake)) == 1


def test_hard_limit_rejects_in_real_mode():
    d, sw, fake = build(quote="150.00")
    sw.sync(NOW)
    res = sw.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "HARD_LIMIT" and "$100" in res.message
    assert posts(fake) == []


def test_limits_rechecked_at_send_price():
    d, sw, fake = build(quote="90.00")
    sw.sync(NOW)
    staged_price = sw.get_quote("AAPL").price                 # $90 when the order was planned
    assert staged_price == 90.0
    d.fake.set("GET", QUOTE_PATH, body=quote_body(last="120.00", base="119.00"))
    res = sw.place(buy(), NOW)                                # $120.60 at send > max order $100
    assert res.guard == "HARD_LIMIT" and "120.6" in res.message
    assert posts(fake) == []


def test_daily_buy_total_rechecked_per_order():
    d, sw, fake = build(quote="79.60")                        # limit $80.00
    sw.sync(NOW)
    assert sw.place(buy("b1"), NOW).status == "open"
    fake.set("POST", ORDER_PATH, body=order_body("0000124"))
    assert sw.place(buy("b2", ticker="MSFT"), NOW).status == "open"   # $160 today
    res = sw.place(buy("b3", ticker="NVDA"), NOW)                     # $240 > $200
    assert res.guard == "HARD_LIMIT" and "$200" in res.message
    assert len(posts(fake)) == 2


def test_buy_above_kis_cash_refused():
    d, sw, fake = build(quote="79.60", cash="50.00")          # buy 1 x $80.00 with $50 cash
    sw.sync(NOW)
    res = sw.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_CASH"
    assert posts(fake) == []


def test_daily_loss_refuses_buys_but_not_sells():
    d, sw, fake = build(holdings=[("AAPL", 1, "50.0", "50.00")], cash="500.00")
    add_bot_buy(d, "AAPL", qty=1, price=50.0)
    sw.sync(NOW)                                              # baseline equity $550
    assert not d.runtime().mode.paused
    fake.set("GET", PRESENT_PATH, body=present_balance_body("450.00"))
    sw.live.invalidate()                                      # equity $500: loss $50 > $30
    res = sw.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "DAILY_LOSS"
    assert d.runtime().mode.paused
    assert posts(fake) == []
    res = sw.place(sell(), NOW)                               # stop-loss style sell still goes out
    assert res.status == "open" and len(posts(fake)) == 1
    res = sw.place(buy("b2"), NOW)                            # paused: the gate refuses buys
    assert res.guard == "LIVE_LOCKED" and "일시정지" in res.message


def test_mislabeled_side_never_skips_buy_checks():
    d, sw, fake = build(quote="150.00")
    sw.sync(NOW)
    set_paused(d, True, "x")
    res = sw.place(buy(), NOW)
    assert res.guard == "LIVE_LOCKED" and "일시정지" in res.message
    set_paused(d, False)
    res = sw.place(buy("b2"), NOW)
    assert res.guard == "HARD_LIMIT"
    assert posts(fake) == []


def test_sell_of_a_holding_the_bot_does_not_own_refused():
    d, sw, fake = build(holdings=[("TSLA", 5, "200.0", "50.00")])
    kv(d, "kis_ack_unknown", {"TSLA": 5})
    sw.sync(NOW)
    res = sw.place(sell(ticker="TSLA", qty=1), NOW)
    assert res.status == "rejected" and posts(fake) == []


def test_second_sell_never_reaches_acknowledged_user_shares():
    # bot owns 3 AAPL, the user 2 more (acknowledged): an open sell of 3 leaves nothing more for the bot
    d, sw, fake = build(holdings=[("AAPL", 5, "50.0", "50.00")])
    add_bot_buy(d, "AAPL", qty=3, price=50.0)
    kv(d, "kis_ack_unknown", {"AAPL": 2})
    sw.sync(NOW)
    assert not d.runtime().mode.paused
    assert sw.place(sell("s1", qty=3), NOW).status == "open"
    res = sw.place(sell("s2", qty=2), NOW)
    assert res.status == "rejected" and res.guard == "NOT_OWNED"
    assert len(posts(fake)) == 1


# ------------------------------------------------------------------ errors
def test_auth_error_pauses_and_alerts():
    d, sw, fake = build()
    sw.sync(NOW)
    fake.fail_next(ORDER_PATH, "auth")
    res = sw.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "KIS_AUTH"
    cfg = d.runtime()
    assert cfg.mode.paused and "실전 연결 오류" in cfg.mode.pause_reason
    sent = texts(d, "실전")
    assert sent and all(APP_KEY not in m.text and APP_SECRET not in m.text for m in d.notifier.messages)


def test_schema_error_on_read_pauses_and_alerts():
    d, sw, fake = build()
    sw.sync(NOW)
    sw.live.invalidate()
    fake.set("GET", PRESENT_PATH, body={"rt_cd": "0", "msg_cd": "x", "msg1": "ok", "output2": "garbage"})
    with pytest.raises(Exception):
        sw.cash()
    assert d.runtime().mode.paused and "실전 연결 오류" in d.runtime().mode.pause_reason


def test_three_consecutive_errors_pause():
    d, sw, fake = build()
    sw.sync(NOW)
    fake.set("POST", ORDER_PATH, body=order_error_body())
    for k, t in enumerate(("AAPL", "MSFT")):
        assert sw.place(buy(f"b{k}", ticker=t), NOW).guard == "KIS_API"
    assert not d.runtime().mode.paused
    assert sw.place(buy("b9", ticker="NVDA"), NOW).guard == "KIS_API"
    cfg = d.runtime()
    assert cfg.mode.paused and "연속" in cfg.mode.pause_reason
    assert len(texts(d, "연속 3회")) == 1


def test_success_resets_the_error_count():
    d, sw, fake = build()
    sw.sync(NOW)
    fake.set("POST", ORDER_PATH, body=order_error_body())
    sw.place(buy("b1", ticker="AAPL"), NOW)
    sw.place(buy("b2", ticker="MSFT"), NOW)
    fake.set("POST", ORDER_PATH, body=order_body("0000777"))
    assert sw.place(buy("b3", ticker="NVDA"), NOW).status == "open"
    fake.set("POST", ORDER_PATH, body=order_error_body())
    sw.place(buy("b4", ticker="AMZN"), NOW)
    assert not d.runtime().mode.paused


# ------------------------------------------------------------------ restart / sync
def test_restart_with_real_mode_does_not_trade_before_sync():
    d, sw, fake = build()
    res = sw.place(buy("b1"), NOW)                            # fresh process, real mode, not synced yet
    assert res.status == "deferred" and res.guard == "LIVE_LOCKED" and "동기화" in res.message
    assert posts(fake) == []
    with d.session_factory() as s:                            # kept for a later run, not thrown away
        assert s.execute(select(OrderRow.status).where(OrderRow.idempotency_key == "b1")).scalar_one() == "staged"
    assert sw.sync(NOW) is True
    assert sw.place(buy("b1"), NOW).status == "open"
    assert len(posts(fake)) == 1


def test_startup_catch_up_syncs_before_trading():
    from stockbot.scheduler import catch_up

    d, sw, fake = build()
    catch_up(d, DailyCycle(d), NOW)
    assert sw.synced
    assert fake.calls_to(BALANCE_PATH) and fake.calls_to(CCNL_PATH)
    assert read_kv(d, "live_lease")["id"] == sw.instance_id


def test_sync_marks_interrupted_sends_unknown():
    d, sw, fake = build()
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="mid", ticker="AAPL", side="buy", qty=1, kind="new_buy", limit_price=50.25,
                       status="sending", created_at=NOW.replace(tzinfo=None), broker="kis_live",
                       message=f"SENT={NOW.isoformat()}"))
        s.commit()
    sw.sync(NOW)
    with d.session_factory() as s:
        assert s.execute(select(OrderRow.status).where(OrderRow.idempotency_key == "mid")).scalar_one() == "unknown"


def test_sync_failure_pauses_and_keeps_gate_closed():
    d, sw, fake = build()  # an API-shape failure (not temporary trouble, see test_live_transient.py)
    fake.set("GET", BALANCE_PATH, body={"rt_cd": "0", "msg_cd": "x", "msg1": "ok", "output1": "garbage"})
    assert sw.sync(NOW) is False
    assert not sw.synced
    cfg = d.runtime()
    assert cfg.mode.paused and cfg.mode.pause_reason.startswith("실전 연결 오류")
    assert texts(d, "동기화 실패")
    res = sw.place(sell(), NOW)                               # even a sell waits for a good sync
    assert res.guard == "LIVE_LOCKED" and posts(fake) == []


def test_pause_survives_restart(tmp_path):
    from stockbot.app_factory import build_deps
    from stockbot.db import init_db, make_engine, make_session_factory

    engine = make_engine(f"sqlite:///{Path(tmp_path) / 'bot.db'}")
    init_db(engine)
    sf = make_session_factory(engine)
    settings = live_settings(data_dir=tmp_path, kis_live_app_key=APP_KEY, kis_live_app_secret=APP_SECRET,
                             kis_live_account="12345678-01")
    d1 = build_deps(settings, session_factory=sf)
    assert isinstance(d1.broker, SwitchingBroker) and isinstance(d1.real_broker, KisBroker)
    assert d1.executor.broker is d1.broker and d1.broker.live is d1.real_broker and d1.live_gate is d1.broker.gate
    set_paused(d1, True, "사용자 긴급 정지")
    d2 = build_deps(settings, session_factory=sf)
    assert d2.runtime().mode.paused and d2.runtime().mode.pause_reason == "사용자 긴급 정지"
    assert d2.broker.instance_id != d1.broker.instance_id


def test_build_deps_without_live_env_has_no_real_broker(tmp_path):
    from stockbot.app_factory import build_deps
    from stockbot.db import init_db, make_engine, make_session_factory

    engine = make_engine("sqlite://")
    init_db(engine)
    d = build_deps(live_settings(data_dir=tmp_path, kis_live_app_key=APP_KEY), session_factory=make_session_factory(engine))
    assert d.real_broker is None and isinstance(d.broker, SwitchingBroker) and d.broker.live is None
    set_mode(d, "real")
    res = d.broker.place(buy(), NOW)
    assert res.status == "rejected" and res.guard == "LIVE_LOCKED"


# ------------------------------------------------------------------ foreign state
def test_manual_holdings_hidden_and_alerted():
    d, sw, fake = build(holdings=[("AAPL", 3, "150.0", "50.00"), ("TSLA", 5, "200.0", "50.00")])
    add_bot_buy(d, "AAPL", qty=3)
    assert sw.sync(NOW) is True
    assert set(sw.positions()) == {"AAPL"} and sw.positions()["AAPL"].qty == 3
    cfg = d.runtime()
    assert cfg.mode.paused and cfg.mode.pause_reason == "실계좌에 봇이 모르는 보유/주문"
    assert len(texts(d, "TSLA")) == 1
    sw.sync(NOW + timedelta(minutes=1))
    assert len(texts(d, "TSLA")) == 1                         # one alert, not one per sync
    svc = CommandService(d, d.settings)
    svc.handle_text(111, "/resume", NOW)
    svc.handle_text(111, "1234", NOW)
    assert not d.runtime().mode.paused
    assert read_kv(d, "kis_ack_unknown") == {"TSLA": 5}
    sw.sync(NOW + timedelta(minutes=2))
    assert not d.runtime().mode.paused
    assert set(sw.positions()) == {"AAPL"}                    # still untouched
    assert len(texts(d, "TSLA")) == 1


def test_extra_shares_of_a_bot_ticker_are_capped_and_flagged():
    d, sw, fake = build(holdings=[("AAPL", 5, "150.0", "50.00")])
    add_bot_buy(d, "AAPL", qty=3)
    sw.sync(NOW)
    assert sw.positions()["AAPL"].qty == 3                    # never sells the user's 2 extra shares
    assert d.runtime().mode.paused


def test_foreign_order_pauses_buys():
    d, sw, fake = build()
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("7777777", pdno="NVDA", ord_qty=2)]))
    assert sw.sync(NOW) is True
    cfg = d.runtime()
    assert cfg.mode.paused and cfg.mode.pause_reason == "실계좌에 봇이 모르는 보유/주문"
    assert len(texts(d, "7777777")) == 1
    res = sw.place(buy(), NOW)
    assert res.guard == "LIVE_LOCKED" and posts(fake) == []


def test_own_orders_are_not_foreign():
    d, sw, fake = build()
    sw.sync(NOW)
    assert sw.place(buy(), NOW).status == "open"
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", pdno="AAPL", ord_qty=1, ord_dt="20261202")]))
    sw.sync(NOW + timedelta(minutes=1))
    assert not d.runtime().mode.paused


def test_restored_old_backup_blocks_buys():
    # the DB lacks the bot's last filled MSFT buy (an old backup was restored) and the check is 3 days old
    d, sw, fake = build(holdings=[("MSFT", 2, "300.0", "50.00")], check_at=NOW - timedelta(days=3))
    res = sw.place(buy("b1"), NOW)
    assert res.guard == "LIVE_LOCKED" and "연결 테스트" in res.message and "동기화" in res.message
    assert sw.sync(NOW) is True
    assert sw.positions() == {}
    assert d.runtime().mode.paused
    res = sw.place(buy("b2"), NOW)
    assert res.guard == "LIVE_LOCKED" and "일시정지" in res.message
    assert posts(fake) == []


# ------------------------------------------------------------------ instances / stale rows
def test_second_instance_cannot_trade_live():
    d, first, fake = build()
    second = new_instance(d, fake, d.kis_clock)
    assert first.sync(NOW) is True
    res = second.place(buy("b1"), NOW)
    assert res.status == "deferred" and res.guard == "LIVE_LOCKED"
    assert second.sync(NOW + timedelta(minutes=1)) is False   # the lease is held and fresh
    res = second.place(buy("b2"), NOW + timedelta(minutes=1))
    assert res.guard == "LIVE_LOCKED" and "다른 인스턴스가 실전 주문 중" in res.message
    assert posts(fake) == []
    assert first.place(buy("b3"), NOW + timedelta(minutes=2)).status == "open"


def test_stale_lease_is_taken_by_a_new_instance():
    d, first, fake = build()
    first.sync(NOW)
    later = NOW + timedelta(minutes=11)
    d.kis_clock.t = later.timestamp()
    second = new_instance(d, fake, d.kis_clock)
    assert second.sync(later) is True
    assert read_kv(d, "live_lease")["id"] == second.instance_id
    res = first.place(buy("b1"), later)
    assert res.guard == "LIVE_LOCKED" and "다른 인스턴스" in res.message


def test_order_staged_before_live_switch_refused():
    from stockbot.telegram.commands import set_broker_mode

    d, sw, fake = build(mode="paper", live_since=None)
    FrozenDT.value = NOW - timedelta(hours=2)
    d.executor.stage([buy("old")], d.runtime().mode.model_copy(update={"automation": "auto"}), True, NOW)
    FrozenDT.value = NOW
    ok, _ = set_broker_mode(d, "real", NOW - timedelta(hours=1))
    assert ok
    assert read_kv(d, "live_since") == (NOW - timedelta(hours=1)).isoformat()
    sw.sync(NOW)
    res = sw.place(buy("old"), NOW)
    assert res.status == "rejected" and res.guard == "LIVE_LOCKED" and "실전 전환 전에 만든 주문" in res.message
    assert sw.place(buy("new"), NOW).status == "open"
    assert len(posts(fake)) == 1


def test_real_mode_without_live_since_refuses():
    d, sw, fake = build(live_since=None)
    sw.sync(NOW)
    res = sw.place(buy(), NOW)
    assert res.guard == "LIVE_LOCKED" and posts(fake) == []


def test_refusal_never_touches_an_order_already_sent():
    d, sw, fake = build()
    sw.sync(NOW)
    assert sw.place(buy(), NOW).status == "open"
    set_paused(d, True, "x")
    res = sw.place(buy(), NOW)                                # same key again while the gate is closed
    assert res.status == "open"
    with d.session_factory() as s:
        assert s.execute(select(OrderRow.status)).scalar_one() == "open"


# ------------------------------------------------------------------ fix round 1
def auto_mode(d):
    return d.runtime().mode.model_copy(update={"automation": "auto"})


def test_real_paper_real_round_trip_never_reuses_old_sync():
    from stockbot.telegram.commands import set_broker_mode

    d, sw, fake = build()
    assert sw.sync(NOW) is True
    ok, _ = set_broker_mode(d, "paper", NOW)
    assert ok and not sw.synced                                # the gate closes on every mode change
    FrozenDT.value = NOW + timedelta(minutes=1)
    d.executor.stage([buy("paperbuy")], auto_mode(d), True, NOW)  # a paper-sized order, staged in paper
    set_mode(d, "real")                                       # back to real without a new switch time
    res = sw.place(buy("paperbuy"), NOW + timedelta(minutes=2))
    assert res.status == "deferred" and res.guard == "LIVE_LOCKED" and posts(fake) == []
    set_mode(d, "paper")
    ok, _ = set_broker_mode(d, "real", NOW + timedelta(minutes=3))  # new live_since first, then a fresh sync
    assert ok and sw.synced
    res = sw.place(buy("paperbuy"), NOW + timedelta(minutes=4))
    assert res.status == "rejected" and "실전 전환 전에 만든 주문" in res.message
    assert posts(fake) == []


def test_sync_only_counts_for_its_live_since():
    d, sw, fake = build()
    sw.sync(NOW)
    kv(d, "live_since", (NOW - timedelta(minutes=1)).isoformat())  # switched again (e.g. by another process)
    res = sw.place(buy(), NOW)
    assert res.status == "deferred" and "재전환" in res.message and posts(fake) == []
    sw.sync(NOW)
    assert sw.place(buy(), NOW).status == "open"


def test_mode_paper_keeps_reconciling_live_orders():
    from stockbot.telegram.commands import set_broker_mode

    d, sw, fake = build(holdings=[("MSFT", 2, "50.0", "50.00")])
    add_bot_buy(d, "MSFT", qty=2, price=50.0)
    sw.sync(NOW)
    assert sw.place(buy("live1"), NOW).status == "open"
    ok, msg = set_broker_mode(d, "paper", NOW)
    assert ok and "MSFT × 2주" in msg and "손절" in msg and "1건" in msg
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000123", ord_qty=1, filled=1, price="50.20")]))
    d.clock.now = NOW + timedelta(minutes=5)
    res = DailyCycle(d).at_open(SESSION, NOW + timedelta(minutes=5))
    assert ("filled", "AAPL") in [(r.status, r.ticker) for r in res]
    with d.session_factory() as s:
        row = s.execute(select(OrderRow).where(OrderRow.idempotency_key == "live1")).scalar_one()
        assert row.status == "filled" and row.fill_qty == 1
    assert len(posts(fake)) == 1                              # no new live order of any kind


def test_paper_mode_post_close_finalises_live_orders():
    after = SESS.close_kst + timedelta(minutes=30)
    d, sw, fake = build(mode="paper", now=after)
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="o1", ticker="AAPL", side="buy", qty=2, kind="new_buy", limit_price=50.25,
                       status="open", created_at=NOW.replace(tzinfo=None), broker="kis_live",
                       message="ODNO=0000321;ODT=20261202"))
        s.commit()
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000321", ord_qty=2, filled=1, price="50.10",
                                                        remaining=1)]))
    DailyCycle(d).post_close(SESSION, after)
    with d.session_factory() as s:
        row = s.execute(select(OrderRow).where(OrderRow.idempotency_key == "o1")).scalar_one()
        assert row.status == "expired" and row.fill_qty == 1    # day order over: only the filled part
    assert posts(fake) == [] and fake.calls_to(CANCEL_PATH) == []


def test_catch_up_reconciles_in_paper_mode():
    from stockbot.scheduler import catch_up

    d, sw, fake = build(mode="paper")
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="o1", ticker="AAPL", side="buy", qty=1, kind="new_buy", limit_price=50.25,
                       status="open", created_at=NOW.replace(tzinfo=None), broker="kis_live",
                       message="ODNO=0000321;ODT=20261202"))
        s.commit()
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000321", ord_qty=1, filled=1, price="50.10")]))
    ran = catch_up(d, DailyCycle(d), NOW)
    assert ran[0][0] == "live_reconcile"
    with d.session_factory() as s:
        assert s.execute(select(OrderRow.status).where(OrderRow.idempotency_key == "o1")).scalar_one() == "filled"
    assert posts(fake) == [] and not sw.synced                 # reconciling never opens the gate


def test_paper_reconcile_needs_the_lease():
    d, sw, fake = build(mode="paper")
    kv(d, "live_lease", {"id": "someone-else", "at": NOW.isoformat()})
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="o1", ticker="AAPL", side="buy", qty=1, kind="new_buy", limit_price=50.25,
                       status="open", created_at=NOW.replace(tzinfo=None), broker="kis_live",
                       message="ODNO=0000321;ODT=20261202"))
        s.commit()
    assert sw.reconcile_live(NOW) == []
    assert fake.calls_to(CCNL_PATH) == []


def test_staged_sell_waits_for_sync_then_goes_out():
    d, sw, fake = build(holdings=[("AAPL", 1, "50.0", "50.00")])
    add_bot_buy(d, "AAPL", qty=1, price=50.0)
    d.executor.stage([sell("stop1")], auto_mode(d), True, NOW)
    res = d.executor.execute_ready(NOW)                       # right after a restart: not synced yet
    assert [(r.status, r.guard) for r in res] == [("deferred", "LIVE_LOCKED")]
    assert sw.sync(NOW) is True
    res = d.executor.execute_ready(NOW + timedelta(minutes=1))
    assert [r.status for r in res] == ["open"] and len(posts(fake)) == 1


def test_released_lease_lets_the_next_start_sync_at_once():
    d, first, fake = build()
    assert first.sync(NOW) is True
    first.release_lease()                                     # graceful shutdown
    second = new_instance(d, fake, d.kis_clock)
    assert second.sync(NOW + timedelta(minutes=1)) is True


def test_lease_alert_does_not_blame_another_instance():
    d, first, fake = build()
    first.sync(NOW)
    second = new_instance(d, fake, d.kis_clock)               # e.g. this bot restarted without a clean stop
    assert second.sync(NOW + timedelta(minutes=1)) is False
    assert texts(d, "직전 실행")
    assert not texts(d, "다른 인스턴스가 실전 주문 중")


def test_cash_check_counts_own_unfilled_buys():
    d, sw, fake = build(cash="100.00")
    sw.sync(NOW)
    assert sw.place(buy("b1"), NOW).status == "open"          # $50.25 still open on KIS
    fake.set("POST", ORDER_PATH, body=order_body("0000124"))
    res = sw.place(buy("b2", ticker="MSFT"), NOW)             # $100 − $50.25 < $50.25
    assert res.status == "rejected" and res.guard == "KIS_CASH"
    assert len(posts(fake)) == 1


def test_more_foreign_shares_than_acknowledged_flags_again():
    from stockbot.telegram.commands import resume_trading

    d, sw, fake = build(holdings=[("TSLA", 5, "200.0", "50.00")])
    sw.sync(NOW)
    assert d.runtime().mode.paused
    assert resume_trading(d) == ["TSLA×5"]
    sw.sync(NOW + timedelta(minutes=1))
    assert not d.runtime().mode.paused
    fake.set("GET", BALANCE_PATH, body=balance_body([("TSLA", 7, "200.0", "50.00")]))
    sw.sync(NOW + timedelta(minutes=2))
    assert d.runtime().mode.paused
    assert texts(d, "TSLA 7주")


def test_old_list_acknowledgement_needs_reack():
    d, sw, fake = build(holdings=[("TSLA", 5, "200.0", "50.00")])
    kv(d, "kis_ack_unknown", ["TSLA"])                         # format without quantities: fail closed
    sw.sync(NOW)
    assert d.runtime().mode.paused


def test_session_orders_reads_the_session_ccnl():
    d, sw, fake = build()
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000555", pdno="NVDA", ord_qty=3)]))
    orders = sw.live.session_orders(NOW)
    assert [(o.odno, o.ticker, o.ord_qty) for o in orders] == [("0000555", "NVDA", 3)]
    params = fake.calls_to(CCNL_PATH)[0].params
    assert (params["ORD_STRT_DT"], params["ORD_END_DT"]) == ("20261201", "20261202")


# ------------------------------------------------------------------ daily pipeline in real mode
def test_pre_open_syncs_and_sets_loss_baseline():
    pre = SESS.open_kst - timedelta(minutes=30)
    d, sw, fake = build(now=pre)
    DailyCycle(d).pre_open(SESSION, pre)
    assert sw.synced
    assert read_kv(d, "kis_day_start") == {"date": SESSION.isoformat(), "equity": 512.30}


def test_post_close_finalises_live_orders():
    after = SESS.close_kst + timedelta(minutes=30)
    d, sw, fake = build(now=after)
    assert sw.sync(after) is True                             # already synced: post_close itself must finalise
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="o1", ticker="AAPL", side="buy", qty=1, kind="new_buy", limit_price=50.25,
                       status="open", created_at=NOW.replace(tzinfo=None), broker="kis_live",
                       message="ODNO=0000321;ODT=20261202"))
        s.commit()
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000321", ord_qty=1, filled=1, price="50.10")]))
    DailyCycle(d).post_close(SESSION, after)
    with d.session_factory() as s:
        row = s.execute(select(OrderRow).where(OrderRow.idempotency_key == "o1")).scalar_one()
        assert row.status == "filled" and row.fill_qty == 1


def test_at_open_unknown_order_is_not_a_stale_quote():
    d, sw, fake = build()
    sw.sync(NOW)
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key="st1", ticker="AAPL", side="buy", qty=1, kind="new_buy", status="staged",
                       needs_approval=False, created_at=NOW.replace(tzinfo=None), broker=""))
        s.commit()
    fake.fail_next(ORDER_PATH, "timeout")
    res = DailyCycle(d).at_open(SESSION, NOW, final=True)
    assert [(r.status, r.guard) for r in res] == [("deferred", "KIS_UNKNOWN")]
    assert not d.runtime().mode.paused
    assert not texts(d, "시세 지연")


def test_at_open_syncs_when_not_synced():
    d, sw, fake = build()
    DailyCycle(d).at_open(SESSION, NOW)
    assert sw.synced
