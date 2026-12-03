"""C53 card bot: the same bot a second time, on its own database (card_bot.db), debating with cards only.

- Own paper ledger, orders, approvals (never used: always automatic), seat scores and health. It starts as a copy
  of the main bot (cash, holdings, peak, seat weights) and learns its own weights afterwards.
- Shares with the main bot: prices, news, fundamentals, the LLM router and the cost ledger (free calls only, under
  'card:<seat>' names).
- Runs the existing post-close / at-open cycle (screen, risk rules, stop-losses, paper fills, grading) with the
  CardEngine in place of the debate engine, after the main bot's post-close, until one hour before the next open.
- Silent: it never sends Telegram messages by itself (shown by /card and the web page only). No emergency debates.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from stockbot.config import ModeState, trading_halted
from stockbot.market_calendar import KST, is_trading_day, next_trading_day, trading_session
from stockbot.pipeline.daily import DailyCycle
from stockbot.pipeline.deps import Deps
from stockbot.settings_store import get_kv, load_runtime, save_runtime, set_kv

log = logging.getLogger(__name__)

CARD_RESERVE_CALLS = 300  # free calls a day left for the main bot's emergency debates
LATEST_START = timedelta(hours=1)  # no card post-close later than this before the next open
REASON_RESERVE = "카드 봇 무료 예비분 보호"
REASON_AI_OUT = "AI 한도: 오늘 카드 토론 중단"
STARTED_KEY = "card:started_at"
START_EQUITY_KEY = "card:start_equity"


class SilentNotifier:
    """The card bot never messages anyone by itself."""

    def send(self, text: str, buttons=None) -> None:
        return None

    def send_document(self, *a, **kw) -> None:
        return None


@dataclass
class CardDeps(Deps):
    main: Any = None
    news_sf: Any = None  # the main database: news memos live there
    now_fn: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))

    def runtime(self):
        """The main bot's settings (budget, risk, rules, debate, cost, /stop), always paper and automatic; only
        the pause (its own guards: loss limits, breaker) is the card bot's own."""
        main = self.main.runtime()
        with self.session_factory() as s:
            own = load_runtime(s)
        cfg = main.model_copy(deep=True)
        cfg.rules_paper = main.active_rules().model_copy(deep=True)
        cfg.mode = ModeState(broker="paper", automation="auto", paused=own.mode.paused,
                             pause_reason=own.mode.pause_reason, pause_reasons=dict(own.mode.pause_reasons),
                             halted=main.mode.halted, halt_reason=main.mode.halt_reason)
        cfg._revision = own._revision
        return cfg

    def sync_runtime(self) -> None:
        """Store the composed settings in the card database (the executor reads /stop from there)."""
        with self.session_factory() as s:
            save_runtime(s, self.runtime())
            s.commit()


class CardCycle(DailyCycle):
    """The main cycle on the card bot: no data refresh (the main bot did it), never a live broker, no cost alert."""

    def _refresh(self, session_date, now, held) -> None:
        return None

    def _live(self):
        return None

    def _reconcile_live(self, now) -> list:
        return []

    def _budget_alert(self, now) -> None:
        return None


def _kst_day(now: datetime) -> str:
    return now.astimezone(KST).date().isoformat()


def _kv(card: CardDeps, key: str, default=None):
    with card.session_factory() as s:
        return get_kv(s, key, default)


def _set_kv(card: CardDeps, key: str, value) -> None:
    with card.session_factory() as s:
        set_kv(s, key, value)
        s.commit()


def _guard(card: CardDeps) -> str | None:
    now = card.now_fn()
    if _kv(card, f"card:ai_out:{_kst_day(now)}"):
        return REASON_AI_OUT
    try:
        used = card.budget.free_calls_today(now)
        limit = card.main.runtime().cost.free_daily_calls
    except Exception:  # noqa: BLE001 - unreadable: keep the reserve (fail closed)
        return REASON_RESERVE
    return REASON_RESERVE if used >= limit - CARD_RESERVE_CALLS else None


def build_card_bot(main: Deps, session_factory=None, now_fn: Callable[[], datetime] | None = None) -> CardDeps:
    from stockbot.broker.paper import PaperBroker
    from stockbot.db import init_db, make_engine, make_session_factory
    from stockbot.debate.card_engine import CardEngine
    from stockbot.debate.seats import DEFAULT_SEATS
    from stockbot.execution.approvals import ApprovalQueue
    from stockbot.execution.executor import Executor
    from stockbot.health import Health
    from stockbot.scoring.scoreboard import Scoreboard

    if session_factory is None:
        engine = make_engine(f"sqlite:///{(main.settings.data_dir / 'card_bot.db').as_posix()}")
        init_db(engine)
        session_factory = make_session_factory(engine)
    cfg = main.runtime()
    quote_fn = getattr(getattr(main.broker, "paper", None), "quote_fn", None) or main.broker.quote_fn
    broker = PaperBroker(session_factory, quote_fn, initial_cash=cfg.budget_usd)
    approvals = ApprovalQueue(session_factory)
    notifier = SilentNotifier()
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    block = getattr(main.budget, "buy_block_reason", None)
    executor = Executor(session_factory, broker, approvals, notifier,
                        buy_block_fn=(lambda: block(clock())) if callable(block) else None)
    card = CardDeps(
        session_factory=session_factory, settings=main.settings, prices=main.prices, news=main.news, news_sources=[],
        scorer=main.scorer, verifier=main.verifier, engine=None,
        scoreboard=Scoreboard(session_factory, cfg.debate, list(main.scoreboard.seat_ids)), broker=broker,
        executor=executor, approvals=approvals, notifier=notifier, health=Health(session_factory),
        budget=main.budget, universe=main.universe, chart_dir=main.chart_dir, render_charts=False,
        router=main.router, fundamentals=main.fundamentals, main=main, news_sf=main.session_factory, now_fn=clock)
    card.engine = CardEngine(DEFAULT_SEATS, main.engine.router, cfg.debate, now_fn=clock,
                             guard=lambda: _guard(card),
                             on_ai_out=lambda: _set_kv(card, f"card:ai_out:{_kst_day(clock())}", True))
    return card


