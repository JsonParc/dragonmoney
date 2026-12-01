"""/stop emergency halt (no debates, no LLM, no buys, no ordinary sells; forced stop-loss keeps running) and
the stop-loss notices (Task 8, user decisions B1/B2)."""
from datetime import date, timedelta

import pytest
from engine_helpers import SEAT_IDS, _FreeBudget, body
from fastapi.testclient import TestClient
from pipe_fakes import NOW, OPEN, SESSION, hold, make_deps, news, series, staged_orders

from stockbot.broker.live_gate import LiveGate
from stockbot.config import ModeState, RiskConfig, RuntimeConfig, trading_halted
from stockbot.debate.seats import REFEREE_ID
from stockbot.models import OrderRow, PaperCash, PaperPosition, RuntimeSetting
from stockbot.notify import Message
from stockbot.pipeline.daily import DailyCycle
from stockbot.pipeline.news_watch import NewsWatcher
from stockbot.pipeline.stop_alerts import notify_stop_loss_decided, notify_stop_loss_updates
from stockbot.report.daily_report import send_daily_report
from stockbot.risk.portfolio import PortfolioView, PositionView
from stockbot.risk.rules import OrderIntent, apply_risk
from stockbot.settings_store import load_runtime
from stockbot.telegram.commands import CommandService, set_halted
from stockbot.web.app import create_app

OPEN_DAY = date(2024, 6, 4)
T = NOW + timedelta(hours=2)


def frames_with_nvda():
    out = {f"UP{k}": series(100, 101, last_vol=600_000 * k) for k in range(3, 10)}
    out["NVDA"] = series(100, 100)
    return out


def seed_position(deps, ticker, qty, avg):
    """A paper holding bought at `avg` (the stored close is the 'current' price)."""
    with deps.session_factory() as s:
        s.add(PaperPosition(ticker=ticker, qty=qty, avg_price=avg))
        s.get(PaperCash, 1).cash -= qty * avg
        s.commit()


def router_calls(deps) -> int:
    r = deps.engine.router
    return sum(len(c.calls) for chain in r.chains.values() for c in chain)


def texts(deps, word):
    return [m.text for m in deps.notifier.messages if word in m.text]


def ask(svc, text, now=T):
    r = svc.handle_text(111, text, now)
    return r.text if r else ""


def order(deps, key):
    with deps.session_factory() as s:
        return s.query(OrderRow).filter_by(idempotency_key=key).one()


def mode(deps):
    return deps.runtime().mode


# ------------------------------------------------------------------ the flag and the commands
def test_old_runtime_rows_load_without_halt_fields():
    deps = make_deps()
    data = RuntimeConfig().model_dump(mode="json")
    del data["mode"]["halted"], data["mode"]["halt_reason"]
    with deps.session_factory() as s:
        s.get(RuntimeSetting, "runtime").value = data
        s.commit()
        cfg = load_runtime(s)
    assert cfg.mode.halted is False and cfg.mode.halt_reason is None and not trading_halted(cfg)


def test_trading_halted_helper():
    cfg = RuntimeConfig()
    assert trading_halted(cfg) is False
    cfg.mode.halted = True
    assert trading_halted(cfg) is True and trading_halted(cfg.mode) is True


def test_stop_halts_without_pin_and_says_what_still_runs():
    deps = make_deps()
    svc = CommandService(deps, deps.settings)
    text = ask(svc, "/stop")
    assert text.startswith("⛔ 긴급 정지")
    assert "토론·AI 호출·매수·일반 매도를 멈췄습니다" in text and "강제 손절은 계속" in text and "/resume (PIN)" in text
    m = mode(deps)
    assert m.halted and m.halt_reason and m.paused
    status = ask(svc, "/status")
    assert "긴급 정지" in status and "일시정지" not in status.split("\n")[0]


def test_resume_clears_halt_and_pause_with_pin():
    deps = make_deps()
    svc = CommandService(deps, deps.settings)
    ask(svc, "/stop")
    ask(svc, "/resume")
    ask(svc, "0000")
    assert mode(deps).halted
    ask(svc, "/resume")
    assert "재개" in ask(svc, "1234")
    m = mode(deps)
    assert not m.halted and not m.paused and m.halt_reason is None and m.pause_reason is None


