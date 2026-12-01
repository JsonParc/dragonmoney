"""The live (real-money) double lock (spec 5.3) and the daily loss guard (spec 5.7).

A real order may go out only when LiveGate.reasons(now) is empty. Every condition is checked on every
call and every failing one is reported; anything that cannot be read counts as failing (fail closed).
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal

from stockbot.broker.kis import _session_for
from stockbot.broker.kis_client import KisSchemaError
from stockbot.config import trading_halted
from stockbot.market_calendar import next_trading_day
from stockbot.risk.hard_limits import SESSION_MARGIN, HardLimits, usd
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv
from stockbot.telegram.commands import set_paused

log = logging.getLogger(__name__)

LIVE_ENV = "kis_live"
CHECK_MAX_AGE = timedelta(hours=24)
CHECK_KEY = "kis_check_ok"
DAY_START_KEY = "kis_day_start"
LOSS_ALERT_KEY = "kis_day_loss_alerted"
REPAUSE_NOTE_KEY = "kis_day_loss_repause_noted"
LOSS_REASON = "실전 하루 손실 한도 초과"
REPAUSE_NOTE = "실전 하루 손실 한도를 여전히 넘어 다시 멈췄습니다 (다음 장에 초기화)"


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


class LiveGate:
    def __init__(self, settings, session_factory, runtime_fn: Callable, clock: Callable[[], datetime]):
        self.settings = settings
        self._sf = session_factory
        self._runtime = runtime_fn
        self._clock = clock
        self._synced = False  # per process: a restart must sync the account again before ordering

    def mark_synced(self) -> None:
        self._synced = True

    def mark_unsynced(self) -> None:
        """A failed account sync closes the gate again until the next good sync."""
        self._synced = False

    @property
    def synced(self) -> bool:
        return self._synced

    def reasons(self, now: datetime | None = None, side: Literal["buy", "sell"] = "buy") -> list[str]:
        """Every unmet condition, in a fixed order. Empty list = this real order is allowed.

        A pause (and the /stop halt) blocks buys only here: sells continue while paused (spec 5.7); while
        halted the executor and the pipeline let only forced stop-loss and /liquidate sells reach the broker.
        Every other condition applies to both sides. An unknown side is treated as a buy (and reported)."""
        now = _aware(now if now is not None else self._clock())
        out: list[str] = []
        if side not in ("buy", "sell"):
            out.append(f"알 수 없는 주문 방향: {side!r}")
        if getattr(self.settings, "live_trading_enabled", False) is not True:
            out.append("STOCKBOT_LIVE_TRADING_ENABLED 꺼짐")
        try:
            mode = self._runtime().mode
        except Exception as e:
            log.error(redact(f"live gate: runtime read failed: {type(e).__name__}: {e}"))
            mode = None
            out.append("런타임 설정을 읽지 못함 (실전 모드·일시정지 확인 불가)")
        if mode is not None and mode.broker != "real":
            out.append("실전 모드 아님 (/mode real 필요)")
        check = self._check_problem(now)
        if check:
            out.append(check)
        if not self._synced:
            out.append("계좌 동기화 전")
        if side != "sell" and mode is not None and trading_halted(mode):
            out.append("긴급 정지 중 (/stop, 재개는 /resume)")
        if side != "sell" and mode is not None and mode.paused is not False:
            out.append(f"일시정지 중 ({mode.pause_reason})" if mode.pause_reason else "일시정지 중")
        missing = HardLimits.from_settings(self.settings).missing()
        if missing:
            out.append("하드 리밋 환경변수 미설정: " + ", ".join(missing))
        return out

    def _check_problem(self, now: datetime) -> str | None:
        return check_record_problem(self._sf, now)


def check_record_problem(session_factory, now: datetime) -> str | None:
    """Why the stored live connection test does not count (missing, other env, unreadable, older than
    24 h, from the future), or None when it is a fresh kis_live pass."""
    now = _aware(now)
    try:
        with session_factory() as s:
            rec = get_kv(s, CHECK_KEY)
    except Exception as e:
        log.error(redact(f"live gate: check record read failed: {type(e).__name__}: {e}"))
        return "연결 테스트 기록을 읽지 못함"
    at = None
    if isinstance(rec, dict) and isinstance(rec.get("at"), str):
        try:
            at = _aware(datetime.fromisoformat(rec["at"]))
        except ValueError:
            at = None
    if at is None:
        return "연결 테스트 기록 없음 (/kischeck 필요)"
    if rec.get("env") != LIVE_ENV:
        return f"연결 테스트가 실전({LIVE_ENV}) 기록이 아님 (/kischeck 필요)"
    age = now - at
    if age < timedelta(0):
        return "연결 테스트 시각이 현재보다 뒤임 (/kischeck 다시 필요)"
    if age > CHECK_MAX_AGE:
        return "연결 테스트가 24시간보다 오래됨 (/kischeck 다시 필요)"
    return None


def _number(x) -> float | None:
    if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x):
        return float(x)
    return None


def loss_session_date(now: datetime) -> date:
    """US session a daily-loss call belongs to. Up to the close + 1 h a call stays on the session that
    just closed (post-close checks); after that it is filed under the UPCOMING session, so the pre-open
    sync sets that session's baseline (spec 5.6: the day's first sync)."""
    now = _aware(now)
    s = _session_for(now)  # the latest session that opened at or before now
    if now > s.close_kst + SESSION_MARGIN:
        return next_trading_day(s.date)
    return s.date


def _record_date(rec) -> str | None:
    """The record's ISO session date, or None when the record is not a dict with a valid date."""
    if not isinstance(rec, dict) or not isinstance(rec.get("date"), str):
        return None
    try:
        date.fromisoformat(rec["date"])
    except ValueError:
        return None
    return rec["date"]


