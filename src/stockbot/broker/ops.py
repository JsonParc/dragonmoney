"""Operator tools for the KIS broker, used from Telegram, the web API and the command line:

- /kischeck and --kis-check: the read-only connection check (token, balance, cash, quote)
- kis_status_lines: the live-trading block of /status (switch, mode, last check, gate, hard limits)
- roundtrip (--kis-roundtrip): buy 1 share, wait for the fill, sell exactly the filled quantity
- /orders, /resolve, /resetloss: manual cleanup of what the bot cannot resolve on its own

Nothing here bypasses the live double lock: a live round trip goes through the SwitchingBroker (gate, lease,
hard limits, pre-send checks, idempotency), and /resolve and /resetloss only change the bot's own records
(they never send anything to KIS).
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal

from sqlalchemy import select, update

from stockbot.broker.kis import _avg_of, odno_of, odt_of
from stockbot.broker.live_gate import (
    CHECK_KEY, DAY_START_KEY, LIVE_ENV, LOSS_ALERT_KEY, REPAUSE_NOTE_KEY, LiveGate, loss_session_date,
)
from stockbot.market_calendar import is_market_open
from stockbot.models import OrderRow
from stockbot.orders_store import aware_utc, naive_utc
from stockbot.risk.hard_limits import HardLimits, check_hard_limits, today_buy_usd, usd
from stockbot.risk.rules import OrderIntent
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

RESOLVE_BROKERS = (LIVE_ENV, "kis_mock")
RESOLVE_STATUSES = ("sending", "open", "cancelling", "unknown")
STATUS_KO = {"sending": "전송 중", "open": "미체결", "cancelling": "취소 중", "unknown": "결과 모름"}
MANUAL_CANCEL_NOTE = "수동 확인: 미체결/미접수 (사용자)"
POLL_S = 5                # round trip: seconds between fill checks
CANCEL_GRACE_S = 120      # round trip: how long to wait for a cancel to be confirmed after the timeout
RESOLVE_USAGE = "사용법: /resolve 번호 cancelled  또는  /resolve 번호 filled 수량 가격 (예: /resolve 12 filled 1 50.25)"


def _age(delta: timedelta) -> str:
    mins = max(int(delta.total_seconds() // 60), 0)
    days, rem = divmod(mins, 24 * 60)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days}일 {hours}시간"
    if hours:
        return f"{hours}시간 {mins}분"
    return f"{mins}분"


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


# ------------------------------------------------------------------ connection check
def run_check(broker, now: datetime):
    """broker.check(now), never raising: an unexpected error becomes a failed report (redacted)."""
    from stockbot.broker.kis import CheckReport

    try:
        rep = broker.check(now)
    except Exception as e:  # noqa: BLE001
        return CheckReport(ok=False, lines=[redact(f"{type(e).__name__}: {e}")], at=now)
    rep.lines = [redact(str(x)) for x in rep.lines]
    return rep


def kischeck_text(deps, now: datetime) -> str:
    """/kischeck (no PIN, read-only): check the live KIS connection; a pass is recorded for the live gate."""
    b = getattr(deps, "real_broker", None)
    if b is None:
        return ("KIS 실전 연결이 설정되지 않았습니다. 환경변수 STOCKBOT_KIS_LIVE_APP_KEY, "
                "STOCKBOT_KIS_LIVE_APP_SECRET, STOCKBOT_KIS_LIVE_ACCOUNT를 넣고 재시작하세요.")
    rep = run_check(b, now)
    head = f"✅ KIS 연결 점검 통과 ({b.name})" if rep.ok else f"❌ KIS 연결 점검 실패 ({b.name})"
    lines = [head] + [f"- {x}" for x in rep.lines]
    if rep.ok and b.name == LIVE_ENV:
        lines.append("실전 전환 조건 '24시간 안의 연결 테스트'를 채웠습니다.")
    return "\n".join(lines)


def kis_check(deps, env: Literal["mock", "live"], now: datetime, kis=None) -> tuple[bool, list[str]]:
    """--kis-check: the same check for the mock or the live account. A mock check never replaces a stored
    live pass (only a kis_live pass counts for the gate, so overwriting it would just close the gate)."""
    broker = kis if kis is not None else (getattr(deps, "real_broker", None) if env == "live"
                                          else _build_mock(deps))
    if broker is None:
        prefix = "STOCKBOT_KIS_LIVE" if env == "live" else "STOCKBOT_KIS_MOCK"
        return False, [f"KIS {env} 환경변수 미설정 ({prefix}_APP_KEY / _APP_SECRET / _ACCOUNT)"]
    with deps.session_factory() as s:
        old = get_kv(s, CHECK_KEY)
    rep = run_check(broker, now)
    if rep.ok and broker.name != LIVE_ENV and isinstance(old, dict) and old.get("env") == LIVE_ENV:
        with deps.session_factory() as s:
            set_kv(s, CHECK_KEY, old)
            s.commit()
    return rep.ok, [("✅ 통과" if rep.ok else "❌ 실패") + f" ({broker.name})"] + rep.lines


def _build_mock(deps):
    from stockbot.app_factory import build_mock_broker

    return build_mock_broker(deps.settings, deps.session_factory, deps.notifier)


# ------------------------------------------------------------------ /status
def _check_line(deps, now: datetime) -> str:
    try:
        with deps.session_factory() as s:
            rec = get_kv(s, CHECK_KEY)
    except Exception:  # noqa: BLE001
        return "연결 테스트: 기록을 읽지 못함"
    if not isinstance(rec, dict) or not isinstance(rec.get("at"), str):
        return "연결 테스트: 기록 없음 (/kischeck)"
    try:
        at = _aware(datetime.fromisoformat(rec["at"]))
    except ValueError:
        return "연결 테스트: 기록을 읽지 못함"
    env = "실전" if rec.get("env") == LIVE_ENV else f"모의({rec.get('env')})"
    return f"연결 테스트: {env} 통과, {_age(_aware(now) - at)} 전"


def kis_status_lines(deps, now: datetime) -> list[str]:
    """Live-trading lines for /status: env switch, mode, live broker, last check age, gate reasons (for a
    buy), hard limits. Never raises."""
    s = deps.settings
    try:
        mode = "실전" if deps.runtime().mode.broker == "real" else "모의"
    except Exception:  # noqa: BLE001
        mode = "읽기 실패"
    switch = "켜짐" if getattr(s, "live_trading_enabled", False) is True else "꺼짐"
    broker = "설정됨" if getattr(deps, "real_broker", None) is not None else "미설정 (STOCKBOT_KIS_LIVE_* 필요)"
    lines = [f"실전(KIS): 스위치 {switch} · 모드 {mode} · 실전 브로커 {broker}", _check_line(deps, now)]
    gate = getattr(deps, "live_gate", None) or LiveGate(s, deps.session_factory, deps.runtime, lambda: now)
    try:
        reasons = gate.reasons(now, side="buy")
    except Exception as e:  # noqa: BLE001
        reasons = [redact(f"잠금 점검 실패: {type(e).__name__}: {e}")]
    block = getattr(getattr(deps, "broker", None), "transient_block", None)
    if callable(block):
        try:
            b = block()
        except Exception:  # noqa: BLE001 - never raises
            b = None
        if b:
            reasons.append(b)
    lines.append("실전 주문 잠금: 열림" if not reasons else "실전 주문 잠금: 닫힘 — " + "; ".join(reasons))
    lim = HardLimits.from_settings(s)
    if lim.complete:
        lines.append(f"하드 리밋: 주문 {usd(lim.max_order_usd)} · 하루 매수 {usd(lim.max_daily_buy_usd)} · "
                     f"하루 손실 {usd(lim.max_daily_loss_usd)}")
    else:
        lines.append("하드 리밋 미설정: " + ", ".join(lim.missing()))
    return lines


# ------------------------------------------------------------------ round trip
class RoundtripLines(list):
    """The report lines; .ok is True only when the buy filled and exactly the filled shares were sold."""

    ok: bool = False


def _row(deps, key: str) -> OrderRow | None:
    with deps.session_factory() as s:
        return s.execute(select(OrderRow).where(OrderRow.idempotency_key == key)).scalar_one_or_none()


def _drop_staged(deps, oid: int) -> None:
    """A deferred round-trip order must never be picked up later by the bot's executor."""
    with deps.session_factory() as s:
        s.execute(update(OrderRow).where(OrderRow.id == oid, OrderRow.status == "staged")
                  .values(status="cancelled", message="왕복 테스트 중단 (보류된 주문은 보내지 않음)"))
        s.commit()