def test_pause_keeps_its_meaning_and_status_tells_them_apart():
    deps = make_deps()
    svc = CommandService(deps, deps.settings)
    text = ask(svc, "/pause")
    assert "신규 매수" in text and "/stop" in text
    m = mode(deps)
    assert m.paused and not m.halted
    first = ask(svc, "/status").split("\n")[0]
    assert "일시정지" in first and "긴급 정지" not in first


def test_help_and_menu_list_the_new_commands():
    from stockbot.telegram.commands import BOT_COMMANDS, HELP

    names = {c for c, _ in BOT_COMMANDS}
    for c in ("kischeck", "orders", "resolve", "resetloss", "stop", "pause"):
        assert c in names and f"/{c}" in HELP


def test_web_halt_is_pin_free_but_unhalt_needs_pin_and_resume_clears_both():
    deps = make_deps()
    c = TestClient(create_app(deps, deps.settings, static_dir=None, now_fn=lambda: T))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    assert c.patch("/api/settings", json={"mode": {"halted": True}}).status_code == 200
    assert mode(deps).halted
    assert c.patch("/api/settings", json={"mode": {"halted": False}}).status_code == 403
    ask(CommandService(deps, deps.settings), "/stop")
    assert c.patch("/api/settings", json={"mode": {"paused": False}}).status_code == 403
    assert c.patch("/api/settings", json={"mode": {"paused": False}, "pin": "1234"}).status_code == 200
    m = mode(deps)
    assert not m.halted and not m.paused


# ------------------------------------------------------------------ no LLM while halted
def test_halted_makes_zero_llm_calls():
    deps = make_deps(frames=frames_with_nvda())
    deps.router = deps.engine.router                           # reports and Q&A use the same counted router
    seed_position(deps, "UP3", 3, 150.0)                       # forced stop-loss
    hold(deps, "NVDA")
    svc = CommandService(deps, deps.settings)
    ask(svc, "/stop", NOW)
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    assert rep.debates == [] and any("긴급 정지" in n for n in rep.notes)
    assert [(o.ticker, o.kind) for o in staged_orders(deps)] == [("UP3", "stop_loss")]
    assert DailyCycle(deps).done("post_close", SESSION)        # grading/snapshot part still ran
    deps.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com", clock=deps.clock),
                               news("War breaks out as oil prices surge 12 percent", "marketwatch.com",
                                    clock=deps.clock))
    assert NewsWatcher(deps).poll(NOW) == []
    assert "긴급 정지" in ask(svc, "/ask 엔비디아 어때?")
    assert "긴급 정지" in ask(svc, "엔비디아 어때?")
    n = len(deps.notifier.messages)
    send_daily_report(deps, SESSION, NOW)
    assert len(deps.notifier.messages) > n                     # the report itself still goes out
    assert router_calls(deps) == 0


def test_same_flow_without_halt_does_call_the_llm():
    deps = make_deps(frames=frames_with_nvda())
    hold(deps, "NVDA")
    DailyCycle(deps).post_close(SESSION, NOW)
    assert router_calls(deps) > 0


# ------------------------------------------------------------------ orders while halted
def test_halted_open_runs_only_stop_loss_and_liquidation():
    deps = make_deps(automation="auto")
    seed_position(deps, "UP3", 3, 150.0)                       # stop-loss
    seed_position(deps, "UP4", 10, 101.0)
    svc = CommandService(deps, deps.settings)
    ask(svc, "/stop", NOW)
    DailyCycle(deps).post_close(SESSION, NOW)                  # stages the stop-loss only
    extra = [OrderIntent(ticker="UP4", side="sell", qty=4, kind="sell", reason="debate", idempotency_key="debate-sell"),
             OrderIntent(ticker="UP4", side="sell", qty=2, kind="trim", reason="debate", idempotency_key="debate-trim"),
             OrderIntent(ticker="UP5", side="buy", qty=1, kind="new_buy", reason="debate", idempotency_key="debate-buy"),
             OrderIntent(ticker="UP4", side="sell", qty=3, kind="sell", reason="사용자 전량 매도",
                         idempotency_key=f"liquidate:UP4:{NOW.isoformat()}")]
    deps.executor.stage(extra, ModeState(automation="auto"), True, OPEN)
    deps.clock.now = OPEN
    DailyCycle(deps).at_open(OPEN_DAY, OPEN)
    assert order(deps, "stop:UP3:2024-06-03").status == "filled"
    assert order(deps, f"liquidate:UP4:{NOW.isoformat()}").status == "filled"
    for key in ("debate-sell", "debate-trim", "debate-buy"):
        o = order(deps, key)
        assert o.status == "cancelled" and "정지" in o.message, key