def _send_once(deps, text: str, key: str, session_date: str) -> None:
    """Send and remember (KV) for this session; a failed send is retried on the next call."""
    try:
        if deps.notifier.send(text) is False:  # not delivered (TelegramNotifier): retried on the next call
            return
    except Exception as e:  # the pause already holds
        log.warning(redact(f"daily loss alert failed: {type(e).__name__}: {e}"))
        return
    with deps.session_factory() as s:
        set_kv(s, key, session_date)
        s.commit()


def daily_loss_guard(deps, broker, now: datetime) -> bool:
    """True when today's live loss is over STOCKBOT_LIVE_MAX_DAILY_LOSS_USD: new buys are paused
    (persisted; sells continue) and one alert is sent per US session (remembered in KV across restarts).
    If the user resumes and the loss is still over the cap, it pauses again with one short note per session.

    The baseline is the equity at the first call filed under the session (see loss_session_date), stored
    in KV. A baseline record that exists but is unreadable fails closed (pause + alert). Errors from
    broker.equity() propagate; a non-finite equity raises KisSchemaError.
    """
    cap = HardLimits.from_settings(deps.settings).max_daily_loss_usd
    if _number(cap) is None or cap <= 0:
        return False  # the live gate is closed anyway (limits incomplete)
    session_date = loss_session_date(now).isoformat()
    equity = broker.equity()
    if _number(equity) is None:
        raise KisSchemaError(f"KIS 평가금액이 숫자가 아님: {equity!r}")
    with deps.session_factory() as s:
        rec = get_kv(s, DAY_START_KEY)
        rec_date = _record_date(rec)
        if rec is None or (rec_date is not None and rec_date != session_date):
            set_kv(s, DAY_START_KEY, {"date": session_date, "equity": float(equity)})
            s.commit()
            return False
        start = _number(rec.get("equity")) if rec_date is not None else None
        alerted = get_kv(s, LOSS_ALERT_KEY) == session_date
        noted = get_kv(s, REPAUSE_NOTE_KEY) == session_date
    if start is None:  # the baseline record is unreadable: cannot tell the loss, so stop buying
        text = "⛔ 실전 하루 손실 기준값을 읽을 수 없어 신규 매수를 멈췄습니다. 손절 매도는 계속합니다. 확인 후 /resume (PIN)"
    else:
        loss = start - equity
        if not loss > cap:
            return False
        text = (f"⛔ {LOSS_REASON}: 시작 {usd(start)} → 현재 {usd(equity)} (손실 {usd(loss)}, 한도 {usd(cap)}).\n"
                f"신규 매수를 멈췄습니다. 손절 매도는 계속합니다. 확인 후 /resume (PIN)")
    was_paused = deps.runtime().mode.paused
    if not was_paused:
        set_paused(deps, True, LOSS_REASON)
    if not alerted:
        _send_once(deps, text, LOSS_ALERT_KEY, session_date)
    elif not was_paused and not noted:  # resumed, still over the cap: paused again
        _send_once(deps, "⛔ " + REPAUSE_NOTE, REPAUSE_NOTE_KEY, session_date)
    return True
