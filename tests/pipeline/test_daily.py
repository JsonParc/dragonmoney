from datetime import timedelta, timezone

from engine_helpers import SEAT_IDS, body
from pipe_fakes import NOW, OPEN, SESSION, make_deps, staged_orders

from stockbot.llm.base import LLMResponse
from stockbot.models import OrderRow
from stockbot.pipeline.daily import DailyCycle
from stockbot.risk.rules import OrderIntent
from stockbot.settings_store import load_runtime


def test_post_close_debates_only_screened():
    deps = make_deps()
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    assert len(rep.debates) == 5 and rep.staged  # 7 bullish tickers, top 5 debated


def test_daily_buy_cap_trims_instead_of_pausing():
    deps = make_deps()
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    buys = [o for o in staged_orders(deps) if o.side == "buy"]
    assert not rep.paused and 0 < len(buys) < 5
    assert sum(o.qty * 101 for o in buys) <= 0.30 * 10_000
    assert any("하루 매수 한도" in why for _, why in rep.rejected)


def test_semi_mode_buys_wait_for_approval():
    deps = make_deps()
    DailyCycle(deps).post_close(SESSION, NOW)
    assert all(o.needs_approval for o in staged_orders(deps) if o.side == "buy")
    assert any(m.buttons for m in deps.notifier.messages)


def test_degraded_health_blocks_buys():
    deps = make_deps()

    class DeadSource:
        def fetch(self, since, tickers):
            raise RuntimeError("feed down")
    deps.news_sources = [DeadSource()]
    for _ in range(2):
        deps.health.record("news", False, "x", NOW)
    rep = DailyCycle(deps).post_close(SESSION, NOW)  # third consecutive news failure -> degraded
    assert rep.debates and all(o.side == "sell" for o in staged_orders(deps))
    assert any("장애" in n for n in rep.notes)


def test_guard_trip_pauses_and_notifies():
    deps = make_deps()
    for k in range(3):  # three round trips on UP3 inside the window
        for side in ("buy", "sell"):
            deps.broker.place(OrderIntent(ticker="UP3", side=side, qty=1, kind="new_buy" if side == "buy" else "sell",
                                          reason="x", idempotency_key=f"churn:{k}:{side}"), NOW - timedelta(days=1))
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    assert rep.paused and any("자동 정지" in m.text for m in deps.notifier.messages)
    with deps.session_factory() as s:
        assert load_runtime(s).mode.paused
    assert all(o.side == "sell" for o in staged_orders(deps))


def test_open_rerun_does_not_duplicate():
    deps = make_deps(automation="auto")
    c = DailyCycle(deps)
    c.post_close(SESSION, NOW)
    n_staged = len(staged_orders(deps))
    deps.clock.now = OPEN
    c.at_open(SESSION, OPEN)
    c.at_open(SESSION, OPEN)
    with deps.session_factory() as s:
        filled = s.query(OrderRow).filter(OrderRow.status == "filled").count()
    assert n_staged > 0 and filled == n_staged


def test_budget_alert_notifies_once():
    deps = make_deps()
    deps.budget.record(LLMResponse(text="", provider="p", model="m", cost_usd=8.5), NOW)
    c = DailyCycle(deps)
    c.post_close(SESSION, NOW)
    c.post_close(SESSION, NOW + timedelta(hours=1))
    assert sum("AI 비용" in m.text for m in deps.notifier.messages) == 1


def test_exposure_counts_live_orders_in_flight():
    deps = make_deps()
    created = (NOW - timedelta(hours=1)).astimezone(timezone.utc).replace(tzinfo=None)
    rows = [("sending", 1, None, None), ("executing", 1, None, None), ("unknown", 2, None, None),
            ("cancelling", 3, 1, 10.0), ("open", 4, 3, 10.0), ("expired", 5, 2, 9.0), ("expired", 6, 0, None),
            ("rejected", 7, None, None)]
    with deps.session_factory() as s:
        for k, (status, qty, fq, fp) in enumerate(rows):
            s.add(OrderRow(idempotency_key=f"live{k}", ticker=f"T{k}", side="buy", qty=qty, kind="new_buy",
                           limit_price=10.0, status=status, fill_qty=fq, fill_price=fp, created_at=created,
                           broker="kis_live"))
        s.commit()
    c = DailyCycle(deps)

    class Live:  # real mode: the active broker is kis_live
        name = "kis_live"
    deps.broker = Live()
    recent = {i.ticker: (i.qty, i.limit_price) for i in c._recent_orders(NOW)}
    assert recent == {"T0": (1, 10.0), "T1": (1, 10.0), "T2": (2, 10.0), "T3": (3, 10.0), "T4": (4, 10.0),
                      "T5": (2, 9.0)}                         # expired: only the filled part
    pending = {i.ticker: i.qty for i in c._pending_buys()}
    # in flight: the not-yet-filled part (the filled part is already a position)
    assert pending == {"T0": 1, "T1": 1, "T2": 2, "T3": 2, "T4": 1}


def _row(deps, key, broker, status, qty=1):
    created = (NOW - timedelta(hours=1)).astimezone(timezone.utc).replace(tzinfo=None)
    with deps.session_factory() as s:
        s.add(OrderRow(idempotency_key=key, ticker=key.upper(), side="buy", qty=qty, kind="new_buy",
                       limit_price=10.0, status=status, created_at=created, broker=broker))
        s.commit()


def test_exposure_counts_only_the_active_broker():
    deps = make_deps()
    _row(deps, "paperopen", "paper", "open")
    _row(deps, "paperfill", "paper", "filled")
    _row(deps, "liveunk", "kis_live", "unknown")
    _row(deps, "livefill", "kis_live", "filled")
    _row(deps, "staged", "", "staged")
    _row(deps, "livestaged", "kis_live", "staged")   # market-closed deferral: the active broker will run it
    c = DailyCycle(deps)
    # paper mode: stuck live rows never block paper
    assert {i.ticker for i in c._pending_buys()} == {"PAPEROPEN", "STAGED", "LIVESTAGED"}
    assert {i.ticker for i in c._recent_orders(NOW)} == {"PAPEROPEN", "PAPERFILL", "STAGED", "LIVESTAGED"}

    class Live:  # real mode: the active broker is kis_live
        name = "kis_live"
    deps.broker = Live()
    assert {i.ticker for i in c._pending_buys()} == {"LIVEUNK", "STAGED", "LIVESTAGED"}
    assert {i.ticker for i in c._recent_orders(NOW)} == {"LIVEUNK", "LIVEFILL", "STAGED", "LIVESTAGED"}


def test_price_failure_recorded_in_health():
    deps = make_deps()

    class Boom:
        def fetch(self, *a):
            raise RuntimeError("yahoo down")
    deps.prices._fetcher = Boom()
    deps.prices._sf = deps.session_factory
    DailyCycle(deps).post_close(SESSION, NOW)
    assert deps.health.status()["prices"]["ok"] is False