def test_liquidate_still_works_while_halted():
    from pipe_fakes import MARKET_OPEN_NOW

    deps = make_deps()
    hold(deps, "UP3", qty=3)
    svc = CommandService(deps, deps.settings)
    ask(svc, "/stop", MARKET_OPEN_NOW)
    deps.clock.now = MARKET_OPEN_NOW
    ask(svc, "/liquidate", MARKET_OPEN_NOW)
    ask(svc, "1234", MARKET_OPEN_NOW)
    assert "filled" in svc.handle_callback(111, "liquidate:yes", MARKET_OPEN_NOW).text


def test_apply_risk_blocks_buys_and_ordinary_sells_when_halted():
    pf = PortfolioView(cash=10_000, positions={"A": PositionView(ticker="A", qty=10, avg_price=100, last_price=100)},
                       peak_equity=11_000)

    class Mkt:
        def last_price(self, t): return 100.0
        def adv_usd(self, t): return 1e12
        def adv_shares(self, t): return 1e10

    intents = [OrderIntent(ticker="A", side="sell", qty=1, kind="stop_loss", reason="x", idempotency_key="1"),
               OrderIntent(ticker="A", side="sell", qty=1, kind="trim", reason="x", idempotency_key="2"),
               OrderIntent(ticker="B", side="buy", qty=1, kind="new_buy", reason="x", idempotency_key="3")]
    out = apply_risk(intents, pf, Mkt(), 10_000, RiskConfig(), ModeState(halted=True), False)
    assert [i.kind for i in out.accepted] == ["stop_loss"]
    assert all("긴급 정지" in why for _, why in out.rejected) and len(out.rejected) == 2


def test_live_gate_refuses_buys_while_halted():
    deps = make_deps()
    cfg = deps.runtime()
    cfg.mode.halted = True
    deps.save_runtime(cfg)
    gate = LiveGate(deps.settings, deps.session_factory, deps.runtime, lambda: NOW)
    assert any("긴급 정지" in r for r in gate.reasons(NOW, side="buy"))
    assert not any("긴급 정지" in r for r in gate.reasons(NOW, side="sell"))


# ------------------------------------------------------------------ stop-loss notices
def test_stop_loss_decision_is_announced_once_with_the_threshold_in_force():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    cfg = deps.runtime()
    cfg.risk.stop_loss_pct = -0.10
    deps.save_runtime(cfg)
    DailyCycle(deps).post_close(SESSION, NOW)
    msgs = texts(deps, "강제 손절 결정")
    assert msgs == ["🛑 강제 손절 결정 (모의)\nUP3 3주 매도 예정\n평단 $150.00 → 현재 $101.00 (-32.7%)\n"
                    "기준: 손실 -10% 이하이면 강제 손절"]
    DailyCycle(deps).post_close(SESSION, NOW)                  # rerun: already staged, no second notice
    assert len(texts(deps, "강제 손절 결정")) == 1


def test_stop_loss_decision_while_halted_says_it_continues():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    ask(CommandService(deps, deps.settings), "/stop", NOW)
    DailyCycle(deps).post_close(SESSION, NOW)
    msgs = texts(deps, "강제 손절 결정")
    assert len(msgs) == 1 and msgs[0].endswith("긴급 정지 중이지만 손절은 계속됩니다")


def test_stop_loss_decision_label_follows_the_mode():
    deps = make_deps()
    cfg = deps.runtime()
    cfg.mode.broker = "real"
    deps.executor.stage([OrderIntent(ticker="AAPL", side="sell", qty=2, kind="stop_loss", reason="x",
                                     idempotency_key="stop:AAPL")], ModeState(), True, OPEN)
    oid = order(deps, "stop:AAPL").id
    pf = PortfolioView(cash=0, positions={"AAPL": PositionView(ticker="AAPL", qty=2, avg_price=100, last_price=80)},
                       peak_equity=200)
    notify_stop_loss_decided(deps, [oid], pf, cfg)
    assert texts(deps, "강제 손절 결정")[0].startswith("🛑 강제 손절 결정 (실전)\nAAPL 2주 매도 예정\n평단 $100.00 → 현재 $80.00 (-20.0%)")