def _leg(deps, intent: OrderIntent, place, process, now_fn, wait_fn, timeout_s: int, label: str,
         out: RoundtripLines) -> OrderRow | None:
    """Send one leg and wait for its outcome. The order carries expires_at = send time + timeout, so the
    broker's own sync cancels the unfilled rest after the timeout; then the cancel is awaited for a while."""
    res = place(intent, now_fn())
    row = _row(deps, intent.idempotency_key)
    if row is None:
        out.append(f"{label}: 주문 기록 없음 ({res.status} {redact(res.message or '')})")
        return None
    if row.status in ("staged", "executing"):
        _drop_staged(deps, row.id)
        out.append(f"{label} 보류되어 취소: {redact(res.message or row.message or '')}")
        return _row(deps, intent.idempotency_key)
    if row.status == "rejected":
        out.append(f"{label} 거절: {redact(row.message or res.message or '')}")
        return row
    deadline = _aware(now_fn()) + timedelta(seconds=timeout_s + CANCEL_GRACE_S)
    while row.status not in ("filled", "expired", "rejected", "cancelled") and _aware(now_fn()) < deadline:
        wait_fn(POLL_S)
        try:
            process(now_fn())
        except Exception as e:  # noqa: BLE001 - keep waiting; the deadline bounds the loop
            out.append(redact(f"체결 조회 실패: {type(e).__name__}: {e}"))
        row = _row(deps, intent.idempotency_key)
    fill = row.fill_qty or 0
    if row.status == "filled":
        out.append(f"{label} 체결: {fill}주 @ ${row.fill_price:,.2f}")
    elif row.status == "expired":
        out.append(f"{label}: 시간 안에 다 체결되지 않아 나머지를 취소했습니다 (체결 {fill}/{row.qty}주)")
    elif row.status in ("rejected", "cancelled"):
        out.append(f"{label} {row.status}: {redact(row.message or '')}")
    else:
        out.append(f"⚠️ {label} 결과 미확정 (주문 #{row.id}, 상태 {row.status}) — 앱에서 확인 후 "
                   f"/orders, /resolve (PIN)로 정리하세요")
    return row


