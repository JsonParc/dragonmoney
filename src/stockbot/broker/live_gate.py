"""The live (real-money) double lock (spec 5.3) and the daily loss guard (spec 5.7).

A real order may go out only when LiveGate.reasons(now) is empty. Every condition is checked on every
call and every failing one is reported; anything that cannot be read counts as failing (fail closed).
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Callable

from stockbot.broker.kis import _session_for
from stockbot.broker.kis_client import KisSchemaError
from stockbot.risk.hard_limits import HardLimits, usd
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv
from stockbot.telegram.commands import set_paused

log = logging.getLogger(__name__)

LIVE_ENV = "kis_live"
CHECK_MAX_AGE = timedelta(hours=24)
CHECK_KEY = "kis_check_ok"
DAY_START_KEY = "kis_day_start"
LOSS_ALERT_KEY = "kis_day_loss_alerted"
LOSS_REASON = "실전 하루 손실 한도 초과"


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

    @property
    def synced(self) -> bool:
        return self._synced

    def reasons(self, now: datetime | None = None) -> list[str]:
        """Every unmet condition, in a fixed order. Empty list = real orders allowed."""
        now = _aware(now if now is not None else self._clock())
        out: list[str] = []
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
        if mode is not None and mode.paused is not False:
            out.append(f"일시정지 중 ({mode.pause_reason})" if mode.pause_reason else "일시정지 중")
        missing = HardLimits.from_settings(self.settings).missing()
        if missing:
            out.append("하드 리밋 환경변수 미설정: " + ", ".join(missing))
        return out

    def _check_problem(self, now: datetime) -> str | None:
        try:
            with self._sf() as s:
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


def daily_loss_guard(deps, broker, now: datetime) -> bool:
    """True when today's live loss is over STOCKBOT_LIVE_MAX_DAILY_LOSS_USD: new buys are paused
    (persisted) and one alert is sent per US session (remembered in KV across restarts).

    The day's baseline is the equity at the first call of the US session (stored in KV). Errors from
    broker.equity() propagate; a non-finite equity raises KisSchemaError.
    """
    cap = HardLimits.from_settings(deps.settings).max_daily_loss_usd
    if _number(cap) is None or cap <= 0:
        return False  # the live gate is closed anyway (limits incomplete)
    session_date = _session_for(_aware(now)).date.isoformat()
    equity = broker.equity()
    if _number(equity) is None:
        raise KisSchemaError(f"KIS 평가금액이 숫자가 아님: {equity!r}")
    with deps.session_factory() as s:
        rec = get_kv(s, DAY_START_KEY)
        if not (isinstance(rec, dict) and rec.get("date") == session_date):
            set_kv(s, DAY_START_KEY, {"date": session_date, "equity": float(equity)})
            s.commit()
            return False
        start = _number(rec.get("equity"))
        alerted = get_kv(s, LOSS_ALERT_KEY) == session_date
    if start is None:  # today's baseline is unreadable: cannot tell the loss, so stop buying
        text = "⛔ 실전 하루 손실 기준값을 읽을 수 없어 신규 매수를 멈췄습니다. 확인 후 /resume (PIN)"
    else:
        loss = start - equity
        if not loss > cap:
            return False
        text = (f"⛔ {LOSS_REASON}: 시작 {usd(start)} → 현재 {usd(equity)} (손실 {usd(loss)}, 한도 {usd(cap)}).\n"
                f"신규 매수를 멈췄습니다. 손절 매도는 계속합니다. 확인 후 /resume (PIN)")
    if not deps.runtime().mode.paused:
        set_paused(deps, True, LOSS_REASON)
    if not alerted:
        try:
            deps.notifier.send(text)
        except Exception as e:  # retried on the next call; the pause already holds
            log.warning(redact(f"daily loss alert failed: {type(e).__name__}: {e}"))
        else:
            with deps.session_factory() as s:
                set_kv(s, LOSS_ALERT_KEY, session_date)
                s.commit()
    return True
