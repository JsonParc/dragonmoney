"""Hard limits (env only) and the live double lock (spec 5.2, 5.3, 5.7)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pipe_fakes import make_deps
from sqlalchemy import select

from stockbot.broker.kis_client import KisError
from stockbot.broker.live_gate import LiveGate, daily_loss_guard
from stockbot.config import RuntimeConfig, Settings
from stockbot.market_calendar import KST, trading_session
from stockbot.models import OrderRow
from stockbot.risk.hard_limits import HardLimits, check_hard_limits, today_buy_usd
from stockbot.risk.rules import OrderIntent
from stockbot.settings_store import get_kv, set_kv

UTC = timezone.utc
SESSION = date(2026, 12, 1)                    # Tue; previous session Mon 2026-11-30
SESS = trading_session(SESSION)                # open 14:30 UTC (23:30 KST), close 21:00 UTC
PREV = trading_session(date(2026, 11, 30))
NOW = SESS.open_kst + timedelta(hours=1)       # market open


def live_settings(**over) -> Settings:
    kw = dict(_env_file=None, web_password="pw", pin="1234", secret_key="k", telegram_chat_ids=[111],
              live_trading_enabled=True, live_max_order_usd=100, live_max_daily_buy_usd=200,
              live_max_daily_loss_usd=30)
    kw.update(over)
    return Settings(**kw)


def real_runtime(paused=False, reason=None) -> RuntimeConfig:
    cfg = RuntimeConfig()
    cfg.mode.broker = "real"
    cfg.mode.paused, cfg.mode.pause_reason = paused, reason
    return cfg


def store_check(sf, env="kis_live", at=None):
    with sf() as s:
        set_kv(s, "kis_check_ok", {"env": env, "at": at if at is not None else (NOW - timedelta(hours=1)).isoformat()})
        s.commit()


def open_gate(sf, settings=None, runtime=None):
    store_check(sf)
    rt = runtime or real_runtime()
    g = LiveGate(settings or live_settings(), sf, lambda: rt, lambda: NOW)
    g.mark_synced()
    return g


def buy(qty=1, ticker="AAPL"):
    return OrderIntent(ticker=ticker, side="buy", qty=qty, kind="new_buy", reason="t", idempotency_key=f"k:{ticker}")


def sell(qty=1, ticker="AAPL"):
    return OrderIntent(ticker=ticker, side="sell", qty=qty, kind="sell", reason="t", idempotency_key=f"s:{ticker}")


def naive(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(tzinfo=None)


_n = 0


def add_row(sf, *, side="buy", status="filled", qty=1, limit=150.0, created=None, broker="kis_live",
            fill_qty=None, fill_price=None, filled_at=None, message=None):
    global _n
    _n += 1
    with sf() as s:
        s.add(OrderRow(idempotency_key=f"row{_n}", ticker="AAPL", side=side, qty=qty, kind="new_buy",
                       limit_price=limit, status=status, fill_qty=fill_qty, fill_price=fill_price,
                       created_at=naive(created or SESS.open_kst + timedelta(minutes=10)),
                       filled_at=naive(filled_at) if filled_at else None, message=message, broker=broker))
        s.commit()


# ------------------------------------------------------------------ gate
def test_gate_closed_by_default(session_factory):
    s = Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k")
    g = LiveGate(s, session_factory, RuntimeConfig, lambda: NOW)
    reasons = g.reasons(NOW)
    assert any("STOCKBOT_LIVE_TRADING_ENABLED" in r for r in reasons)
    # every other condition is unmet too, and all of them are reported
    assert len(reasons) == 5


def test_gate_open_when_all_met(session_factory):
    assert open_gate(session_factory).reasons(NOW) == []


CASES = {
    "env": ("STOCKBOT_LIVE_TRADING_ENABLED", dict(settings=dict(live_trading_enabled=False))),
    "mode": ("실전 모드", dict(runtime=RuntimeConfig())),
    "check_missing": ("연결 테스트", dict(check=None)),
    "check_other_env": ("연결 테스트", dict(check={"env": "kis_mock", "at": (NOW - timedelta(hours=1)).isoformat()})),
    "check_bad_time": ("연결 테스트", dict(check={"env": "kis_live", "at": "not-a-time"})),
    "check_not_dict": ("연결 테스트", dict(check="ok")),
    "synced": ("계좌 동기화 전", dict(synced=False)),
    "paused": ("일시정지", dict(runtime=real_runtime(True, "수동 정지 사유"))),
    "limits": ("하드 리밋", dict(settings=dict(live_max_order_usd=None))),
}


@pytest.mark.parametrize("name", list(CASES))
def test_gate_requires_every_condition(session_factory, name):
    word, change = CASES[name]
    if "check" in change:
        if change["check"] is not None:
            with session_factory() as s:
                set_kv(s, "kis_check_ok", change["check"])
                s.commit()
    else:
        store_check(session_factory)
    rt = change.get("runtime") or real_runtime()
    g = LiveGate(live_settings(**change.get("settings", {})), session_factory, lambda: rt, lambda: NOW)
    if change.get("synced", True):
        g.mark_synced()
    reasons = g.reasons(NOW)
    assert len(reasons) == 1 and word in reasons[0], reasons
    if name == "paused":
        assert "수동 정지 사유" in reasons[0]


def test_pause_blocks_buys_only(session_factory):
    g = open_gate(session_factory, runtime=real_runtime(True, "실전 하루 손실 한도 초과"))
    assert g.reasons(NOW, side="sell") == []
    r = g.reasons(NOW, side="buy")
    assert len(r) == 1 and "일시정지" in r[0]
    assert g.reasons(NOW) == r  # buy is the default


def test_sells_still_need_every_other_condition(session_factory):
    rt = real_runtime(True, "x")
    g = LiveGate(live_settings(live_trading_enabled=False, live_max_order_usd=None), session_factory,
                 lambda: rt, lambda: NOW)
    r = g.reasons(NOW, side="sell")
    assert len(r) == 4 and not any("일시정지" in x for x in r)


def test_unknown_side_is_refused_like_a_buy(session_factory):
    g = open_gate(session_factory, runtime=real_runtime(True, "x"))
    r = g.reasons(NOW, side="short")
    assert any("주문 방향" in x for x in r) and any("일시정지" in x for x in r)


def test_reasons_in_fixed_order(session_factory):
    with session_factory() as s:
        set_kv(s, "kis_check_ok", {"env": "kis_mock", "at": NOW.isoformat()})
        s.commit()
    g = LiveGate(live_settings(live_trading_enabled=False, live_max_daily_loss_usd=None), session_factory,
                 lambda: real_runtime(True, "x"), lambda: NOW)
    r = g.reasons(NOW)
    assert ["STOCKBOT_LIVE_TRADING_ENABLED" in r[0], "연결 테스트" in r[1], "계좌 동기화 전" in r[2],
            "일시정지" in r[3], "하드 리밋" in r[4]] == [True] * 5 and len(r) == 5


def test_check_older_than_24h_closes_gate(session_factory):
    g = open_gate(session_factory)
    store_check(session_factory, at=(NOW - timedelta(hours=24, seconds=1)).isoformat())
    r = g.reasons(NOW)
    assert len(r) == 1 and "연결 테스트" in r[0]
    store_check(session_factory, at=(NOW - timedelta(hours=23, minutes=59)).isoformat())
    assert g.reasons(NOW) == []


def test_check_time_in_another_zone_or_naive(session_factory):
    g = open_gate(session_factory)
    store_check(session_factory, at=(NOW - timedelta(hours=2)).astimezone(KST).isoformat())
    assert g.reasons(NOW) == []
    store_check(session_factory, at=naive(NOW - timedelta(hours=25)).isoformat())  # naive = UTC
    assert len(g.reasons(NOW)) == 1


def test_check_from_the_future_closes_gate(session_factory):
    g = open_gate(session_factory)
    store_check(session_factory, at=(NOW + timedelta(hours=1)).isoformat())
    assert len(g.reasons(NOW)) == 1


def test_gate_uses_clock_when_now_omitted(session_factory):
    g = open_gate(session_factory)
    assert g.reasons() == []


def test_sync_flag_is_per_gate_instance(session_factory):
    open_gate(session_factory)
    fresh = LiveGate(live_settings(), session_factory, real_runtime, lambda: NOW)  # e.g. after a restart
    assert any("계좌 동기화 전" in r for r in fresh.reasons(NOW))


def test_runtime_read_failure_closes_gate(session_factory):
    def boom():
        raise RuntimeError("db down")
    store_check(session_factory)
    g = LiveGate(live_settings(), session_factory, boom, lambda: NOW)
    g.mark_synced()
    assert g.reasons(NOW)


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf")])
def test_nonsense_limit_counts_as_missing(session_factory, bad):
    assert HardLimits.from_settings(live_settings(live_max_daily_buy_usd=bad)).complete is False
    g = open_gate(session_factory, settings=live_settings(live_max_daily_buy_usd=bad))
    r = g.reasons(NOW)
    assert len(r) == 1 and "하드 리밋" in r[0]


# ------------------------------------------------------------------ hard limits
def test_limits_read_from_settings():
    lim = HardLimits.from_settings(live_settings())
    assert (lim.max_order_usd, lim.max_daily_buy_usd, lim.max_daily_loss_usd) == (100, 200, 30) and lim.complete


def test_order_over_max_refused():
    why = check_hard_limits(HardLimits(100, 200, 30), buy(1), 150.0, 0.0)
    assert why and "$100" in why
    assert check_hard_limits(HardLimits(100, 200, 30), buy(1), 99.5, 0.0) is None
    assert check_hard_limits(HardLimits(100, 200, 30), buy(2), 50.0, 0.0) is None    # exactly the cap
    assert check_hard_limits(HardLimits(100, 200, 30), buy(3), 33.34, 0.0)          # 100.02


def test_daily_buy_total_refused(session_factory):
    add_row(session_factory, status="filled", qty=1, limit=150.0)
    total = today_buy_usd(session_factory, "kis_live", SESSION)
    assert total == pytest.approx(150.0)
    why = check_hard_limits(HardLimits(100, 200, 30), buy(1), 80.0, total)
    assert why and "$200" in why
    assert check_hard_limits(HardLimits(100, 200, 30), buy(1), 50.0, total) is None


def test_sells_not_capped():
    assert check_hard_limits(HardLimits(100, 200, 30), sell(10), 500.0, 10_000.0) is None
    assert check_hard_limits(HardLimits(None, None, None), sell(10), 500.0, 0.0) is None


def test_missing_limit_refuses_everything(session_factory):
    assert HardLimits(None, 200, 30).complete is False
    assert HardLimits(100, None, 30).complete is False
    assert HardLimits(100, 200, None).complete is False
    assert check_hard_limits(HardLimits(None, 200, 30), buy(1), 1.0, 0.0)
    g = open_gate(session_factory, settings=live_settings(live_max_order_usd=None))
    assert any("하드 리밋" in r for r in g.reasons(NOW))


@pytest.mark.parametrize("price,today", [(float("nan"), 0.0), (0.0, 0.0), (-1.0, 0.0), (10.0, float("nan")),
                                         (10.0, -1.0)])
def test_nonsense_numbers_refuse_buys(price, today):
    assert check_hard_limits(HardLimits(100, 200, 30), buy(1), price, today)


def test_zero_qty_buy_refused():
    assert check_hard_limits(HardLimits(100, 200, 30), buy(0), 10.0, 0.0)


# ------------------------------------------------------------------ today's buys
def test_today_buy_counts_sent_statuses_only(session_factory):
    for st in ("sending", "open", "cancelling", "unknown", "filled"):
        add_row(session_factory, status=st, qty=1, limit=10.0)
    for st in ("staged", "executing", "rejected", "cancelled"):
        add_row(session_factory, status=st, qty=1, limit=1000.0)
    add_row(session_factory, status="expired", qty=5, limit=10.0, fill_qty=2, fill_price=9.0)   # 18
    add_row(session_factory, status="expired", qty=5, limit=10.0)                               # 0
    add_row(session_factory, side="sell", status="filled", qty=1, limit=1000.0)
    add_row(session_factory, broker="kis_mock", status="filled", qty=1, limit=1000.0)
    add_row(session_factory, broker="paper", status="filled", qty=1, limit=1000.0)
    assert today_buy_usd(session_factory, "kis_live", SESSION) == pytest.approx(50.0 + 18.0)


def test_today_buy_counts_orders_staged_before_the_open(session_factory):
    # the daily pipeline stages after the previous close and sends at the open: created_at is before the
    # session, the order still belongs to it
    staged_at = PREV.close_kst + timedelta(minutes=40)
    add_row(session_factory, status="open", qty=1, limit=120.0, created=staged_at,
            message=f"ODNO=0000001;ODT={SESSION:%Y%m%d}")
    add_row(session_factory, status="filled", qty=1, limit=30.0, created=staged_at,
            filled_at=SESS.open_kst + timedelta(minutes=5), message=f"ODNO=0000002;ODT={SESSION:%Y%m%d}")
    add_row(session_factory, status="unknown", qty=1, limit=7.0, created=staged_at,
            message=f"SENT={(SESS.open_kst + timedelta(minutes=1)).isoformat()}")
    add_row(session_factory, status="cancelling", qty=1, limit=3.0, created=staged_at, message="garbled")
    assert today_buy_usd(session_factory, "kis_live", SESSION) == pytest.approx(160.0)


def test_today_buy_excludes_orders_provably_sent_earlier(session_factory):
    staged_prev = PREV.open_kst - timedelta(hours=5)
    prev_date = PREV.date.strftime("%Y%m%d")
    # filled during the previous session
    add_row(session_factory, status="filled", qty=1, limit=100.0, created=staged_prev,
            filled_at=PREV.open_kst + timedelta(minutes=3), message=f"ODNO=1;ODT={prev_date}")
    # order date before this session's date
    add_row(session_factory, status="unknown", qty=1, limit=100.0, created=staged_prev,
            message=f"ODNO=2;ODT={prev_date}")
    # send time before this session's open
    add_row(session_factory, status="unknown", qty=1, limit=100.0, created=staged_prev,
            message=f"SENT={(PREV.open_kst + timedelta(minutes=1)).isoformat()}")
    # created after this session (+1 h margin): belongs to a later session
    add_row(session_factory, status="open", qty=1, limit=100.0, created=SESS.close_kst + timedelta(hours=1, minutes=1))
    assert today_buy_usd(session_factory, "kis_live", SESSION) == 0.0


def test_today_buy_created_in_session_always_counts(session_factory):
    # created inside the session window: counted even if other fields look older (never undercount)
    add_row(session_factory, status="filled", qty=2, limit=10.0, created=SESS.close_kst + timedelta(minutes=30),
            filled_at=PREV.open_kst, message="ODNO=9;ODT=20200101")
    assert today_buy_usd(session_factory, "kis_live", SESSION) == pytest.approx(20.0)


def test_today_buy_missing_limit_price_raises(session_factory):
    add_row(session_factory, status="open", qty=1, limit=None)
    with pytest.raises(ValueError):
        today_buy_usd(session_factory, "kis_live", SESSION)


def test_today_buy_non_trading_day_raises(session_factory):
    with pytest.raises(ValueError):
        today_buy_usd(session_factory, "kis_live", date(2026, 12, 5))  # Saturday


# ------------------------------------------------------------------ daily loss
class FakeBroker:
    def __init__(self, equity):
        self.value = equity

    def equity(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def loss_deps(cap=30):
    d = make_deps()
    d.settings = live_settings(live_max_daily_loss_usd=cap)
    return d


def test_daily_loss_pauses_and_alerts_once():
    d = loss_deps()
    b = FakeBroker(1000.0)
    assert daily_loss_guard(d, b, NOW) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == {"date": SESSION.isoformat(), "equity": 1000.0}
    b.value = 975.0
    assert daily_loss_guard(d, b, NOW + timedelta(minutes=10)) is False   # -25 within the $30 cap
    assert not d.runtime().mode.paused
    b.value = 960.0
    assert daily_loss_guard(d, b, NOW + timedelta(minutes=20)) is True
    cfg = d.runtime()
    assert cfg.mode.paused and cfg.mode.pause_reason == "실전 하루 손실 한도 초과"
    sent = [m.text for m in d.notifier.messages if "손실" in m.text]
    assert len(sent) == 1 and "$30" in sent[0]
    assert daily_loss_guard(d, b, NOW + timedelta(minutes=30)) is True
    assert len([m for m in d.notifier.messages if "손실" in m.text]) == 1


def test_daily_loss_alert_not_repeated_after_restart():
    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is False
    assert daily_loss_guard(d, FakeBroker(900.0), NOW) is True
    # new process: nothing in memory, the KV remembers the alert
    assert daily_loss_guard(d, FakeBroker(900.0), NOW + timedelta(minutes=5)) is True
    assert len([m for m in d.notifier.messages if "손실" in m.text]) == 1


def test_daily_loss_baseline_resets_next_session():
    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is False
    assert daily_loss_guard(d, FakeBroker(900.0), NOW) is True
    nxt = trading_session(date(2026, 12, 2)).open_kst + timedelta(minutes=5)
    assert daily_loss_guard(d, FakeBroker(900.0), nxt) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == {"date": "2026-12-02", "equity": 900.0}
    assert daily_loss_guard(d, FakeBroker(850.0), nxt + timedelta(minutes=5)) is True
    assert len([m for m in d.notifier.messages if "손실" in m.text]) == 2


def test_daily_loss_pre_open_call_files_under_upcoming_session():
    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), SESS.open_kst - timedelta(minutes=30)) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == {"date": SESSION.isoformat(), "equity": 1000.0}


def test_daily_loss_post_close_call_stays_on_closed_session():
    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), PREV.close_kst + timedelta(minutes=30)) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start")["date"] == PREV.date.isoformat()
    # past close + 1 h: the next session (here SESSION, across the night)
    assert daily_loss_guard(d, FakeBroker(990.0), PREV.close_kst + timedelta(hours=1, minutes=1)) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == {"date": SESSION.isoformat(), "equity": 990.0}


def test_daily_loss_baseline_from_pre_open_sync_pauses_in_session():
    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), SESS.open_kst - timedelta(minutes=30)) is False
    assert daily_loss_guard(d, FakeBroker(990.0), SESS.open_kst + timedelta(minutes=5)) is False  # same baseline
    assert daily_loss_guard(d, FakeBroker(950.0), SESS.open_kst + timedelta(hours=2)) is True
    assert d.runtime().mode.paused
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == {"date": SESSION.isoformat(), "equity": 1000.0}


@pytest.mark.parametrize("rec", ["junk", 5, [1], {"equity": 1000.0}, {"date": "nope", "equity": 1000.0},
                                 {"date": 20261201, "equity": 1000.0}])
def test_daily_loss_unreadable_baseline_record_fails_closed(rec):
    d = loss_deps()
    with d.session_factory() as s:
        set_kv(s, "kis_day_start", rec)
        s.commit()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is True
    assert d.runtime().mode.paused
    assert len([m for m in d.notifier.messages if "기준값" in m.text]) == 1
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") == rec  # not reset


def test_daily_loss_repause_after_resume_notes_once():
    from stockbot.telegram.commands import set_paused

    d = loss_deps()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is False
    assert daily_loss_guard(d, FakeBroker(900.0), NOW) is True
    set_paused(d, False)                                     # user /resume, still over the cap
    assert daily_loss_guard(d, FakeBroker(900.0), NOW + timedelta(minutes=1)) is True
    assert d.runtime().mode.paused
    notes = [m.text for m in d.notifier.messages if "다시 멈췄습니다" in m.text]
    assert len(notes) == 1 and "다음 장에 초기화" in notes[0]
    set_paused(d, False)
    assert daily_loss_guard(d, FakeBroker(900.0), NOW + timedelta(minutes=2)) is True
    assert len([m for m in d.notifier.messages if "다시 멈췄습니다" in m.text]) == 1
    assert len([m for m in d.notifier.messages if "손실 한도 초과:" in m.text]) == 1


def test_daily_loss_without_cap_does_nothing():
    d = loss_deps(cap=None)
    assert daily_loss_guard(d, FakeBroker(KisError("x")), NOW) is False
    with d.session_factory() as s:
        assert get_kv(s, "kis_day_start") is None


def test_daily_loss_equity_error_propagates():
    d = loss_deps()
    with pytest.raises(KisError):
        daily_loss_guard(d, FakeBroker(KisError("balance failed")), NOW)


def test_daily_loss_non_finite_equity_raises():
    d = loss_deps()
    with pytest.raises(KisError):
        daily_loss_guard(d, FakeBroker(float("nan")), NOW)


def test_daily_loss_corrupt_baseline_fails_closed():
    d = loss_deps()
    with d.session_factory() as s:
        set_kv(s, "kis_day_start", {"date": SESSION.isoformat(), "equity": "lots"})
        s.commit()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is True
    assert d.runtime().mode.paused


def test_daily_loss_notifier_failure_still_pauses():
    d = loss_deps()

    class Boom:
        messages = []

        def send(self, *a, **k):
            raise RuntimeError("telegram down")
    d.notifier = Boom()
    assert daily_loss_guard(d, FakeBroker(1000.0), NOW) is False
    assert daily_loss_guard(d, FakeBroker(900.0), NOW) is True
    assert d.runtime().mode.paused


# ------------------------------------------------------------------ not changeable at runtime
def test_limits_not_changeable_from_runtime():
    from stockbot.web.app import create_app

    d = make_deps()
    d.settings = live_settings()
    before = HardLimits.from_settings(d.settings)
    client = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: NOW))
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    raised = {"live_max_order_usd": 1e9, "live_max_daily_buy_usd": 1e9, "live_max_daily_loss_usd": 1e9,
              "live_trading_enabled": True}
    for body in (dict(raised), {"risk": dict(raised)}, {"mode": dict(raised)}):
        r = client.patch("/api/settings", json={**body, "pin": "1234"})
        assert r.status_code == 200  # RuntimeConfig ignores unknown keys: accepted, then dropped
        assert HardLimits.from_settings(d.settings) == before
        assert "live_max" not in str(d.runtime().model_dump(mode="json"))
    with d.session_factory() as s:
        from stockbot.models import RuntimeSetting
        assert all("live_max" not in str(row.value) for row in s.execute(select(RuntimeSetting)).scalars())