def roundtrip(deps, ticker: str, env: Literal["mock", "live"], now_fn: Callable[[], datetime],
              wait_fn: Callable[[float], None], timeout_s: int = 600, *, kis=None) -> RoundtripLines:
    """Buy 1 share with a marketable limit, wait for the fill, then sell exactly the filled quantity.

    mock: the mock KisBroker directly (built from STOCKBOT_KIS_MOCK_*, or `kis`), every order checked against
          the env hard limits right before it is sent (incomplete limits refuse the whole test).
    live: deps.broker (the SwitchingBroker) exactly like the bot: the account is synced first and the live
          gate must be open, else the reasons are returned and nothing is sent.
    A leg that is not filled in timeout_s is cancelled; a buy with 0 filled shares is never followed by a sell.
    """
    out = RoundtripLines()
    ticker = (ticker or "").strip().upper()
    if env not in ("mock", "live") or not ticker:
        out.append("사용법: --kis-roundtrip TICKER --kis-env mock|live")
        return out
    now = now_fn()
    if not is_market_open(now):
        out.append("미국 정규장이 열려 있을 때만 왕복 테스트를 할 수 있습니다 (지금은 장이 닫혀 있음).")
        return out
    if env == "mock":
        limits = HardLimits.from_settings(deps.settings)
        if not limits.complete:
            out.append("하드 리밋 환경변수 미설정: " + ", ".join(limits.missing()))
            return out
        broker = kis if kis is not None else _build_mock(deps)
        if broker is None:
            out.append("모의 KIS 환경변수 미설정 (STOCKBOT_KIS_MOCK_APP_KEY / _APP_SECRET / _ACCOUNT)")
            return out

        def check(intent: OrderIntent, price: float):
            total = today_buy_usd(deps.session_factory, broker.name, loss_session_date(now_fn()))
            why = check_hard_limits(limits, intent, price, total)
            return ("HARD_LIMIT", why) if why else None

        def place(intent, t):
            return broker.place(intent, t, pre_send_check=check)

        process, name = broker.process_open_orders, broker.name
    else:
        sw = deps.broker
        if getattr(sw, "live", None) is None or not callable(getattr(sw, "ensure_synced", None)):
            out.append("실전 브로커가 설정되지 않았습니다 (STOCKBOT_KIS_LIVE_* 환경변수)")
            return out
        if sw.is_real():
            sw.ensure_synced(now)  # this process must sync the account like the bot does
        reasons = sw.gate.reasons(now_fn(), side="buy")
        if reasons:
            out.append("실전 주문 잠금이 닫혀 있어 왕복 테스트를 하지 않습니다:")
            out.extend(f"- {r}" for r in reasons)
            return out
        place, process, name = sw.place, sw.process_open_orders, sw.live.name
    stamp = _aware(now).isoformat()
    out.append(f"{name} 왕복 테스트: {ticker} 1주 매수 → 체결 확인 → 체결된 수량만 매도")
    buy = OrderIntent(ticker=ticker, side="buy", qty=1, kind="new_buy", reason="KIS 왕복 테스트 (1주)",
                      idempotency_key=f"roundtrip:{name}:{ticker}:{stamp}:buy",
                      expires_at=_aware(now_fn()) + timedelta(seconds=timeout_s))
    b = _leg(deps, buy, place, process, now_fn, wait_fn, timeout_s, "매수", out)
    filled = (b.fill_qty or 0) if b is not None and b.status in ("filled", "expired") else 0
    if b is None or b.status not in ("filled", "expired"):
        out.append("매수 결과가 확정되지 않아 매도하지 않습니다.")
        return out
    if filled <= 0:
        out.append("체결된 수량이 0주라 매도하지 않습니다.")
        return out
    sell = OrderIntent(ticker=ticker, side="sell", qty=filled, kind="sell", reason="KIS 왕복 테스트 (체결분 매도)",
                       idempotency_key=f"roundtrip:{name}:{ticker}:{stamp}:sell",
                       expires_at=_aware(now_fn()) + timedelta(seconds=timeout_s))
    s = _leg(deps, sell, place, process, now_fn, wait_fn, timeout_s, "매도", out)
    if s is not None and s.status == "filled" and (s.fill_qty or 0) == filled:
        if b.fill_price is not None and s.fill_price is not None:
            out.append(f"왕복 손익(수수료 제외): ${(s.fill_price - b.fill_price) * filled:+,.2f}")
        out.append("✅ 왕복 테스트 성공")
        out.ok = True
    else:
        out.append(f"⚠️ 매도가 끝나지 않았습니다. 앱에서 {ticker} 보유를 확인하세요.")
    return out


