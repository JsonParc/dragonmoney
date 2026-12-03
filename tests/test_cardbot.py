"""C53 card bot: a second paper bot on its own DB that debates with cards and trades automatically. It starts as
a copy of the main bot (cash, holdings, peak, seat weights), runs after the main post-close, fills at the open,
learns its own weights, never touches the main ledger, never messages Telegram by itself."""
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parent / "pipeline"), str(Path(__file__).parent / "debate"),
                str(Path(__file__).parent / "llm")]

from engine_helpers import SEAT_IDS  # noqa: E402
from pipe_fakes import MARKET_OPEN_NOW, NOW, OPEN, SESSION, hold, make_deps, staged_orders  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from stockbot.cardbot import build_card_bot, card_open, card_tick, ensure_started, reset_card_bot  # noqa: E402
from stockbot.db import init_db, make_engine, make_session_factory  # noqa: E402
from stockbot.models import DebateRow, DecisionRow, OrderRow, SeatScore  # noqa: E402
from stockbot.pipeline.daily import DailyCycle  # noqa: E402
from stockbot.risk.rules import OrderIntent  # noqa: E402

# one answer both engines accept: the real debate reads action/rationale/size_pct, the card debate reads plays
BOTH = json.dumps({"action": "BUY", "confidence": 0.7, "rationale": "r", "size_pct": 0.1,
                   "plays": [{"id": "p1", "card": "UPTREND", "sign": "+", "power": 2, "term": "short"}]})


def _sf():
    e = make_engine("sqlite://")
    init_db(e)
    return make_session_factory(e)


@pytest.fixture
def bots():
    main = make_deps({s: [BOTH] for s in SEAT_IDS})
    hold(main, "UP5")
    with main.session_factory() as s:
        s.merge(SeatScore(seat_id="chart_trend", weight=1.3, ema=0.2, n=4))
        s.commit()
    card = build_card_bot(main, session_factory=_sf(), now_fn=lambda: main.clock.now)
    return main, card


def _count(sf, model, *where):
    with sf() as s:
        return s.execute(select(func.count()).select_from(model).where(*where)).scalar_one()


def _llm_calls(main):
    return sum(len(c[0].calls) for c in main.engine.router.chains.values())


def test_starts_as_a_copy_of_the_main_bot(bots):
    main, card = bots
    ensure_started(card, NOW)
    assert card.broker.cash() == pytest.approx(main.broker.cash())
    assert {t: (p.qty, p.avg_price) for t, p in card.broker.positions().items()} == \
        {t: (p.qty, p.avg_price) for t, p in main.broker.positions().items()}
    assert card.broker.peak_equity() == pytest.approx(main.broker.peak_equity())
    assert card.scoreboard.weights()["chart_trend"] == 1.3
    assert card.runtime().mode.automation == "auto" and card.runtime().mode.broker == "paper"


def test_waits_for_the_main_post_close_then_debates_with_cards_and_stages_auto_orders(bots):
    main, card = bots
    assert "대기" in card_tick(main, card, NOW)
    assert _count(card.session_factory, DebateRow) == 0
    DailyCycle(main).post_close(SESSION, NOW)
    main_orders = _count(main.session_factory, OrderRow)
    card_tick(main, card, NOW + timedelta(minutes=5))
    with card.session_factory() as s:
        debates = s.execute(select(DebateRow)).scalars().all()
    assert debates and all(d.result_json["meta"]["engine"] == "card" for d in debates)
    assert staged_orders(card) and not any(o.needs_approval for o in staged_orders(card))
    assert _count(main.session_factory, OrderRow) == main_orders
    assert _count(card.session_factory, DecisionRow) >= 1


def test_card_orders_fill_at_open_in_the_card_ledger_only(bots):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    card_tick(main, card, NOW + timedelta(minutes=5))
    main_pos = main.broker.positions()
    main.clock.now = MARKET_OPEN_NOW
    card_open(card, SESSION, MARKET_OPEN_NOW, False)
    bought = {o.ticker for o in staged_orders(card)} if staged_orders(card) else set()
    assert len(card.broker.positions()) > 1 and not bought                 # filled, nothing left staged
    assert {t: p.qty for t, p in main.broker.positions().items()} == {t: p.qty for t, p in main_pos.items()}


