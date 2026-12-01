"""SwitchingBroker: the one broker the bot uses. Routes to the paper broker or the live KIS broker by the
runtime mode, and guards every real order (spec 5.3 double lock, 5.6 restart/sync, 5.7 errors).

A real order goes out only when ALL hold (checked in place() and again, with the final limit price,
right before the POST in pre_send_check):
  - the live gate is open for this side (env switch, real mode, fresh /kischeck, account synced in this
    process, not paused for buys, hard limits configured)
  - this process holds the live lease (one trading instance per DB)
  - the order row was created after the switch to real mode (live_since), and this process synced the
    account after that switch
  - buys: hard limits (per order, per day), KIS USD cash minus the bot's own unfilled buys, daily loss
    guard; sells: the bot's own unsold shares
Anything that cannot be checked refuses the order (fail closed). Waiting only for a sync or for the lease
defers the order (it stays 'staged' for a later run); anything else rejects it. Neither ever touches an
order row that already left the 'staged' state.

In paper mode no live order is ever sent, but while live orders are unresolved reconcile_live() keeps
recording their fills / cancels / session end (lease required).
"""
from __future__ import annotations

import logging
import math
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from stockbot.broker.base import OrderResult, Quote
from stockbot.broker.kis import UNRESOLVED, KisBroker, _guard_for, odno_of, odt_of
from stockbot.broker.kis_client import KisError, KisRateLimited, KisTimeout, KisTransientError
from stockbot.broker.kis_symbols import kis_symbol
from stockbot.broker.live_gate import LIVE_ENV, LOSS_REASON, LiveGate, daily_loss_guard, loss_session_date
from stockbot.config import trading_halted
from stockbot.models import OrderRow
from stockbot.orders_store import aware_utc, row_from_intent
from stockbot.pause import KIS_CONN, KIS_ERRORS, KIS_FOREIGN, add_pause
from stockbot.risk.guards import FillRecord
from stockbot.risk.hard_limits import HardLimits, check_hard_limits, today_buy_usd, usd
from stockbot.risk.portfolio import PositionView
from stockbot.risk.rules import OrderIntent, allowed_while_halted
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, save_runtime, set_kv

log = logging.getLogger(__name__)

LIVE_LOCKED = "LIVE_LOCKED"
LEASE_KEY = "live_lease"
LEASE_TTL = timedelta(minutes=10)
LIVE_SINCE_KEY = "live_since"
ACK_KEY = "kis_ack_unknown"              # foreign holdings/orders the user acknowledged with /resume (PIN)
UNKNOWN_CUR_KEY = "kis_unknown_current"  # foreign items found by the latest sync
UNKNOWN_ALERTED_KEY = "kis_unknown_alerted"
PEAK_KEY = "kis_live_peak_equity"
PEAK_PNL_KEY = "kis_live_peak_pnl"  # the bot's highest P&L level seen in real mode (drawdown breaker, I1)
FOREIGN_REASON = "실계좌에 봇이 모르는 보유/주문"
CONN_REASON = "실전 연결 오류"
ERRORS_REASON = "실전 API 연속 오류"
LEASE_REASON = "다른 인스턴스가 실전 주문 중 (직전 실행의 잠금이면 최대 10분 뒤 넘겨받음)"
NO_LEASE_REASON = "실전 주문 권한 없음 (계좌 동기화 필요)"
UNSYNCED_REASON = "계좌 동기화 전"  # LiveGate's wording
RESYNC_REASON = "계좌 동기화 전 (실전 재전환 후 아직 동기화 안 됨)"
# temporary KIS trouble (final review I2): blocks new live buys until the next good account sync, no PIN needed
BLOCK_KEY = "kis_transient_block"
BLOCK_REASON = "실전 API 일시 오류 (다음 계좌 동기화 성공 시 자동 해제)"
TRANSIENT_REASONS = {UNSYNCED_REASON, RESYNC_REASON, LEASE_REASON, NO_LEASE_REASON, BLOCK_REASON}
STALE_ROW_REASON = "실전 전환 전에 만든 주문"
HALT_GUARD = "HALTED"
HALT_REASON = "긴급 정지 중 (/stop): 강제 손절·전량 매도만 실행"
# live buy orders whose unfilled part may still take KIS cash
CASH_HOLDING_STATUSES = ("sending", "open", "cancelling", "unknown")
# results/exceptions that count as a KIS API error; the first two pause at once (spec 5.7)
ERROR_GUARDS = {"KIS_AUTH", "KIS_SCHEMA", "KIS_RATE", "KIS_TIMEOUT", "KIS_TRANSIENT", "KIS_API", "KIS_ERROR",
                "KIS_UNKNOWN"}
PAUSE_GUARDS = {"KIS_AUTH", "KIS_SCHEMA"}
# a streak made only of these blocks buys until the next good sync instead of pausing (PIN) them
TRANSIENT_GUARDS = {"KIS_TRANSIENT", "KIS_TIMEOUT", "KIS_RATE"}
MAX_CONSECUTIVE_ERRORS = 3
RESYNC_GAP = timedelta(minutes=5)  # ensure_synced does not hammer KIS after a failed sync


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


def _parse_ts(v) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return _aware(datetime.fromisoformat(v))
    except ValueError:
        return None


def _is_transient(e: BaseException) -> bool:
    return isinstance(e, (KisTransientError, KisRateLimited, KisTimeout))