# ------------------------------------------------------------------ /orders and /resolve
def unresolved_orders_text(deps, now: datetime) -> str:
    """/orders (no PIN): KIS orders in sending/open/cancelling/unknown, with what /resolve needs."""
    with deps.session_factory() as s:
        rows = s.execute(select(OrderRow).where(OrderRow.broker.in_(RESOLVE_BROKERS),
                                                OrderRow.status.in_(RESOLVE_STATUSES))
                         .order_by(OrderRow.id)).scalars().all()
    if not rows:
        return "처리 안 된 KIS 주문이 없습니다."
    lines = [f"처리 안 된 KIS 주문 {len(rows)}건"]
    for r in rows:
        side = "매수" if r.side == "buy" else "매도"
        parts = [f"#{r.id} {r.ticker} {side} {r.qty}주"]
        if r.limit_price is not None:
            parts.append(f"지정가 ${r.limit_price:,.2f}")
        parts.append(f"{r.status}({STATUS_KO.get(r.status, r.status)})")
        if r.broker != LIVE_ENV:
            parts.append(r.broker)
        o, d = odno_of(r), odt_of(r)
        if o:
            parts.append(f"주문번호 {o}" + (f" ({d})" if d else ""))
        if r.fill_qty:
            parts.append(f"체결 {r.fill_qty}주")
        created = aware_utc(r.created_at)
        if created is not None:
            parts.append(f"{_age(_aware(now) - created)} 전")
        msg = r.message or ""
        if msg and not msg.startswith(("ODNO=", "SENT=")):
            parts.append(redact(msg)[:80])
        lines.append(" · ".join(parts))
    lines.append("KIS 앱에서 확인한 뒤 정리: /resolve 번호 cancelled (체결 안 됨) 또는 "
                 "/resolve 번호 filled 수량 가격 (PIN)")
    return "\n".join(lines)