def test_stop_loss_fill_is_announced_once():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    DailyCycle(deps).post_close(SESSION, NOW)
    deps.clock.now = OPEN
    DailyCycle(deps).at_open(OPEN_DAY, OPEN)
    msgs = texts(deps, "강제 손절 체결")
    assert len(msgs) == 1
    assert msgs[0].startswith("🛑 강제 손절 체결 (모의)\nUP3 3주 @ $100.95") and "실현 손익 -$" in msgs[0]
    DailyCycle(deps).at_open(OPEN_DAY, OPEN + timedelta(minutes=20))
    assert len(texts(deps, "강제 손절 체결")) == 1


def test_stop_loss_rejection_is_announced_with_reason():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    DailyCycle(deps).post_close(SESSION, NOW)
    with deps.session_factory() as s:                          # the shares are gone before the open
        s.get(PaperPosition, "UP3").qty = 0
        s.commit()
    deps.clock.now = OPEN
    DailyCycle(deps).at_open(OPEN_DAY, OPEN)
    msgs = texts(deps, "강제 손절 거절")
    assert len(msgs) == 1 and "(모의)" in msgs[0] and "UP3 3주" in msgs[0] and "사유: 보유 수량 없음" in msgs[0]


def test_stop_loss_deferred_then_expired_is_announced():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    DailyCycle(deps).post_close(SESSION, NOW)
    with deps.session_factory() as s:                          # a live refusal kept it staged (waiting for sync)
        r = s.query(OrderRow).filter_by(kind="stop_loss").one()
        r.message, r.guard_code = "계좌 동기화 전", "LIVE_LOCKED"
        s.commit()
    late = OPEN + timedelta(days=2)
    deps.clock.now = late
    DailyCycle(deps).at_open(OPEN_DAY, late)
    msgs = texts(deps, "강제 손절")
    expired = [m for m in msgs if "만료" in m]
    assert len(expired) == 1 and "UP3 3주" in expired[0] and "계좌 동기화 전" in expired[0]


# ------------------------------------------------------------------ Codex review: /stop arriving mid-run
def halt_after_first_debate(deps):
    """/stop arrives while a run is in progress: right after the first debate finishes."""
    real, calls = deps.engine.run, []

    def run(ctx, weights, *a, **kw):
        calls.append(ctx.ticker)
        out = real(ctx, weights, *a, **kw)
        if len(calls) == 1:
            set_halted(deps)
        return out

    deps.engine.run = run
    return calls


def test_stop_mid_post_close_starts_no_further_debate():
    deps = make_deps()
    calls = halt_after_first_debate(deps)
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    assert len(calls) == 1 and len(rep.debates) == 1          # 7 candidates, 5 would be debated
    assert [o for o in staged_orders(deps) if o.side == "buy"] == []


def test_stop_mid_news_watch_starts_no_further_emergency_debate():
    def run(halt):
        frames = {"NVDA": series(100, 100), "AMD": series(100, 100)}
        deps = make_deps(script={s: [body("SELL")] for s in SEAT_IDS}, frames=frames)
        hold(deps, "NVDA")
        hold(deps, "AMD")
        calls = halt_after_first_debate(deps) if halt else None
        deps.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com", clock=deps.clock),
                                   news("War breaks out as oil prices surge 12 percent", "marketwatch.com",
                                        clock=deps.clock))
        return NewsWatcher(deps).poll(NOW), calls

    assert len(run(False)[0]) == 2                             # control: both holdings get a debate
    ids, calls = run(True)
    assert len(ids) == 1 and len(calls) == 1


def test_no_llm_call_starts_after_stop_mid_debate():
    deps = make_deps()
    router = deps.engine.router
    # the app wires the persisted halt here (build_router; tested in test_router_refuses_every_call_while_halted).
    # A flag stands in for it: the seats run in worker threads and the in-memory test DB shares one connection
    # across threads, so a DB write from a worker thread is not reliable here.
    halted = {"on": False}
    router.blocked_fn = lambda: halted["on"]
    first = router.chains[SEAT_IDS[0]][0]
    orig = first.complete

    def complete(req):
        halted["on"] = True                                    # /stop during the first LLM call
        return orig(req)

    first.complete = complete
    DailyCycle(deps).post_close(SESSION, NOW)
    # the first round's seats run in parallel: those already started may finish, nothing new begins
    assert router_calls(deps) <= len(deps.engine.seats)
    assert router.calls_for(REFEREE_ID) == 0