def _short(text: str, n: int = 200) -> str:
    text = redact(text)
    return text if len(text) <= n else text[: n - 1] + "…"


class _DepsView:
    """The few Deps members set_paused / daily_loss_guard use, built from the broker's own parts."""

    def __init__(self, settings, session_factory, runtime_fn: Callable, notifier):
        self.settings = settings
        self.session_factory = session_factory
        self._runtime = runtime_fn
        self.notifier = notifier

    def runtime(self):
        return self._runtime()

    def save_runtime(self, cfg) -> None:
        with self.session_factory() as s:
            save_runtime(s, cfg)
            s.commit()


class _NullNotifier:
    def send(self, text, buttons=None):
        log.warning(redact(f"(no notifier) {text}"))


class SwitchingBroker:
    def __init__(self, paper, live: KisBroker | None, gate: LiveGate, runtime_fn: Callable, settings,
                 session_factory, *, notifier=None, instance_id: str | None = None):
        self.paper = paper
        self.live = live
        self.gate = gate
        self._runtime = runtime_fn
        self.settings = settings
        self._sf = session_factory
        self.notifier = notifier or _NullNotifier()
        self.instance_id = instance_id or uuid.uuid4().hex
        self._deps = _DepsView(settings, session_factory, runtime_fn, self.notifier)
        self._errors = 0
        self._streak_transient = True  # every error of the current streak was temporary trouble
        self._block_mem = False        # the block could not be written to the DB: held in memory
        self._err_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._last_sync_try: datetime | None = None
        self._synced_since = None  # live_since value the last good sync was made under
        self._alerted: set = set()

    # ------------------------------------------------------------ routing
    def is_real(self) -> bool:
        return self._runtime().mode.broker == "real"

    def active(self):
        """live when the runtime mode is real, else paper. Real mode without a live broker raises."""
        if not self.is_real():
            return self.paper
        if self.live is None:
            raise RuntimeError("실전 모드인데 실전 브로커(KIS 실전 환경변수)가 설정되지 않음")
        return self.live

    @property
    def name(self) -> str:
        return (self.live.name if self.live is not None else LIVE_ENV) if self.is_real() else self.paper.name

    @property
    def synced(self) -> bool:
        return self.gate.synced

    # ------------------------------------------------------------ reads
    def _live_call(self, fn):
        if self.live is None:
            raise RuntimeError("실전 브로커(KIS 실전 환경변수)가 설정되지 않음")
        try:
            out = fn()
        except KisError as e:
            self._record_error(_guard_for(e), f"{type(e).__name__}: {e}")
            raise
        self._reset_errors()  # 'consecutive' means consecutive: a good read ends the streak
        return out

    def get_quote(self, ticker: str) -> Quote:
        if not self.is_real():
            return self.paper.get_quote(ticker)
        return self._live_call(lambda: self.live.get_quote(ticker))

    def positions(self) -> dict[str, PositionView]:
        """Real mode: only what the bot itself bought (net filled qty from its own kis_live rows), capped at
        what KIS holds. Holdings the user bought in the app are never shown, so never traded."""
        if not self.is_real():
            return self.paper.positions()
        return self._live_call(self._live_positions)

    def _live_positions(self) -> dict[str, PositionView]:
        kis = self.live.positions()
        out: dict[str, PositionView] = {}
        for t, net in self._bot_net_qty().items():
            if net <= 0:
                continue
            p = kis.get(kis_symbol(t) or t)
            if p is None or p.qty <= 0:
                continue
            out[t] = PositionView(ticker=t, qty=min(p.qty, net), avg_price=p.avg_price, last_price=p.last_price)
        return out

    def cash(self) -> float:
        if not self.is_real():
            return self.paper.cash()
        return self._live_call(self.live.cash)

    def fills_since(self, since: datetime) -> list[FillRecord]:
        return self.active().fills_since(since)

    def realized_pnls(self) -> list[float]:
        return self.active().realized_pnls()

    def invalidate(self) -> None:
        if self.live is not None:
            self.live.invalidate()

    def peak_equity(self) -> float:
        if not self.is_real():
            return self.paper.peak_equity()
        with self._sf() as s:
            v = get_kv(s, PEAK_KEY)
        return float(v) if isinstance(v, (int, float)) else 0.0

    def update_peak(self, equity: float) -> float:
        if not self.is_real():
            return self.paper.update_peak(equity)
        with self._sf() as s:
            v = get_kv(s, PEAK_KEY)
            peak = max(float(v), equity) if isinstance(v, (int, float)) and math.isfinite(v) else equity
            set_kv(s, PEAK_KEY, peak)
            s.commit()
        return peak

    def bot_ledger_pnl(self) -> float:
        """The bot's P&L from its OWN fill ledger (kis_live rows with fills): sell proceeds - buy costs + the value
        of the shares the ledger says the bot still holds, capped at what KIS holds (shares gone from the account
        count as lost) and priced at the KIS balance's CURRENT price (now_pric2) read now. Never a KIS average
        (Codex §7.8 P1, §7.10) and never the price store's closes, which may be old. Fees are not included.
        Raises ValueError when the ledger or a needed current price cannot be read; KIS read errors propagate."""
        flow = 0.0
        net: dict[str, int] = defaultdict(int)
        with self._sf() as s:
            rows = s.execute(select(OrderRow.ticker, OrderRow.side, OrderRow.fill_qty, OrderRow.fill_price).where(
                OrderRow.broker == self.live.name, OrderRow.fill_qty > 0)).all()
        for t, side, q, p in rows:
            if not (isinstance(p, (int, float)) and math.isfinite(p) and p > 0):
                raise ValueError(f"봇 체결 기록에 체결가가 없음: {t} {side} {q}주")
            flow += q * p if side == "sell" else -q * p
            net[t] += q if side == "buy" else -q
        held = self.live.positions() if any(n for n in net.values()) else {}
        value = 0.0
        for t, n in net.items():
            if n < 0:
                raise ValueError(f"봇 체결 기록상 산 것보다 많이 팜: {t} {n}주")
            p = held.get(kis_symbol(t) or t)
            q = min(n, p.qty) if p is not None else 0
            if q <= 0:
                continue
            if not (isinstance(p.last_price, (int, float)) and math.isfinite(p.last_price) and p.last_price > 0):
                raise ValueError(f"KIS 현재가가 없음: {t} ({p.last_price!r})")
            value += q * p.last_price
        pnl = flow + value
        if not math.isfinite(pnl):
            raise ValueError("봇 손익이 숫자가 아님")
        return pnl

    def live_drawdown(self, budget: float) -> tuple[float, float] | None:
        """Real mode: (drawdown equity, peak) on the bot's own money, else None (paper uses its own cash).

        drawdown equity = budget + bot_ledger_pnl(). Deposits, withdrawals, dollar moves and the user's own
        buys change KIS cash and KIS averages but not this. The peak is stored as a P&L level (starts at 0 = the
        budget itself; only /resetpeak sets it lower), so a budget change never trips the breaker by itself.
        Never raises: an unreadable ledger or budget gives NaN, which the breaker treats as tripped (buys stop,
        while the portfolio view -- and with it the forced stop-losses -- keeps working)."""
        if not self.is_real() or self.live is None:
            return None
        nan = float("nan")
        if not (isinstance(budget, (int, float)) and math.isfinite(budget) and budget > 0):
            log.error(redact(f"drawdown: unusable budget {budget!r}"))
            return nan, nan
        try:
            pnl = self.bot_ledger_pnl()
            with self._sf() as s:
                rec = get_kv(s, PEAK_PNL_KEY)
                if isinstance(rec, (int, float)) and not isinstance(rec, bool) and math.isfinite(rec):
                    peak = max(float(rec), pnl)
                else:  # none yet (or unreadable): the budget is the starting high-water mark
                    peak = max(0.0, pnl)
                if rec != peak:
                    set_kv(s, PEAK_PNL_KEY, peak)
                    s.commit()
        except Exception as e:  # noqa: BLE001 - fail closed for buys, never break the view
            log.error(redact(f"drawdown basis unreadable: {type(e).__name__}: {e}"))
            return nan, nan
        return budget + pnl, budget + peak

    def reset_peak(self, pos: dict[str, PositionView], budget: float) -> tuple[float, float]:
        """/resetpeak (PIN): fix the drawdown peak at the level verified NOW (Codex §7.8: never deferred to a
        later check, which would absorb losses made in between). Returns (old peak, new peak) as money levels.
        Raises when the level cannot be read or is not positive (re-basing there would switch the breaker off).
        `pos` (store-priced) is used in paper mode only; real mode prices at the KIS current price."""
        if not self.is_real():
            return self.paper.reset_peak(pos, budget)
        if not (isinstance(budget, (int, float)) and math.isfinite(budget) and budget > 0):
            raise ValueError(f"투입금 한도가 올바르지 않음: {budget!r}")
        pnl = self.bot_ledger_pnl()
        if not budget + pnl > 0:
            raise ValueError(f"봇 자본이 0 이하 ({usd(budget + pnl)})")
        with self._sf() as s:
            rec = get_kv(s, PEAK_PNL_KEY)
            old = float(rec) if isinstance(rec, (int, float)) and not isinstance(rec, bool) else 0.0
            set_kv(s, PEAK_PNL_KEY, pnl)
            s.commit()
        return budget + old, budget + pnl

    def process_open_orders(self, now: datetime, allow_buys: bool = True) -> list[OrderResult]:
        if not self.is_real():
            return self.paper.process_open_orders(now, allow_buys=allow_buys)
        # order-side work (it may send cancels): only a synced process holding the lease
        if self.live is None or not self.gate.synced or self._lease_problem(now, refresh=False):
            return []
        try:
            out = self.live.process_open_orders(now, allow_buys=allow_buys)
        except KisError as e:
            log.error(redact(f"live order sync failed: {type(e).__name__}: {e}"))
            self._record_error(_guard_for(e), f"{type(e).__name__}: {e}")
            return []
        self._reset_errors()
        return out

    # ------------------------------------------------------------ place
    def _halt_problem(self, intent: OrderIntent) -> str | None:
        """/stop, read fresh for this order: only forced stop-loss and /liquidate sells may go out.
        An unreadable runtime counts as halted for every other order (fail closed)."""
        if allowed_while_halted(intent):
            return None
        try:
            halted = trading_halted(self._runtime())
        except Exception:  # noqa: BLE001
            halted = True
        return HALT_REASON if halted else None

    def _halt_refuse(self, intent: OrderIntent, reason: str) -> OrderResult:
        """Hold an order during the halt: never sent. A staged row is cancelled (compare-and-set), a new intent
        gets a cancelled row; a row that already went further keeps its state."""
        try:
            name = self.name
        except Exception:  # noqa: BLE001 - runtime unreadable: the row still records the refusal
            name = ""
        with self._sf() as s:
            row = s.execute(select(OrderRow).where(
                OrderRow.idempotency_key == intent.idempotency_key)).scalar_one_or_none()
            if row is None:
                row = row_from_intent(intent, "cancelled", False, name)
                row.message, row.guard_code = reason, HALT_GUARD
                s.add(row)
                try:
                    s.commit()
                except IntegrityError:
                    s.rollback()
                    row = s.execute(select(OrderRow).where(
                        OrderRow.idempotency_key == intent.idempotency_key)).scalar_one()
            else:
                s.execute(update(OrderRow).where(OrderRow.id == row.id, OrderRow.status == "staged")
                          .values(status="cancelled", message=reason, guard_code=HALT_GUARD))
                s.commit()
                s.refresh(row)
            log.warning(redact(f"order #{row.id} {intent.ticker} {intent.side} held: {reason}"))
            return KisBroker._result(row)

    def place(self, intent: OrderIntent, now: datetime) -> OrderResult:
        halt = self._halt_problem(intent)
        if halt:
            return self._halt_refuse(intent, halt)
        if not self.is_real():
            return self.paper.place(intent, now)
        if self.live is None:
            return self._refuse(intent, LIVE_LOCKED, "실전 브로커 미설정 (KIS 실전 환경변수 없음)")
        try:
            problems = self._live_problems(intent, now)
        except Exception as e:  # anything unreadable refuses the order
            problems = [f"실전 주문 점검 실패: {type(e).__name__}: {e}"]
        if problems:
            # only waiting for a sync / the lease: keep the order staged so a later run retries it (an
            # emergency stop-loss sell must survive a restart); anything else rejects it
            defer = all(p in TRANSIENT_REASONS for p in problems)
            return self._refuse(intent, LIVE_LOCKED, ", ".join(problems), defer=defer, now=now)
        res = self.live.place(intent, now, pre_send_check=self._pre_send_check(now))
        self._after(res)
        return res

    def _sync_problem(self) -> str | None:
        """The gate may still say 'synced' from before a real -> paper -> real round trip: a sync only
        counts for the live_since it was made under."""
        if not self.gate.synced:
            return None  # the gate reports it
        with self._sf() as s:
            since = get_kv(s, LIVE_SINCE_KEY)
        return None if since is not None and since == self._synced_since else RESYNC_REASON

    def _live_problems(self, intent: OrderIntent, now: datetime) -> list[str]:
        out = list(self.gate.reasons(now, side=intent.side))
        if intent.side != "sell":
            block = self.transient_block()
            if block:
                out.append(block)
        resync = self._sync_problem()
        if resync:
            out.append(resync)
        lease = self._lease_problem(now, refresh=not out)
        if lease:
            out.append(lease)
        stale = self._stale_row_problem(intent)
        if stale:
            out.append(stale)
        return out

    def _stale_row_problem(self, intent: OrderIntent) -> str | None:
        with self._sf() as s:
            since = _parse_ts(get_kv(s, LIVE_SINCE_KEY))
            created = s.execute(select(OrderRow.created_at).where(
                OrderRow.idempotency_key == intent.idempotency_key)).first()
        if since is None:
            return "실전 전환 기록 없음 (/mode real 다시 필요)"
        if created is not None:  # a new intent gets its row now, after the switch
            at = aware_utc(created[0])
            if at is None or at < since:
                return STALE_ROW_REASON
        return None

    def _pre_send_check(self, now: datetime):
        live = self.live

        def check(intent: OrderIntent, price: float):
            halt = self._halt_problem(intent)  # a /stop that arrived while this order was being prepared
            if halt:
                return HALT_GUARD, halt
            reasons = self.gate.reasons(now, side=intent.side)
            if reasons:
                return LIVE_LOCKED, ", ".join(reasons)
            lease = self._sync_problem() or self._lease_problem(now, refresh=False)
            if lease:
                return LIVE_LOCKED, lease
            if intent.side == "sell":
                owned = self._bot_net_qty().get(intent.ticker, 0) - self._selling(intent)
                if intent.qty > owned:
                    return "NOT_OWNED", (f"{intent.ticker}: 봇이 팔 수 있는 수량 {max(owned, 0)}주 < 매도 {intent.qty}주 "
                                         f"(직접 산 주식은 건드리지 않음)")
                return None
            block = self.transient_block()
            if block:
                return LIVE_LOCKED, block
            total = today_buy_usd(self._sf, live.name, loss_session_date(now))
            why = check_hard_limits(HardLimits.from_settings(self.settings), intent, price, total)
            if why:
                return "HARD_LIMIT", why
            cash = live.cash()
            need = intent.qty * price
            if not (isinstance(cash, (int, float)) and math.isfinite(cash)):
                return "KIS_CASH", f"KIS 달러 현금을 확인할 수 없음: {cash!r}"
            held = self._cash_in_open_buys(intent)
            if need > cash - held:
                return "KIS_CASH", (f"KIS 달러 현금 {usd(cash)} − 미체결 매수 {usd(held)} = {usd(cash - held)} "
                                    f"< 주문 {usd(need)}")
            if daily_loss_guard(self._deps, live, now):
                return "DAILY_LOSS", LOSS_REASON
            return None

        return check

    def _refuse(self, intent: OrderIntent, guard: str, reason: str, *, defer: bool = False,
                now: datetime | None = None) -> OrderResult:
        """Record the refusal on the order row. Only a 'staged' (or new) row is changed: an order that
        already went further keeps its state and its own result is returned.

        defer=True: the row stays (or is created) 'staged' for a later run; the result is 'deferred'."""
        from stockbot.execution.executor import STAGE_TTL

        reason = _short(reason, 500)
        broker = self.live.name if self.live is not None else LIVE_ENV
        status = "staged" if defer else "rejected"
        with self._sf() as s:
            row = s.execute(select(OrderRow).where(
                OrderRow.idempotency_key == intent.idempotency_key)).scalar_one_or_none()
            if row is None:
                row = row_from_intent(intent, status, False, "" if defer else broker)
                row.message, row.guard_code = reason, guard
                if defer:  # never run forever: same validity as an executor-staged order
                    row.stage_expires_at = (_aware(now or datetime.now(timezone.utc)) + STAGE_TTL
                                            ).astimezone(timezone.utc).replace(tzinfo=None)
                s.add(row)
                try:
                    s.commit()
                except IntegrityError:
                    s.rollback()
                    row = s.execute(select(OrderRow).where(
                        OrderRow.idempotency_key == intent.idempotency_key)).scalar_one()
                    return KisBroker._result(row)
            else:
                values = (dict(message=reason, guard_code=guard) if defer else
                          dict(status="rejected", message=reason, guard_code=guard, broker=broker))
                s.execute(update(OrderRow).where(OrderRow.id == row.id, OrderRow.status == "staged")
                          .values(**values))
                s.commit()
                s.refresh(row)
            log.warning(redact(f"live order #{row.id} {intent.ticker} {intent.side} "
                               f"{'deferred' if defer else 'refused'}: {guard} {reason}"))
            return KisBroker._result(row)

    # ------------------------------------------------------------ errors / pause
    def _after(self, res: OrderResult) -> None:
        if res.guard in ERROR_GUARDS:
            self._record_error(res.guard, res.message)
        elif res.status in ("open", "filled"):
            self._reset_errors()

    def _reset_errors(self) -> None:
        with self._err_lock:
            self._errors = 0
            self._streak_transient = True

    def _record_error(self, guard: str | None, message: str) -> None:
        with self._err_lock:
            if self._errors == 0:
                self._streak_transient = True
            self._errors += 1
            self._streak_transient = self._streak_transient and guard in TRANSIENT_GUARDS
            n, only_transient = self._errors, self._streak_transient
            if guard in PAUSE_GUARDS or n >= MAX_CONSECUTIVE_ERRORS:
                self._errors = 0
                self._streak_transient = True
        detail = _short(f"[{guard}] {message}")
        if guard not in PAUSE_GUARDS and n >= MAX_CONSECUTIVE_ERRORS and only_transient:
            self._set_block(detail, f"⚠️ 실전 API 일시 오류가 연속 {MAX_CONSECUTIVE_ERRORS}회 났습니다: {detail}\n"
                                    f"신규 실전 매수를 잠시 막았습니다. 매도·손절은 계속합니다. 다음 계좌 동기화가 "
                                    f"성공하면 자동으로 풀립니다 (PIN 불필요).")
        elif guard in PAUSE_GUARDS:
            self._pause_alert(f"{CONN_REASON}: {detail}",
                              f"⛔ {CONN_REASON} ({'인증' if guard == 'KIS_AUTH' else '응답 형식'}): {detail}\n"
                              f"신규 매수를 멈췄습니다. 확인 후 /resume (PIN)")
        elif n >= MAX_CONSECUTIVE_ERRORS:
            self._pause_alert(f"{ERRORS_REASON}: {detail}", code=KIS_ERRORS, text=
                              f"⛔ 실전 API 오류가 연속 {MAX_CONSECUTIVE_ERRORS}회 났습니다: {detail}\n"
                              f"신규 매수를 멈췄습니다. 확인 후 /resume (PIN)")

    # ------------------------------------------------------------ temporary-trouble block (I2)
    def transient_block(self) -> str | None:
        """BLOCK_REASON while a temporary-trouble block is set; any stored value (even unreadable) or a read
        failure counts as blocked (fail closed). Only a good sync or /resume clears it."""
        if self._block_mem:
            return BLOCK_REASON
        try:
            with self._sf() as s:
                v = get_kv(s, BLOCK_KEY)
        except Exception:  # noqa: BLE001
            return BLOCK_REASON
        return None if v is None else BLOCK_REASON

    def _set_block(self, detail: str, text: str) -> None:
        """Block new live buys until the next good sync; alert only when the block is new."""
        try:
            with self._sf() as s:
                was = get_kv(s, BLOCK_KEY)
                set_kv(s, BLOCK_KEY, {"at": datetime.now(timezone.utc).isoformat(), "detail": detail})
                s.commit()
        except Exception as e:  # noqa: BLE001 - still blocked in this process
            log.error(redact(f"live block write failed: {type(e).__name__}: {e}"))
            was, self._block_mem = None, True
        if was is None:
            self._send(text)

    def _clear_block(self) -> bool:
        """After a good sync. True when a block was lifted."""
        had = self._block_mem
        self._block_mem = False
        try:
            with self._sf() as s:
                if get_kv(s, BLOCK_KEY) is not None:
                    set_kv(s, BLOCK_KEY, None)
                    s.commit()
                    had = True
        except Exception as e:  # noqa: BLE001 - the block stays; the next sync tries again
            log.error(redact(f"live block clear failed: {type(e).__name__}: {e}"))
            self._block_mem = True
            return False
        return had

    def _pause(self, code: str, reason: str) -> None:
        """Pause new buys (persisted) for this reason code, next to any other active reason (Codex §7.12)."""
        try:
            add_pause(self._deps, code, reason)
        except Exception as e:
            log.error(redact(f"live pause failed: {type(e).__name__}: {e}"))

    def _send(self, text: str) -> bool:
        try:
            return self.notifier.send(redact(text)) is not False  # False = not delivered (TelegramNotifier)
        except Exception as e:
            log.warning(redact(f"live alert failed: {type(e).__name__}"))
            return False

    def _pause_alert(self, reason: str, text: str, code: str = KIS_CONN) -> None:
        self._pause(code, _short(reason))
        self._send(text)

    def _alert_once(self, key, text: str) -> None:
        if key not in self._alerted and self._send(text):
            self._alerted.add(key)

    # ------------------------------------------------------------ lease
    def _lease(self) -> dict | None:
        with self._sf() as s:
            rec = get_kv(s, LEASE_KEY)
        return rec if isinstance(rec, dict) else None

    def _lease_problem(self, now: datetime, refresh: bool) -> str | None:
        """None when this process holds the lease (refreshed when asked), else the refusal reason."""
        rec = self._lease()
        if rec is None or not rec.get("id"):
            return NO_LEASE_REASON
        if rec.get("id") != self.instance_id:
            return LEASE_REASON
        if refresh:
            self._write_lease(now)
        return None

    def _write_lease(self, now: datetime) -> None:
        with self._sf() as s:
            set_kv(s, LEASE_KEY, {"id": self.instance_id, "at": _aware(now).isoformat()})
            s.commit()

    def _lease_free(self, now: datetime) -> bool:
        """The lease is absent, ours, unreadable or older than LEASE_TTL."""
        rec = self._lease()
        if rec is None or rec.get("id") in (None, "", self.instance_id):
            return True
        at = _parse_ts(rec.get("at"))
        return at is None or abs(_aware(now) - at) > LEASE_TTL

    # ------------------------------------------------------------ sync
    def ensure_synced(self, now: datetime) -> bool:
        """Sync if real mode and this process has not synced yet, or a temporary-trouble block waits for a
        good sync (at most once per RESYNC_GAP)."""
        if not self.is_real():
            return self.gate.synced
        if self.gate.synced and self.transient_block() is None:
            return True
        last = self._last_sync_try
        if last is not None and abs(_aware(now) - last) < RESYNC_GAP:
            return False
        return self.sync(now)

    def sync(self, now: datetime) -> bool:
        """Account sync (startup and every pre-open, spec 5.6). KIS is the truth:
        mark_interrupted -> ccnl sync -> positions/cash -> check -> foreign state -> lease -> synced,
        then the daily loss guard. Any failure pauses buys + alerts and leaves the gate closed."""
        if not self.is_real():
            return False
        now = _aware(now)
        with self._sync_lock:
            self._last_sync_try = now
            with self._sf() as s:
                since = get_kv(s, LIVE_SINCE_KEY)
            live = self.live
            if live is None:
                self.gate.mark_unsynced()
                self._pause_alert(f"{CONN_REASON}: 실전 브로커 미설정",
                                  "⛔ 실전 모드인데 KIS 실전 환경변수가 없어 실전 주문을 하지 않습니다. "
                                  "환경변수를 넣고 재시작하거나 /mode paper")
                return False
            if not self._lease_free(now):  # another process trades live: do not touch its orders
                return self._lease_lost()
            try:
                live.mark_interrupted()
                live.invalidate()
                live.process_open_orders(now)
                kis_pos = live.positions()
                live.cash()
                rep = live.check(now)
                if not rep.ok:
                    if rep.error is not None and _is_transient(rep.error):
                        raise rep.error
                    raise KisError("연결 테스트 실패: " + " / ".join(rep.lines))
                self._apply_foreign(self._foreign_state(now, kis_pos))  # pauses buys + alerts when found
                if not self._lease_free(now):  # taken by another process meanwhile
                    return self._lease_lost()
                self._write_lease(now)
            except Exception as e:
                self.gate.mark_unsynced()
                detail = _short(f"{type(e).__name__}: {e}")
                log.error(f"live sync failed: {detail}")
                if _is_transient(e):  # temporary trouble: the gate stays closed, no PIN pause
                    self._set_block(detail, f"⚠️ 실전 계좌 동기화 일시 실패 (KIS 일시 오류): {detail}\n"
                                            f"동기화될 때까지 실전 주문을 하지 않고, 몇 분 뒤 다시 시도합니다. "
                                            f"성공하면 자동으로 풀립니다 (PIN 불필요).")
                    return False
                self._pause_alert(f"{CONN_REASON}: {detail}",
                                  f"⛔ 실전 계좌 동기화 실패 — 신규 매수를 멈췄고 동기화될 때까지 실전 주문을 하지 않습니다.\n"
                                  f"{detail}\n확인 후 /resume (PIN)")
                return False
            self._synced_since = since
            self.gate.mark_synced()
            self._reset_errors()
            if self._clear_block():
                self._send("✅ 실전 계좌 동기화 성공 — KIS 일시 오류로 막았던 신규 실전 매수를 다시 허용합니다 (해제).")
            try:
                daily_loss_guard(self._deps, live, now)
            except Exception as e:
                detail = _short(f"{type(e).__name__}: {e}")
                self._pause_alert(f"{CONN_REASON}: {detail}",
                                  f"⛔ 실전 하루 손실 점검 실패 — 신규 매수를 멈췄습니다: {detail}\n확인 후 /resume (PIN)")
            return True

    def _lease_lost(self) -> bool:
        """Another process holds a fresh lease: stay unsynced (no live orders here). No pause: the pause
        is shared through the DB and would stop the instance that is trading correctly."""
        self.gate.mark_unsynced()
        self._alert_once(("lease", self.instance_id),
                         "⚠️ 실전 주문 잠금이 아직 다른 실행에 있습니다 (직전 실행이 남긴 잠금일 수 있음). "
                         "잠금이 10분 넘게 갱신되지 않으면 다음 동기화 때 넘겨받고, 그때까지 실전 주문은 보류합니다.")
        return False

    def release_lease(self) -> None:
        """Graceful shutdown: give the lease back so the next start can sync at once."""
        try:
            with self._sf() as s:
                rec = get_kv(s, LEASE_KEY)
                if isinstance(rec, dict) and rec.get("id") == self.instance_id:
                    set_kv(s, LEASE_KEY, None)
                    s.commit()
        except Exception as e:
            log.warning(redact(f"live lease release failed: {type(e).__name__}: {e}"))

    # ------------------------------------------------------------ live orders while in paper mode
    def unresolved_live_orders(self) -> int:
        if self.live is None:
            return 0
        with self._sf() as s:
            return len(s.execute(select(OrderRow.id).where(
                OrderRow.broker == self.live.name,
                OrderRow.status.in_(UNRESOLVED + ("sending",)))).all())

    def reconcile_live(self, now: datetime) -> list[OrderResult]:
        """Paper mode, live orders still unresolved: keep KIS as the truth for them (fills, cancels of
        expired remainders, session end). Never sends a new order. Needs the lease (one process only);
        separate from the gate's 'synced' flag, which only real mode sets."""
        if self.live is None or self.is_real() or not self.unresolved_live_orders():
            return []
        now = _aware(now)
        with self._sync_lock:
            if not self._lease_free(now):
                self._alert_once(("reconcile_lease", self.instance_id),
                                 "⚠️ 남은 실전 주문 확인을 다른 실행이 잠그고 있어 이번에는 건너뜁니다.")
                return []
            self._write_lease(now)
            try:
                self.live.mark_interrupted()
                out = self.live.process_open_orders(now)
            except Exception as e:  # paper mode: alert, no pause (the pause would stop paper buys)
                detail = _short(f"{type(e).__name__}: {e}")
                log.error(f"live reconcile failed: {detail}")
                self._alert_once(("reconcile_err", now.date().isoformat()),
                                 f"⚠️ 모의 모드에서 남은 실전 주문 확인 실패: {detail} — 다음 작업 때 다시 시도")
                return []
        return out

    def live_summary(self) -> tuple[dict[str, int], int]:
        """(the bot's live holdings by its own records, number of live orders still being reconciled)."""
        if self.live is None:
            return {}, 0
        return ({t: n for t, n in sorted(self._bot_net_qty().items()) if n > 0},
                self.unresolved_live_orders())

    # ------------------------------------------------------------ foreign state
    def _bot_net_qty(self) -> dict[str, int]:
        """Shares the bot holds by its own records: filled buys minus filled sells (kis_live rows)."""
        net: dict[str, int] = defaultdict(int)
        with self._sf() as s:
            for t, side, q in s.execute(select(OrderRow.ticker, OrderRow.side, OrderRow.fill_qty).where(
                    OrderRow.broker == self.live.name, OrderRow.fill_qty > 0)):
                net[t] += q if side == "buy" else -q
        return dict(net)

    def _selling(self, intent: OrderIntent) -> int:
        """Shares of this ticker already in other live sell orders that may still fill (not yet filled part)."""
        with self._sf() as s:
            rows = s.execute(select(OrderRow.qty, OrderRow.fill_qty).where(
                OrderRow.broker == self.live.name, OrderRow.ticker == intent.ticker, OrderRow.side == "sell",
                OrderRow.status.in_(("executing", "sending", "open", "cancelling", "unknown")),
                OrderRow.idempotency_key != intent.idempotency_key)).all()
        return sum(max(q - (f or 0), 0) for q, f in rows)

    def _cash_in_open_buys(self, intent: OrderIntent) -> float:
        """Dollars the bot's other unfilled live buys may still take: (qty - fill_qty) x limit price."""
        with self._sf() as s:
            rows = s.execute(select(OrderRow.qty, OrderRow.fill_qty, OrderRow.limit_price).where(
                OrderRow.broker == self.live.name, OrderRow.side == "buy",
                OrderRow.status.in_(CASH_HOLDING_STATUSES),
                OrderRow.idempotency_key != intent.idempotency_key)).all()
        total = 0.0
        for q, f, p in rows:
            left = max((q or 0) - (f or 0), 0)
            if left and (p is None or not math.isfinite(p)):
                raise ValueError("실전 미체결 매수에 지정가가 없어 남은 현금을 계산할 수 없음")
            total += left * (p or 0.0)
        return total

    def _foreign_state(self, now: datetime, kis_pos: dict[str, PositionView]) -> list[tuple[str, int, str]]:
        """(ack key, qty, label) for each KIS holding beyond what the bot bought (qty = the extra shares)
        and each of the session's KIS orders that is not one of ours (qty = 1)."""
        live = self.live
        by_sym: dict[str, int] = defaultdict(int)
        for t, n in self._bot_net_qty().items():
            by_sym[kis_symbol(t) or t] += n
        items: list[tuple[str, int, str]] = []
        for sym, p in sorted(kis_pos.items()):
            own = max(by_sym.get(sym, 0), 0)
            if p.qty > own:
                items.append((sym, p.qty - own, f"{sym} {p.qty}주 보유 (봇 기록 {own}주)"))
        fills = live.session_orders(now)
        known: set[tuple[str, str]] = set()
        known_undated: set[str] = set()
        unlinked: set[tuple[str | None, str, int]] = set()
        with self._sf() as s:
            for r in s.execute(select(OrderRow).where(OrderRow.broker == live.name)).scalars():
                o, d = odno_of(r), odt_of(r)
                if o and d:
                    known.add((d, o))
                elif o:
                    known_undated.add(o)
                elif r.status in ("unknown", "sending"):  # lost answer: KIS may list it without our odno
                    unlinked.add((kis_symbol(r.ticker), r.side, r.qty))
        for f in fills:
            if (f.ord_dt, f.odno) in known:
                continue
            if f.is_amendment and f.original_odno and (f.ord_dt, f.original_odno) in known:
                continue
            if not f.is_amendment and (f.ticker, f.side, f.ord_qty) in unlinked:
                continue
            side_ko = "매수" if f.side == "buy" else "매도"
            items.append((f"order:{f.ord_dt}:{f.odno}", 1,
                          f"{f.ticker} {side_ko} {f.ord_qty}주 주문 {f.odno} ({f.ord_dt})"))
        return items

    def _apply_foreign(self, items: list[tuple[str, int, str]]) -> None:
        """Pause buys + alert for anything not acknowledged: a holding counts as acknowledged only up to
        the quantity acknowledged (more shares later -> flagged again)."""
        with self._sf() as s:
            acked = read_acks(get_kv(s, ACK_KEY))
            prev = get_kv(s, UNKNOWN_ALERTED_KEY)
            set_kv(s, UNKNOWN_CUR_KEY, {k: q for k, q, _ in items})
            unacked = [(k, q, label) for k, q, label in items if q > acked.get(k, 0)]
            keys = sorted(f"{k}={q}" for k, q, _ in unacked)
            if not unacked:
                set_kv(s, UNKNOWN_ALERTED_KEY, [])  # a later reappearance alerts again
            s.commit()
        if not unacked:
            return
        self._pause(KIS_FOREIGN, FOREIGN_REASON)
        if keys != prev:
            text = ("⛔ 실계좌에 봇이 모르는 보유/주문이 있어 신규 매수를 멈췄습니다. 봇은 이것들을 건드리지 않습니다.\n"
                    + "\n".join(f"- {label}" for _, _, label in unacked)
                    + "\n확인 후 /resume (PIN) 하면 지금 수량까지 인정하고, 더 늘지 않는 한 다시 멈추지 않습니다.")
            if self._send(text):
                with self._sf() as s:
                    set_kv(s, UNKNOWN_ALERTED_KEY, keys)
                    s.commit()