def parse_resolve_args(arg: str) -> tuple[int, str, int | None, float | None] | None:
    """'12 cancelled' or '12 filled 1 50.25' -> (id, action, qty, price); None when malformed."""
    parts = (arg or "").split()
    if len(parts) < 2 or not parts[0].lstrip("#").isdigit():
        return None
    oid, action = int(parts[0].lstrip("#")), parts[1].lower()
    if action == "cancelled" and len(parts) == 2:
        return oid, action, None, None
    if action == "filled" and len(parts) == 4:
        try:
            qty, price = int(parts[2]), float(parts[3].replace("$", "").replace(",", ""))
        except ValueError:
            return None
        return oid, action, qty, price
    return None


def resolvable_problem(row: OrderRow | None, oid: int) -> str | None:
    if row is None:
        return f"주문 #{oid}이(가) 없습니다."
    if row.broker not in RESOLVE_BROKERS:
        return f"주문 #{oid}은(는) KIS 주문이 아니라 정리할 수 없습니다 (브로커: {row.broker or '없음'})."
    if row.status not in RESOLVE_STATUSES:
        return f"주문 #{oid}은(는) 상태가 '{row.status}'라 정리할 대상이 아닙니다 (대상: {', '.join(RESOLVE_STATUSES)})."
    return None


def check_resolvable(deps, oid: int) -> str | None:
    with deps.session_factory() as s:
        return resolvable_problem(s.get(OrderRow, oid), oid)


def _keep_fields(message: str | None, note: str) -> str:
    """Keep the KIS bookkeeping (ODNO/ODT/AVG/SENT): the account sync uses the order number to recognise this
    order as the bot's own, and the daily buy total uses the send time."""
    msg = message or ""
    if msg.startswith(("ODNO=", "SENT=")):
        return f"{msg};MANUAL={note}"
    return note


def resolve_order(deps, oid: int, action: str, now: datetime, qty: int | None = None,
                  price: float | None = None) -> tuple[bool, str]:
    """Record what the user saw in the KIS app for an order the bot cannot resolve. Telegram /resolve and the
    web API both call this. It only changes the order row: nothing is ever sent to KIS.

    cancelled: the order did not execute -> 'rejected' (0 filled); refused when a fill is already recorded.
    filled qty price: 0 < qty <= order qty (and >= a fill already recorded), price > 0 -> 'filled' when qty
    equals the order qty, else 'expired' (partly filled, rest gone)."""
    if action not in ("cancelled", "filled"):
        return False, RESOLVE_USAGE
    if action == "filled":
        if not isinstance(qty, int) or isinstance(qty, bool):
            return False, "수량은 정수여야 합니다. " + RESOLVE_USAGE
        if not isinstance(price, (int, float)) or isinstance(price, bool) or not math.isfinite(price) or price <= 0:
            return False, f"가격이 잘못됐습니다: {price!r} (0보다 커야 함)"
    lock = getattr(getattr(deps, "real_broker", None), "_order_lock", None)  # never race the order sync
    with (lock if lock is not None else contextlib.nullcontext()):
        with deps.session_factory() as s:
            r = s.get(OrderRow, oid)
            problem = resolvable_problem(r, oid)
            if problem:
                return False, problem
            had = r.fill_qty or 0
            if action == "cancelled":
                if had > 0:
                    return False, (f"주문 #{oid}은(는) 이미 {had}주 체결 기록이 있어 '미체결'로 정리할 수 없습니다. "
                                   f"/resolve {oid} filled 수량 가격 을 쓰세요.")
                values = dict(status="rejected", fill_qty=0, fill_price=None, filled_at=None, realized_pnl=None,
                              guard_code="MANUAL", message=_keep_fields(r.message, MANUAL_CANCEL_NOTE))
                done = f"주문 #{oid} {r.ticker} {r.qty}주: 미체결/미접수로 정리했습니다 (KIS에는 아무것도 보내지 않음)."
            else:
                if not 0 < qty <= r.qty:
                    return False, f"수량이 잘못됐습니다: {qty}주 (1 ~ 주문 수량 {r.qty}주)"
                if qty < had:
                    return False, f"수량이 이미 기록된 체결 {had}주보다 적습니다: {qty}주"
                note = f"수동 확인: 체결 {qty}/{r.qty}주 @ ${float(price):g} (사용자)"
                avg = _avg_of(r.message)
                values = dict(status="filled" if qty == r.qty else "expired", fill_qty=qty, fill_price=float(price),
                              commission=0.0, filled_at=naive_utc(now), guard_code="MANUAL",
                              realized_pnl=(float(price) - avg) * qty if r.side == "sell" and avg is not None else None,
                              message=_keep_fields(r.message, note))
                done = (f"주문 #{oid} {r.ticker} {'매수' if r.side == 'buy' else '매도'}: {qty}/{r.qty}주 @ ${price:,.2f} "
                        f"체결로 정리했습니다 ({values['status']}, KIS에는 아무것도 보내지 않음).")
            old = r.status
            moved = s.execute(update(OrderRow).where(OrderRow.id == oid, OrderRow.status == old).values(**values))
            s.commit()
            if moved.rowcount != 1:
                return False, f"주문 #{oid}이(가) 방금 다른 처리로 바뀌었습니다. /orders 로 다시 확인하세요."
    log.warning(redact(f"order #{oid} resolved manually by the user: {old} -> {values['status']} "
                       f"({action} qty={qty} price={price})"))
    return True, "🧹 " + done