def test_router_refuses_every_call_while_halted():
    from llm_fakes import ScriptedClient

    from stockbot.llm.base import LLMHalted, LLMRequest
    from stockbot.llm.router import LLMRouter, build_router

    client = ScriptedClient(["x"])
    r = LLMRouter({"reporter": [client]}, _FreeBudget(), blocked_fn=lambda: True)
    with pytest.raises(LLMHalted):
        r.complete("reporter", LLMRequest(system="s", user="u"), NOW)
    r.blocked_fn = lambda: 1 / 0                               # unreadable state: fail closed
    with pytest.raises(LLMHalted):
        r.complete("reporter", LLMRequest(system="s", user="u"), NOW)
    assert client.calls == []
    deps = make_deps()
    built = build_router(deps.settings, deps.runtime(), deps.session_factory)
    set_halted(deps)
    with pytest.raises(LLMHalted):
        built.complete("reporter", LLMRequest(system="s", user="u"), NOW)


def test_stop_mid_open_run_holds_the_rest_of_the_batch():
    deps = make_deps(automation="auto")
    seed_position(deps, "UP3", 3, 150.0)
    seed_position(deps, "UP4", 10, 101.0)
    seed_position(deps, "UP5", 10, 101.0)
    batch = [OrderIntent(ticker="UP4", side="sell", qty=2, kind="sell", reason="d", idempotency_key="a-sell"),
             OrderIntent(ticker="UP5", side="sell", qty=2, kind="trim", reason="d", idempotency_key="b-trim"),
             OrderIntent(ticker="UP3", side="sell", qty=3, kind="stop_loss", reason="d", idempotency_key="c-stop")]
    deps.executor.stage(batch, ModeState(automation="auto"), True, OPEN)
    paper, sent = deps.executor.broker, []

    class StopAfterFirst:                                      # /stop arrives right after the first order
        name = paper.name

        def place(self, intent, now):
            sent.append(intent.idempotency_key)
            res = paper.place(intent, now)
            if len(sent) == 1:
                set_halted(deps)
            return res

        def __getattr__(self, k):
            return getattr(paper, k)

    deps.executor.broker = StopAfterFirst()
    deps.clock.now = OPEN
    deps.executor.execute_ready(OPEN)                          # not halted when the run started
    assert sent == ["a-sell", "c-stop"]                        # the trim was never sent
    assert order(deps, "a-sell").status == "filled" and order(deps, "c-stop").status == "filled"
    o = order(deps, "b-trim")
    assert o.status == "cancelled" and "긴급 정지" in o.message


# ------------------------------------------------------------------ Codex review: failed alerts are retried
class FlakyNotifier:
    """Like TelegramNotifier: send() returns False when nothing was delivered."""

    def __init__(self):
        self.fail, self.messages, self.failed = True, [], []

    def send(self, text, buttons=None):
        if self.fail:
            self.failed.append(text)
            return False
        self.messages.append(Message(text, buttons))
        return True


def test_failed_stop_loss_alerts_are_retried_and_never_block_the_order():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    deps.notifier = FlakyNotifier()
    DailyCycle(deps).post_close(SESSION, NOW)
    assert "stop_loss" in [o.kind for o in staged_orders(deps)]
    deps.clock.now = OPEN
    DailyCycle(deps).at_open(OPEN_DAY, OPEN)
    assert order(deps, "stop:UP3:2024-06-03").status == "filled"   # the order went out regardless
    assert any("강제 손절 결정" in t for t in deps.notifier.failed)
    assert any("강제 손절 체결" in t for t in deps.notifier.failed)
    assert texts(deps, "강제 손절") == []
    deps.notifier.fail = False
    notify_stop_loss_updates(deps, OPEN + timedelta(minutes=20))   # next run: both are delivered
    assert len(texts(deps, "강제 손절 결정")) == 1 and len(texts(deps, "강제 손절 체결")) == 1
    notify_stop_loss_updates(deps, OPEN + timedelta(minutes=40))
    assert len(texts(deps, "강제 손절")) == 2                  # exactly once each


