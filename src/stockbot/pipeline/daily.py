"""The daily cycle: post-close debates -> staged orders -> execution at the open (spec §7.8)."""
from __future__ import annotations

import logging
import math
import threading
from datetime import date, datetime, timedelta

from pydantic import BaseModel

from stockbot.config import trading_halted
from stockbot.data.prices import MACRO_TICKERS, SECTOR_ETFS
from stockbot.debate.engine import save_result, DebateResult
from stockbot.market_calendar import next_trading_day, trading_session
from stockbot.pipeline.context import PriceMarket, build_context, portfolio_view, relevant_clusters
from stockbot.pipeline import urgency
from stockbot.pipeline.news_watch import ingest_news
from stockbot.pipeline.stop_alerts import notify_stop_loss_decided, notify_stop_loss_updates
from stockbot.risk.guards import check_churn, check_consecutive_losses, check_daily_limits
from stockbot.risk.rules import (apply_risk, circuit_breaker_tripped, decision_to_intents, drawdown_text,
                                 forced_stop_losses)
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv
from stockbot.signals.screener import screen
from stockbot.data.universe import sector_of

log = logging.getLogger(__name__)

HISTORY_DAYS = 420
# buy orders that are (or may be) on their way: live rows add sending/executing/unknown/cancelling
PENDING_STATUSES = ("staged", "open", "sending", "executing", "unknown", "cancelling")
RECENT_STATUSES = PENDING_STATUSES + ("filled",)


class CycleReport(BaseModel):
    debates: list[int] = []
    staged: list[int] = []
    rejected: list[tuple[str, str]] = []
    paused: bool = False
    notes: list[str] = []


def run_debate(deps, ticker: str, as_of: date, kind: str, pf, mkt, cfg, news_as_of: datetime | None = None):
    """Debate one ticker, persist it, and return (debate_id, intents)."""
    from sqlalchemy import select
    from stockbot.models import DebateRow
    existing = None
    if kind == "regular":
        with deps.session_factory() as s:
            existing = s.execute(select(DebateRow).where(DebateRow.ticker == ticker,
                DebateRow.as_of == as_of, DebateRow.kind == kind).order_by(DebateRow.id)).scalars().first()
    if existing is not None:
        did = existing.id
        result = DebateResult.model_validate(existing.result_json)
        ref_price = result.meta.get("entry_ref_price") or mkt.last_price(ticker)
    else:
        ctx = build_context(deps, ticker, as_of, kind, pf.positions.get(ticker), news_as_of)
        result = deps.engine.run(ctx, deps.scoreboard.weights())
        ref_price = ctx.last_price
        result.meta["entry_ref_price"] = ref_price
        with deps.session_factory() as s:
            did = save_result(s, result)
            s.commit()
    dec = deps.scoreboard.record_debate(did, result, ref_price=ref_price)
    intents = decision_to_intents(result, dec, pf, mkt, cfg.budget_usd, cfg.risk, as_of) if dec else []
    return did, result, intents


def cap_daily_buys(intents, mkt, cfg):
    """Keep buys (in priority order) until the daily notional cap; the rest wait for another day."""
    cap = cfg.risk.max_daily_notional_pct * cfg.budget_usd
    used, kept, dropped = 0.0, [], []
    for i in intents:
        if i.side == "sell":
            kept.append(i)
            continue
        cost = i.qty * (i.limit_price or mkt.last_price(i.ticker))
        if used + cost <= cap:
            used += cost
            kept.append(i)
        else:
            dropped.append((i, f"하루 매수 한도(투입금의 {cfg.risk.max_daily_notional_pct:.0%}) 초과로 보류"))
    return kept, dropped