def test_restart_does_not_duplicate(bots):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    card_tick(main, card, NOW + timedelta(minutes=5))
    n, calls = _count(card.session_factory, DebateRow), _llm_calls(main)
    card_tick(main, card, NOW + timedelta(minutes=10))
    rebuilt = build_card_bot(main, session_factory=card.session_factory, now_fn=lambda: main.clock.now)
    card_tick(main, rebuilt, NOW + timedelta(minutes=15))
    assert _count(card.session_factory, DebateRow) == n and _llm_calls(main) == calls


def test_main_trades_do_not_touch_the_card_ledger(bots):
    main, card = bots
    ensure_started(card, NOW)
    before = {t: p.qty for t, p in card.broker.positions().items()}
    main.broker.place(OrderIntent(ticker="UP5", side="sell", qty=10, kind="sell", reason="/liquidate",
                                  idempotency_key="liq:UP5"), NOW)
    assert "UP5" not in main.broker.positions()
    assert {t: p.qty for t, p in card.broker.positions().items()} == before


def test_free_reserve_reached_means_no_card_ai_calls(bots, monkeypatch):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    calls = _llm_calls(main)
    monkeypatch.setattr(main.budget, "free_calls_today", lambda now: main.runtime().cost.free_daily_calls - 300)
    card_tick(main, card, NOW + timedelta(minutes=5))
    assert _llm_calls(main) == calls
    with card.session_factory() as s:
        d = s.execute(select(DebateRow)).scalars().first()
    assert d.direction is None and "예비분" in d.result_json["rounds"][0][0]["error"]


def test_ai_out_stops_card_debates_for_the_day(bots):
    _, card = bots
    assert card.engine.guard() is None
    card.engine.on_ai_out()
    assert card.engine.guard() == "AI 한도: 오늘 카드 토론 중단"


def test_halted_or_too_close_to_open_does_nothing(bots):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    assert "늦음" in card_tick(main, card, OPEN - timedelta(minutes=30))
    cfg = main.runtime()
    cfg.mode.halted = True
    main.save_runtime(cfg)
    assert "정지" in card_tick(main, card, NOW + timedelta(minutes=5))
    assert _count(card.session_factory, DebateRow) == 0


def test_card_bot_sends_nothing_to_telegram(bots):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    sent = len(main.notifier.messages)
    card_tick(main, card, NOW + timedelta(minutes=5))
    main.clock.now = MARKET_OPEN_NOW
    card_open(card, SESSION, MARKET_OPEN_NOW, False)
    assert len(main.notifier.messages) == sent


def test_reset_cancels_staged_orders_and_recopies(bots):
    main, card = bots
    DailyCycle(main).post_close(SESSION, NOW)
    card_tick(main, card, NOW + timedelta(minutes=5))
    assert staged_orders(card)
    reset_card_bot(card, NOW + timedelta(minutes=6))
    assert not staged_orders(card) and _count(card.session_factory, DebateRow) == 0
    assert card.broker.cash() == pytest.approx(main.broker.cash())
    assert set(card.broker.positions()) == set(main.broker.positions())


def test_the_app_builds_the_card_bot_on_its_own_file_and_schedules_it(tmp_path, monkeypatch):
    from stockbot import scheduler as sch
    from stockbot.app_factory import build_deps
    from stockbot.config import Settings

    e = make_engine(f"sqlite:///{(tmp_path / 'bot.db').as_posix()}")
    init_db(e)
    settings = Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k", telegram_chat_ids=[111],
                        data_dir=tmp_path)
    d = build_deps(settings, session_factory=make_session_factory(e))
    assert d.card is not None and (tmp_path / "card_bot.db").exists()
    jobs = []

    class FakeSched:
        def __init__(self, **kw):
            pass

        def add_job(self, fn, *a, **kw):
            jobs.append(kw.get("id"))

        def start(self):
            pass
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler", FakeSched)
    sch.start_scheduler(d, cycle=None, watcher=None)
    assert "card_tick" in jobs


def test_card_scores_live_in_the_card_db(bots):
    main, card = bots
    ensure_started(card, NOW)
    with card.session_factory() as s:
        s.merge(SeatScore(seat_id="news_news", weight=0.4, ema=-0.3, n=9))
        s.commit()
    assert card.scoreboard.weights()["news_news"] == 0.4 and main.scoreboard.weights()["news_news"] == 1.0