# ------------------------------------------------------------------ /resetpeak
def reset_peak(deps, now: datetime) -> str:
    """/resetpeak (PIN): fix the drawdown breaker's high-water mark at the level verified right now (final review
    I1, Codex §7.8). Real mode: budget + the bot's ledger P&L; paper: paper equity. Unlike /resetloss (which only
    repairs a broken record) this deliberately lowers a genuine loss reference, so it is PIN-gated, refused when
    the level is unreadable or not positive, and logged. Does not unpause and changes no order."""
    from stockbot.pipeline.context import PriceMarket, priced_positions
    from stockbot.telegram.commands import last_session

    fn = getattr(deps.broker, "reset_peak", None)
    if not callable(fn):
        return "이 브로커는 고점 기록을 초기화할 수 없습니다."
    try:
        pos = priced_positions(deps, PriceMarket(deps.prices, last_session(now)))
        old, new = fn(pos, deps.runtime().budget_usd)
    except Exception as e:  # noqa: BLE001 - nothing changed
        log.warning(redact(f"/resetpeak refused: {type(e).__name__}: {e}"))
        return redact(f"고점 기준을 초기화하지 않았습니다: {e}\n"
                      "실전 차단기는 그대로 신규 매수를 막습니다. 봇 체결 기록(/orders)과 투입금 한도를 확인하세요.")
    log.warning(redact(f"drawdown peak re-based by the user (/resetpeak): {old!r} -> {new!r}"))
    lines = [f"고점 대비 손실 기준(고점)을 {usd(old)} → {usd(new)} (지금 금액)으로 바꿨습니다.",
             "실전 모드는 계좌 현금이 아니라 봇 자신의 돈(투입금 한도 + 봇 체결 기록의 손익, KIS 현재가) 기준입니다. "
             "지금부터 다시 -20% 손실이 나면 또 멈춥니다."]
    lines.append(_lift_breaker_pause(deps))
    return "\n".join(lines)


def _lift_breaker_pause(deps) -> str:
    """After a /resetpeak (already PIN-checked): a pause whose ONLY reason is the drawdown breaker is lifted too,
    so one command does the job. Any other or additional reason, or an emergency stop, keeps it (/resume)."""
    from stockbot.config import trading_halted
    from stockbot.telegram.commands import set_paused

    try:
        m = deps.runtime().mode
        reason = m.pause_reason or ""
        if not m.paused:
            return "신규 매수 일시정지는 걸려 있지 않습니다."
        if trading_halted(m) or not reason.startswith("서킷브레이커") or ";" in reason:
            return f"일시정지는 그대로입니다 ({reason or '사유 없음'}). 확인 후 /resume (PIN)"
        set_paused(deps, False)
    except Exception as e:  # noqa: BLE001 - the new peak is stored; only the pause stays
        log.warning(redact(f"/resetpeak: pause not lifted: {type(e).__name__}: {e}"))
        return "일시정지를 풀지 못했습니다. /resume (PIN)"
    log.warning("drawdown-breaker pause lifted by /resetpeak")
    return "서킷브레이커로 멈췄던 신규 매수를 다시 허용합니다 (/resume 불필요)."