class DailyCycle:
    def __init__(self, deps):
        self.d = deps
        self._post_lock = deps.__dict__.setdefault("_post_close_lock", threading.Lock())

    def _refresh(self, session_date: date, now: datetime, held: list[str]) -> None:
        from stockbot.data.universe import load_etfs
        from stockbot.risk.rules import eligible

        d = self.d
        rules = d.runtime().active_rules()
        etfs = {e.ticker for e in load_etfs() if eligible(e.ticker, rules)[0]}
        tickers = sorted(set(d.universe) | set(held) | set(MACRO_TICKERS.values()) | set(SECTOR_ETFS.values()) | etfs)
        try:
            d.prices.ensure(tickers, session_date - timedelta(days=HISTORY_DAYS), session_date)
            d.health.record("prices", True, f"{len(tickers)} tickers", now)
        except Exception as e:
            d.health.record("prices", False, str(e), now)
        ingest_news(d, now, held)

    def _guards(self, session_date: date, now: datetime, pf, cfg) -> list[tuple[str, str]]:
        """(pause reason code, text) for each tripped guard."""
        from stockbot.pause import AUTO, BREAKER

        d = self.d
        trips: list[tuple[str, str]] = []
        fills = d.broker.fills_since(now - timedelta(days=14))
        for t in (check_churn(fills, session_date, cfg.risk),
                  check_consecutive_losses(d.broker.realized_pnls() if hasattr(d.broker, "realized_pnls") else [],
                                           cfg.risk)):
            if t:
                trips.append((AUTO, t.message))
        if circuit_breaker_tripped(pf, cfg.risk):
            if math.isfinite(pf.drawdown_equity) and math.isfinite(pf.peak_equity):
                trips.append((BREAKER, f"서킷브레이커: {drawdown_text(pf)} (해제: /resetpeak, PIN)"))
            else:  # unreadable basis: buys stay blocked each cycle (apply_risk / at_open) until it is readable
                # again, but no persisted pause for what may be a one-off data gap
                log.warning("drawdown basis unreadable: new buys blocked this cycle")
        return trips

    def _recent_orders(self, now: datetime) -> list:
        from sqlalchemy import select

        from stockbot.models import OrderRow
        from stockbot.orders_store import intent_from_row, naive_utc

        with self.d.session_factory() as s:
            rows = s.execute(select(OrderRow).where(OrderRow.created_at >= naive_utc(now - timedelta(hours=24)),
                                                    OrderRow.side == "buy", self._mine(OrderRow),
                                                    OrderRow.status.in_(RECENT_STATUSES + ("expired",)))).scalars().all()
            out = []
            for r in rows:
                i = intent_from_row(r)
                if r.status == "expired":  # a live day order closed with a remainder: only its filled part
                    if not r.fill_qty:
                        continue
                    i.qty = r.fill_qty
                    i.limit_price = r.fill_price or r.limit_price
                if i.limit_price is None:
                    i.limit_price = r.fill_price
                out.append(i)
            return out

    def _mine(self, OrderRow):
        """Rows that use the ACTIVE broker's money: its own rows, rows nobody claimed yet (staged by the
        executor, broker ''), and every staged row (the active broker will run it). Leftover paper rows
        never shrink the live budget; stuck live rows never block paper."""
        from sqlalchemy import or_

        name = getattr(self.d.broker, "name", None)
        return or_(OrderRow.broker == name, OrderRow.broker.is_(None), OrderRow.broker == "",
                   OrderRow.status == "staged")

    def _mark(self, name: str, session_date: date) -> None:
        with self.d.session_factory() as s:
            set_kv(s, f"done:{name}:{session_date.isoformat()}", True)
            s.commit()

    def done(self, name: str, session_date: date) -> bool:
        with self.d.session_factory() as s:
            return bool(get_kv(s, f"done:{name}:{session_date.isoformat()}"))

    def _pending_buys(self) -> list:
        from sqlalchemy import select

        from stockbot.models import OrderRow
        from stockbot.orders_store import intent_from_row

        with self.d.session_factory() as s:
            rows = s.execute(select(OrderRow).where(OrderRow.side == "buy", self._mine(OrderRow),
                                                    OrderRow.status.in_(PENDING_STATUSES))).scalars().all()
            out = []
            for r in rows:
                i = intent_from_row(r)
                left = r.qty - (r.fill_qty or 0)  # a filled part is already a position
                if left <= 0:
                    continue
                i.qty = left
                out.append(i)
            return out

    def _pause(self, reasons: list[tuple[str, str] | str]) -> None:
        """Add each (code, text) as its own pause reason (plain text = AUTO), next to any active one; alert
        about the reasons that are new (Codex §7.12: a reason arriving while already paused is kept)."""
        from stockbot.pause import AUTO, BREAKER, add_pauses

        items = [r if isinstance(r, tuple) else (AUTO, r) for r in reasons]
        merged: dict[str, list[str]] = {}
        for code, text in items:  # one entry per code: several AUTO trips share one reason
            merged.setdefault(code, []).append(text)
        new = add_pauses(self.d, [(c, "; ".join(ts)) for c, ts in merged.items()])
        if new:
            only_breaker = all(c == BREAKER for c, _ in new)
            self.d.notifier.send("⛔ 자동 정지: 신규 매수를 멈췄습니다.\n사유: " + "; ".join(t for _, t in new) +
                                 ("\n/resetpeak (PIN) 으로 기준을 다시 잡으면 재개됩니다." if only_breaker else
                                  "\n확인 후 /resume (PIN) 으로 재개하세요."))

    def _budget_alert(self, now: datetime) -> None:
        state = self.d.budget.state(now)
        with self.d.session_factory() as s:
            prev = get_kv(s, "budget_state", "ok")
            if state != prev:
                set_kv(s, "budget_state", state)
                s.commit()
        if state != prev and state in ("alert", "capped"):
            from stockbot.llm.budget import won
            b = self.d.budget
            cfg, sums = b.config(), b.spend_krw(now)
            extra = (" — 한도에 도달해 유료 AI 호출과 신규 매수를 막았습니다 (확인된 무료 호출·매도·손절은 계속). /cost"
                     if state == "capped" else "")
            self.d.notifier.send(f"💸 AI 비용: 오늘 {won(sums['day'])} / {won(cfg.daily_cap_krw)} · 이번 달 "
                                 f"{won(sums['month'])} / {won(cfg.monthly_cap_krw)} · 누적 {won(sums['total'])} / "
                                 f"{won(cfg.total_cap_krw)}{extra}")

    def _live(self):
        """The SwitchingBroker when the runtime mode is real, else None (paper: nothing changes)."""
        b = self.d.broker
        is_real = getattr(b, "is_real", None)
        return b if callable(is_real) and is_real() else None

    def _reconcile_live(self, now: datetime) -> list:
        """Paper mode with live orders left over from real mode: keep recording their fills / cancels /
        session end (never a new live order). A no-op in real mode and for a plain PaperBroker."""
        fn = getattr(self.d.broker, "reconcile_live", None)
        return fn(now) if callable(fn) else []

    def post_close(self, session_date: date, now: datetime) -> CycleReport:
        """At most four attempts per session, persisted across restarts. Retry only before next open."""
        with self._post_lock:
            if self.done("post_close", session_date):
                return CycleReport(notes=["이미 완료된 장 마감 작업"])
            if now >= trading_session(next_trading_day(session_date)).open_kst:
                return CycleReport(notes=["다음 장이 시작되어 오래된 장 마감 판단을 재실행하지 않음"])
            key = f"post_close_attempt:{session_date}"
            with self.d.session_factory() as s:
                attempt = get_kv(s, key, {})
                count = attempt.get("count", 0)
                last = datetime.fromisoformat(attempt["at"]) if attempt.get("at") else None
                if count >= 4 or (last is not None and now - last < timedelta(minutes=5)):
                    return CycleReport(notes=["장 마감 재시도 대기 또는 횟수 한도 도달"])
                set_kv(s, key, {"count": count + 1, "at": now.isoformat()})
                s.commit()
            try:
                return self._post_close(session_date, now)
            except Exception as e:
                self._notices(lambda: self.d.notifier.send(redact(
                    f"⚠️ 장 마감 작업 실패 ({session_date}, {count + 1}/4): {type(e).__name__}: {e}. "
                    + ("5분 이후 다음 장 시작 전까지 재시도합니다." if count < 3 else
                       "자동 재시도 한도 도달. 손절 판단 완료 여부와 계좌를 직접 확인하세요."))))
                raise

    def _post_close(self, session_date: date, now: datetime) -> CycleReport:
        d, rep = self.d, CycleReport()
        live = self._live()
        if live is not None:  # finalise the session's live orders (day orders) before planning the next one
            live.ensure_synced(now)
            live.process_open_orders(now)
        else:
            self._reconcile_live(now)
        cfg = d.runtime()
        held = list(d.broker.positions())
        self._refresh(session_date, now, held)
        d.scoreboard.grade_due(session_date, d.prices.close_on)
        d.scoreboard.fill_horizons(session_date, d.prices.close_on)
        try:  # C54: was each emergency candidate really urgent? (tunes the news-tag weights)
            urgency.grade_candidates(d, session_date)
        except Exception as e:  # noqa: BLE001 - retried next post-close; never blocks stop-losses or orders
            log.error(redact(f"emergency candidate grading failed: {type(e).__name__}: {e}"))
        mkt = PriceMarket(d.prices, session_date)
        pf = portfolio_view(d, mkt)

        intents = forced_stop_losses(pf, cfg.risk, session_date)  # runs even while halted (user decision)
        halted = trading_halted(cfg)
        if halted:  # /stop: no screening, no debates, no referee (no LLM call at all)
            rep.notes.append("긴급 정지 중: 토론·AI 호출 생략 (강제 손절만 처리)")
        severity = {}
        for t in pf.positions:
            cl = [c for c in relevant_clusters(d, t, sector_of(t), now) if c.verification == "confirmed"]
            severity[t] = max((c.severity for c in cl), default=0)
        stopped = {i.ticker for i in intents}
        candidates = [] if halted else screen(session_date, d.universe, pf.positions, d.prices, severity,
                                              cfg.budget_usd, cfg)
        for cand in candidates:
            if cand.ticker in stopped:
                continue
            if trading_halted(d.runtime()):  # /stop arrived during this run: start no further debate
                rep.notes.append("긴급 정지: 남은 토론 생략")
                break
            try:
                did, _, ints = run_debate(d, cand.ticker, session_date, "regular", pf, mkt, cfg)
                d.health.record("debate", True, cand.ticker, now)
            except Exception as e:
                d.health.record("debate", False, f"{cand.ticker}: {e}", now)
                continue
            rep.debates.append(did)
            intents += ints

        trips = self._guards(session_date, now, pf, cfg)
        lim = check_daily_limits(self._recent_orders(now), {}, cfg.budget_usd, cfg.risk)
        if lim:
            trips.append(lim.message)  # AUTO
        if trips:
            self._pause(trips)
        cfg = d.runtime()
        rep.paused = cfg.mode.paused
        if d.health.degraded():
            rep.notes.append("데이터/LLM 장애 지속: 신규 매수 제외 (" + ", ".join(d.health.failing()) + ")")
            intents = [i for i in intents if i.side == "sell"]
        pending = self._pending_buys()
        cfg = d.runtime()  # fresh right before the risk check: a /stop or pause during this run applies here
        out = apply_risk(intents, pf, mkt, cfg.budget_usd, cfg.risk, cfg.mode, circuit_breaker_tripped(pf, cfg.risk),
                         cfg.active_rules(), pending=pending)
        accepted, capped = cap_daily_buys(out.accepted, mkt, cfg)
        rep.rejected = [(i.ticker, why) for i, why in out.rejected] + [(i.ticker, why) for i, why in capped]
        out.accepted = accepted
        expires = trading_session(next_trading_day(session_date)).open_kst
        staged = d.executor.stage(out.accepted, cfg.mode, cfg.rebuy_auto, expires)
        rep.staged = staged.staged_ids
        self._notices(lambda: notify_stop_loss_decided(d, staged.staged_ids, pf, cfg))
        self._notices(lambda: notify_stop_loss_updates(d, now))  # live orders finalised at the top of this run
        self._snapshot(session_date, pf)
        self._mark("post_close", session_date)
        self._budget_alert(now)
        return rep

    @staticmethod
    def _notices(fn) -> None:
        """Stop-loss notices never break the cycle (done-mark, snapshot, news poll): failures are logged and
        the undelivered notices are retried on the next run."""
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log.error(redact(f"stop-loss notice step failed: {type(e).__name__}: {e}"))

    def _snapshot(self, session_date: date, pf) -> None:
        from stockbot.models import EquitySnapshot

        try:
            spy = self.d.prices.close_on(MACRO_TICKERS["spy"], session_date)
        except KeyError:
            spy = None
        with self.d.session_factory() as s:
            s.merge(EquitySnapshot(date=session_date, equity=pf.equity, cash=pf.cash, spy_close=spy))
            s.commit()

    def pre_open(self, session_date: date, now: datetime) -> list[int]:
        from stockbot.pipeline.news_watch import NewsWatcher

        live = self._live()
        if live is not None:  # daily account sync + loss baseline (spec 5.6); failures pause inside
            live.sync(now)
        else:
            self._reconcile_live(now)
        self._notices(lambda: notify_stop_loss_updates(self.d, now))  # the sync may have recorded stop-loss fills
        return NewsWatcher(self.d).poll(now)

    def at_open(self, session_date: date, now: datetime, final: bool = False):
        d = self.d
        live = self._live()
        if live is not None:  # never trade live before this process synced the account
            live.ensure_synced(now)
        cfg = d.runtime()
        pf = portfolio_view(d, PriceMarket(d.prices, session_date))
        halted = trading_halted(cfg)
        allow = not cfg.mode.paused and not halted and not circuit_breaker_tripped(pf, cfg.risk)
        results = d.executor.execute_ready(now, allow_buys=allow, halted=halted)
        results += d.broker.process_open_orders(now, allow_buys=allow)
        if live is None:
            results += self._reconcile_live(now)
        self._mark("open", session_date)
        bad = [r for r in results if r.guard == "BAD_QUOTE"]
        if bad:
            self._pause([f"시세 이상 ({', '.join(sorted({r.ticker for r in bad}))}): {bad[0].message}"])
        # not a stale quote: a live order whose answer was lost waits for reconciliation (already alerted),
        # a live order waiting for the account sync / the live lease stays staged for the next run
        waiting = [r for r in results if r.status == "deferred" and r.guard not in ("KIS_UNKNOWN", "LIVE_LOCKED")]
        if final and waiting:
            self._pause([f"시세 지연이 계속되어 주문 {len(waiting)}건 미체결 ({', '.join(sorted({r.ticker for r in waiting}))})"])
        filled = [r for r in results if r.status == "filled"]
        if filled:
            lines = [f"- {r.ticker} {'매수' if r.side == 'buy' else '매도'} {r.fill_qty}주 @ ${r.fill_price:,.2f}"
                     for r in filled]
            self.d.notifier.send("✅ 체결 완료\n" + "\n".join(lines))
        rejected = [r for r in results if r.status == "rejected"]
        if rejected:
            self.d.notifier.send("⚠️ 주문 거절\n" + "\n".join(f"- {r.ticker}: {r.message}" for r in rejected))
        self._notices(lambda: notify_stop_loss_updates(self.d, now))
        return results