def _last_session(now: datetime) -> date:
    d = now.astimezone(KST).date()
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def clone_from_main(card: CardDeps, now: datetime) -> None:
    """Wipe the card database and copy the main bot as it is now: cash, holdings (qty, average price), peak and
    seat scores. Real mode: the bot's share (its holdings as /positions shows them, cash = budget not in stock)."""
    from sqlalchemy import select

    from stockbot import models
    from stockbot.db import init_db

    main = card.main
    cash, pos, equity = bot_equity(main, now)
    try:
        peak = max(float(main.broker.peak_equity()), equity)
    except Exception:  # noqa: BLE001
        peak = equity
    with main.session_factory() as s:
        scores = [(r.seat_id, r.ema, r.weight, r.n) for r in s.execute(select(models.SeatScore)).scalars()]
    engine = card.session_factory.kw["bind"]
    models.Base.metadata.drop_all(engine)
    init_db(engine)
    with card.session_factory() as s:
        s.add(models.PaperCash(id=1, cash=cash, peak_equity=peak))
        for p in pos.values():
            s.add(models.PaperPosition(ticker=p.ticker, qty=p.qty, avg_price=p.avg_price))
        for seat, ema, weight, n in scores:
            s.add(models.SeatScore(seat_id=seat, ema=ema, weight=weight, n=n))
        set_kv(s, STARTED_KEY, now.isoformat())
        set_kv(s, START_EQUITY_KEY, equity)  # both bots start from this value (returns are compared from it)
        s.commit()
    card.sync_runtime()


def bot_equity(deps, now: datetime):
    """(cash, priced holdings, equity) of a bot as /positions values it. Real mode: the bot's share (cash = the
    budget not in stock, not the whole account)."""
    from stockbot.pipeline.context import PriceMarket, priced_positions

    cfg = deps.runtime()
    pos = priced_positions(deps, PriceMarket(deps.prices, _last_session(now)))
    if cfg.mode.broker == "real":
        cash = max(0.0, cfg.budget_usd - sum(p.qty * p.avg_price for p in pos.values()))
    else:
        cash = deps.broker.cash()
    return cash, pos, cash + sum(p.value for p in pos.values())


def started(card: CardDeps) -> bool:
    try:
        return bool(_kv(card, STARTED_KEY))
    except Exception:  # noqa: BLE001 - tables not there yet
        return False


def ensure_started(card: CardDeps, now: datetime) -> None:
    if not started(card):
        clone_from_main(card, now)


def _pending_session(main: Deps, card: CardDeps, now: datetime) -> date | None:
    """The most recent session the main bot closed and the card bot did not."""
    main_cycle, card_cycle = DailyCycle(main), CardCycle(card)
    d = now.astimezone(KST).date()
    for _ in range(7):
        if is_trading_day(d) and main_cycle.done("post_close", d):
            return None if card_cycle.done("post_close", d) else d
        d -= timedelta(days=1)
    return None


def card_tick(main: Deps, card: CardDeps, now: datetime) -> str:
    """Every 5 minutes: run the card bot's post-close once the main one is done. Returns what happened."""
    ensure_started(card, now)
    card.sync_runtime()
    if trading_halted(card.runtime()):
        return "긴급 정지 중: 카드 봇도 쉼"
    session = _pending_session(main, card, now)
    if session is None:
        return "대기: 기존 봇 장 마감 작업 전이거나 이미 처리함"
    if now >= trading_session(next_trading_day(session)).open_kst - LATEST_START:
        return f"늦음: {session} 장 마감 처리 — 다음 장 시작 1시간 전이 지나 건너뜀"
    rep = CardCycle(card).post_close(session, now)
    return f"완료 {session}: 카드 토론 {len(rep.debates)}건, 주문 {len(rep.staged)}건"


def card_open(card: CardDeps, session: date, now: datetime, final: bool = False) -> list:
    """At the open (after the main bot): fill the card bot's staged orders on its own paper ledger. Never raises."""
    try:
        if not started(card):
            return []
        card.sync_runtime()
        return CardCycle(card).at_open(session, now, final)
    except Exception:  # noqa: BLE001 - the card bot must never break the main open
        log.exception("card bot open failed")
        return []


def reset_card_bot(card: CardDeps, now: datetime) -> str:
    """/cardreset (PIN): drop everything (staged orders included) and start again from the main bot as it is now."""
    clone_from_main(card, now)
    return "카드 봇을 기존 봇의 지금 상태(현금·보유·고점·좌석 가중치)에서 다시 시작했습니다."