# ------------------------------------------------------------------ /resetloss
LOSS_KEYS = {DAY_START_KEY: "하루 손실 기준값", LOSS_ALERT_KEY: "손실 알림 기록", REPAUSE_NOTE_KEY: "재정지 알림 기록"}


def _baseline_state(rec, session_date: str) -> tuple[str, float | None]:
    """('current', equity) for a readable record of this session, ('other', None) for a readable record of
    another session, ('missing', None) when there is none, ('unreadable', None) otherwise."""
    if rec is None:
        return "missing", None
    if not isinstance(rec, dict) or not isinstance(rec.get("date"), str):
        return "unreadable", None
    try:
        date.fromisoformat(rec["date"])
    except ValueError:
        return "unreadable", None
    eq = rec.get("equity")
    if not (isinstance(eq, (int, float)) and not isinstance(eq, bool) and math.isfinite(eq)):
        return "unreadable", None
    return ("current", float(eq)) if rec["date"] == session_date else ("other", None)


def _refuse_reset(deps, start: float) -> str:
    cap = HardLimits.from_settings(deps.settings).max_daily_loss_usd
    lines = ["하루 손실 한도는 텔레그램으로 풀 수 없습니다. 다음 장에 초기화됩니다.",
             f"오늘 기준 평가금액 {usd(start)}" + (f" · 한도 {usd(cap)}" if isinstance(cap, (int, float)) else "")]
    try:
        equity = deps.real_broker.equity()
        lines.append(f"현재 {usd(equity)} → 손실 {usd(max(start - equity, 0.0))}")
    except Exception as e:  # noqa: BLE001 - the refusal stands; only the current number is missing
        lines.append(redact(f"현재 평가금액을 읽지 못함: {type(e).__name__}"))
    lines.append("한도를 바꾸려면 Render 환경변수 STOCKBOT_LIVE_MAX_DAILY_LOSS_USD (서비스 재시작).")
    return "\n".join(lines)


def reset_loss(deps, now: datetime) -> str:
    """/resetloss (PIN): only for an UNREADABLE (stuck) daily-loss baseline or one left from another session —
    then the baseline and its alert markers are dropped so the next check re-baselines. A readable baseline of
    the current session is the env-only daily loss limit working and is never cleared from Telegram (otherwise
    /resetloss + /resume would re-baseline at the lowered equity and lift the cap). Does not unpause."""
    with deps.session_factory() as s:
        rec = get_kv(s, DAY_START_KEY)
    state, start = _baseline_state(rec, loss_session_date(now).isoformat())
    if state == "current":
        log.warning("daily loss reset refused: the current session's baseline is readable")
        return _refuse_reset(deps, start)
    with deps.session_factory() as s:
        old = {k: get_kv(s, k) for k in LOSS_KEYS}
        if get_kv(s, DAY_START_KEY) != rec:  # changed meanwhile (e.g. a sync re-baselined): decide again
            return "하루 손실 기록이 방금 바뀌었습니다. 다시 /resetloss 하세요."
        for k, v in old.items():
            if v is not None:
                set_kv(s, k, None)
        s.commit()
    cleared = [(k, v) for k, v in old.items() if v is not None]
    if not cleared:
        return "지울 하루 손실 기록이 없습니다 (기준값·알림 기록 모두 비어 있음)."
    lines = ["하루 손실 기록을 지웠습니다:"]
    lines += [f"- {LOSS_KEYS[k]} ({k}): {json.dumps(v, ensure_ascii=False)[:200]}" for k, v in cleared]
    lines.append("다음 점검(계좌 동기화 또는 다음 실전 매수 직전) 때 그 시점 평가금액을 새 기준으로 잡습니다.")
    lines.append("일시정지는 그대로입니다. 확인 후 /resume (PIN)")
    log.warning(redact(f"daily loss records cleared by the user at {_aware(now).isoformat()}: "
                       + ", ".join(k for k, _ in cleared)))
    return "\n".join(lines)
