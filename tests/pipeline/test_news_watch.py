from datetime import timedelta

from engine_helpers import SEAT_IDS, body
from pipe_fakes import MARKET_OPEN_NOW, NOW, hold, make_deps, news, series

from stockbot.models import OrderRow
from stockbot.pipeline.news_watch import NewsWatcher


def _deps_holding_nvda():
    frames = {"NVDA": series(100, 100)}
    deps = make_deps(script={s: [body("SELL")] for s in SEAT_IDS}, frames=frames)
    hold(deps, "NVDA")
    deps.clock.now = MARKET_OPEN_NOW
    return deps


def filled_sells(deps, t):
    with deps.session_factory() as s:
        return s.query(OrderRow).filter_by(ticker=t, side="sell", status="filled").count()


def test_war_news_triggers_emergency_sell_during_market():
    d = _deps_holding_nvda()
    d.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com"),
                            news("War breaks out as oil prices surge 12 percent", "marketwatch.com"))
    ids = NewsWatcher(d).poll(MARKET_OPEN_NOW)
    assert len(ids) == 1 and filled_sells(d, "NVDA") == 1


def test_unconfirmed_rumor_waits_quietly():
    # C51: news itself is no longer sent to Telegram; only the emergency debate it may trigger is
    d = _deps_holding_nvda()
    d.news_sources[0].queue(news("Nvidia factory destroyed in war strike", "smallblog.net"))
    assert NewsWatcher(d).poll(MARKET_OPEN_NOW) == []
    assert not any(m.text.startswith("확인 중") for m in d.notifier.messages)
    later = MARKET_OPEN_NOW + timedelta(minutes=10)
    d.clock.now = later
    d.news_sources[0].queue(news("Nvidia factory destroyed in war strike, company confirms", "cnbc.com", clock=d.clock),
                            news("Nvidia factory destroyed in war strike", "marketwatch.com", clock=d.clock))
    assert len(NewsWatcher(d).poll(later)) == 1


def test_emergency_rate_limited_per_ticker():
    d = _deps_holding_nvda()
    w = NewsWatcher(d)
    d.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com"),
                            news("War breaks out as oil prices surge 12 percent", "marketwatch.com"))
    w.poll(MARKET_OPEN_NOW)
    d.news_sources[0].queue(news("Bank collapse sparks contagion fears", "cnbc.com"),
                            news("Bank collapse sparks contagion fears across markets", "marketwatch.com"))
    assert w.poll(MARKET_OPEN_NOW + timedelta(minutes=10)) == []


def test_low_severity_ignored():
    d = _deps_holding_nvda()
    d.news_sources[0].queue(news("NVIDIA opens new office", "cnbc.com"), news("Nvidia opens a new office", "marketwatch.com"))
    assert NewsWatcher(d).poll(MARKET_OPEN_NOW) == []


def test_outside_market_stages_for_open():
    d = _deps_holding_nvda()
    d.clock.now = NOW
    d.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com", clock=d.clock),
                            news("War breaks out as oil prices surge 12 percent", "marketwatch.com", clock=d.clock))
    assert len(NewsWatcher(d).poll(NOW)) == 1
    assert filled_sells(d, "NVDA") == 0
    with d.session_factory() as s:
        assert s.query(OrderRow).filter_by(ticker="NVDA", side="sell", status="staged").count() == 1


# ---- C54: at most N emergency debates a KST day, best priority first ----
from pipe_fakes import NOW as _CLOSE_NOW, SESSION  # noqa: E402

from stockbot.models import EmergencyCandidateRow  # noqa: E402
from stockbot.settings_store import load_runtime, save_runtime  # noqa: E402

TECH = ["NVDA", "AAPL", "MSFT", "AMD"]


def _deps_holding(tickers, script=None, cap=None):
    deps = make_deps(script=script or {s: [body("SELL")] for s in SEAT_IDS},
                     frames={t: series(100, 100) for t in tickers})
    for t in tickers:
        hold(deps, t)
    if cap is not None:
        with deps.session_factory() as s:
            cfg = load_runtime(s)
            cfg.emergency_daily_max = cap
            save_runtime(s, cfg)
            s.commit()
    deps.clock.now = MARKET_OPEN_NOW
    return deps


def _war(d):
    d.news_sources[0].queue(news("War breaks out, oil prices surge 12%", "cnbc.com", clock=d.clock),
                            news("War breaks out as oil prices surge 12 percent", "marketwatch.com", clock=d.clock))


def test_cap_three_per_us_session_then_fresh_slots():
    d = _deps_holding(TECH)
    _war(d)  # one sector-wide story touching all four tech holdings
    w = NewsWatcher(d)
    assert len(w.poll(MARKET_OPEN_NOW)) == 3
    assert w.poll(MARKET_OPEN_NOW + timedelta(minutes=10)) == []
    assert any("이번 장 긴급 토론 1/3" in m.text for m in d.notifier.messages)
    next_day = MARKET_OPEN_NOW + timedelta(days=1)
    d.clock.now = next_day
    assert len(w.poll(next_day)) == 1  # the fourth holding gets today's first slot


def test_named_story_beats_sector_story_for_the_last_slot():
    d = _deps_holding(["NVDA", "AAPL"], cap=1)
    _war(d)  # hits both through the sector: priority 0.8 x severity
    d.news_sources[0].queue(news("Nvidia files for bankruptcy", "cnbc.com", clock=d.clock),
                            news("Nvidia files for bankruptcy protection", "marketwatch.com", clock=d.clock))
    ids = NewsWatcher(d).poll(MARKET_OPEN_NOW)
    assert len(ids) == 1
    with d.session_factory() as s:
        done = s.query(EmergencyCandidateRow).filter(EmergencyCandidateRow.debate_id.is_not(None)).all()
    assert [(r.ticker, r.tags) for r in done] == [("NVDA", ["bankruptcy"])]


def test_debate_without_valid_answer_uses_no_slot():
    d = _deps_holding(["NVDA"], script={s: ["not json"] for s in SEAT_IDS})
    _war(d)
    assert NewsWatcher(d).poll(MARKET_OPEN_NOW) == []
    with d.session_factory() as s:
        assert s.query(EmergencyCandidateRow).filter(EmergencyCandidateRow.slot_session.is_not(None)).count() == 0


def test_post_close_grading_failure_never_breaks_the_cycle(monkeypatch):
    from stockbot.pipeline import urgency
    from stockbot.pipeline.daily import DailyCycle

    calls = []

    def boom(deps, session_date):
        calls.append(session_date)
        raise RuntimeError("grading down")

    monkeypatch.setattr(urgency, "grade_candidates", boom)
    d = make_deps()
    rep = DailyCycle(d).post_close(SESSION, _CLOSE_NOW)
    assert calls == [SESSION] and rep.debates