def read_acks(v) -> dict[str, int]:
    """Acknowledged foreign items {key: qty}. Anything else (incl. the old plain-list format, which had no
    quantities) counts as nothing acknowledged: fail closed, the user re-acknowledges with /resume."""
    if not isinstance(v, dict):
        return {}
    return {k: int(q) for k, q in v.items()
            if isinstance(k, str) and isinstance(q, int) and not isinstance(q, bool) and q > 0}


def clear_transient_block(deps) -> None:
    """/resume (PIN): the user also lifts a temporary-trouble block (the next sync would anyway)."""
    with deps.session_factory() as s:
        if get_kv(s, BLOCK_KEY) is not None:
            set_kv(s, BLOCK_KEY, None)
            s.commit()


def acknowledge_unknown(deps) -> list[str]:
    """/resume (PIN, Telegram or web): accept the foreign holdings/orders found by the latest sync, at
    their current quantities. Returns labels like 'TSLA×5'."""
    with deps.session_factory() as s:
        cur = read_acks(get_kv(s, UNKNOWN_CUR_KEY))
        if not cur:
            return []
        acks = read_acks(get_kv(s, ACK_KEY))
        acks.update(cur)
        set_kv(s, ACK_KEY, acks)
        s.commit()
    return [f"{k}×{q}" if not k.startswith("order:") else k for k, q in sorted(cur.items())]