def test_raising_notifier_never_breaks_the_stop_loss_notices():
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    DailyCycle(deps).post_close(SESSION, NOW)
    deps.clock.now = OPEN
    deps.executor.execute_ready(OPEN)
    assert order(deps, "stop:UP3:2024-06-03").status == "filled"

    class Boom:
        def send(self, text, buttons=None):
            raise RuntimeError("telegram down")

    ok = deps.notifier
    deps.notifier = Boom()
    assert notify_stop_loss_updates(deps, OPEN) == 0
    deps.notifier = ok
    assert notify_stop_loss_updates(deps, OPEN) == 1


# ------------------------------------------------------------------ review fix round 1
def test_stop_just_before_risk_check_stages_no_debate_orders():
    deps = make_deps()
    real = deps.health.degraded

    def degraded():                                            # /stop lands after the debates, before apply_risk
        set_halted(deps)
        return real()

    deps.health.degraded = degraded
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    assert rep.debates                                         # the debates had finished
    assert [o for o in staged_orders(deps) if o.kind != "stop_loss"] == []


def test_a_failing_stop_loss_notice_never_skips_the_rest_of_the_cycle(monkeypatch):
    import stockbot.pipeline.daily as daily

    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(daily, "notify_stop_loss_decided", boom)
    monkeypatch.setattr(daily, "notify_stop_loss_updates", boom)
    deps = make_deps()
    seed_position(deps, "UP3", 3, 150.0)
    cycle = DailyCycle(deps)
    cycle.post_close(SESSION, NOW)
    assert cycle.done("post_close", SESSION)                   # done-mark and snapshot still written
    from stockbot.models import EquitySnapshot

    with deps.session_factory() as s:
        assert s.get(EquitySnapshot, SESSION) is not None
    polled = []
    monkeypatch.setattr(NewsWatcher, "poll", lambda self, now: polled.append(now) or [])
    cycle.pre_open(OPEN_DAY, OPEN)
    assert polled == [OPEN]                                    # the news poll still runs
    deps.clock.now = OPEN
    cycle.at_open(OPEN_DAY, OPEN)
    assert cycle.done("open", OPEN_DAY)
    assert order(deps, "stop:UP3:2024-06-03").status == "filled"


def test_first_run_does_not_announce_old_stop_loss_rows():
    from datetime import datetime, timezone

    deps = make_deps()
    now = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    with deps.session_factory() as s:
        for k, age in enumerate((timedelta(days=2), timedelta(hours=30))):
            s.add(OrderRow(idempotency_key=f"old:{k}", ticker="UP3", side="sell", qty=1, kind="stop_loss",
                           status="filled", fill_qty=1, fill_price=90.0, broker="paper", reason="x",
                           created_at=(now - age).replace(tzinfo=None)))
        s.commit()
    assert notify_stop_loss_updates(deps, now) == 0            # first run after the deploy: no flood
    assert texts(deps, "강제 손절") == []
    with deps.session_factory() as s:
        s.add(OrderRow(idempotency_key="new", ticker="UP4", side="sell", qty=1, kind="stop_loss", status="filled",
                       fill_qty=1, fill_price=90.0, broker="paper", reason="x",
                       created_at=(now - timedelta(minutes=5)).replace(tzinfo=None)))
        s.commit()
    assert notify_stop_loss_updates(deps, now) == 1
    assert len(texts(deps, "강제 손절 체결")) == 1 and "UP4" in texts(deps, "강제 손절 체결")[0]


def test_telegram_notifier_reports_delivery():
    import httpx

    from stockbot.telegram.bot import TelegramNotifier

    def client(status, body):
        return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))

    assert TelegramNotifier("T", [1], client=client(200, {"ok": True})).send("x") is True
    assert TelegramNotifier("T", [1], client=client(400, {"ok": False})).send("x") is False
    assert TelegramNotifier("T", [1, 2], client=client(200, {"ok": True})).send_to(2, "x") is True

    def down(req):
        raise httpx.ConnectError("down", request=req)

    assert TelegramNotifier("T", [1], client=httpx.Client(transport=httpx.MockTransport(down))).send("x") is False
