"""Telegram notices for forced stop-loss sells (live and paper): when one is decided (staged), and when it
ends (filled, partly filled, rejected, expired). Every text goes through the secret filter."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from stockbot.config import trading_halted
from stockbot.models import OrderRow
from stockbot.orders_store import naive_utc
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

NOTIFIED_KEY = "stop_loss_notified"  # order ids whose final notice was delivered
NOTIFIED_KEEP = 500
OUTBOX_KEY = "stop_loss_outbox"      # decision notices whose send failed, retried on the next run
OUTBOX_KEEP = 50
LOOKBACK = timedelta(days=3)         # older rows are never announced
FIRST_RUN_QUIET = timedelta(hours=1)  # first run ever: rows created before this are recorded, not announced
FINAL_STATUSES = ("filled", "expired", "rejected", "cancelled")
LIVE_BROKERS = ("kis_live",)


def _usd(x: float) -> str:
    return f"${x:,.2f}"


def _signed_usd(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _env_ko(broker: str | None, cfg=None) -> str:
    if broker:
        return "실전" if broker in LIVE_BROKERS else "모의"
    return "실전" if cfg is not None and cfg.mode.broker == "real" else "모의"


def _send(deps, text: str) -> bool:
    """True only when delivered. A notifier signals failure by returning False (TelegramNotifier) or raising;
    a notifier that returns nothing (console, tests) cannot fail silently and counts as delivered.
    Never raises: a notice must never break the trading cycle or the order."""
    try:
        res = deps.notifier.send(redact(text))
    except Exception as e:  # noqa: BLE001
        log.warning(redact(f"stop-loss notice failed: {type(e).__name__}: {e}"))
        return False
    if res is False:
        log.warning("stop-loss notice not delivered; kept for the next run")
        return False
    return True


def _outbox_add(deps, text: str) -> None:
    """Keep an undelivered decision notice (its numbers are from the moment of the decision) for a retry."""
    try:
        with deps.session_factory() as s:
            box = get_kv(s, OUTBOX_KEY)
            box = [x for x in box if isinstance(x, str)] if isinstance(box, list) else []
            box.append(redact(text))
            set_kv(s, OUTBOX_KEY, box[-OUTBOX_KEEP:])
            s.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(redact(f"stop-loss notice outbox write failed: {type(e).__name__}: {e}"))


def _outbox_flush(deps) -> int:
    with deps.session_factory() as s:
        box = get_kv(s, OUTBOX_KEY)
    box = [x for x in box if isinstance(x, str)] if isinstance(box, list) else []
    if not box:
        return 0
    left = [t for t in box if not _send(deps, t)]
    with deps.session_factory() as s:
        cur = get_kv(s, OUTBOX_KEY)
        cur = [x for x in cur if isinstance(x, str)] if isinstance(cur, list) else []
        added = cur[len(box):] if cur[:len(box)] == box else []  # notices queued meanwhile stay queued
        set_kv(s, OUTBOX_KEY, (left + added)[-OUTBOX_KEEP:])
        s.commit()
    return len(box) - len(left)


def notify_stop_loss_decided(deps, staged_ids: list[int], pf, cfg) -> None:
    """One message per forced stop-loss row that was just staged (a re-run stages nothing new: no repeat).
    Uses the stop-loss threshold in force now (cfg.risk.stop_loss_pct)."""
    if not staged_ids:
        return
    with deps.session_factory() as s:
        rows = s.execute(select(OrderRow).where(OrderRow.id.in_(staged_ids), OrderRow.kind == "stop_loss")
                         .order_by(OrderRow.id)).scalars().all()
    for r in rows:
        lines = [f"🛑 강제 손절 결정 ({_env_ko(r.broker, cfg)})", f"{r.ticker} {r.qty}주 매도 예정"]
        p = pf.positions.get(r.ticker)
        if p is not None:
            lines.append(f"평단 {_usd(p.avg_price)} → 현재 {_usd(p.last_price)} ({p.pnl_pct:+.1%})")
        lines.append(f"기준: 손실 {cfg.risk.stop_loss_pct:.0%} 이하이면 강제 손절")
        if trading_halted(cfg):
            lines.append("긴급 정지 중이지만 손절은 계속됩니다")
        text = "\n".join(lines)
        if not _send(deps, text):
            _outbox_add(deps, text)


def _reason(r: OrderRow) -> str:
    """The row's own explanation; KIS bookkeeping fields (ODNO=..., SENT=...) are not a reason."""
    msg = r.message or ""
    if msg.startswith(("ODNO=", "SENT=")):
        manual = [p.partition("=")[2] for p in msg.split(";") if p.startswith("MANUAL=")]
        msg = manual[0] if manual else ""
    return (msg or r.guard_code or "알 수 없음")[:300]


def _final_text(r: OrderRow, cfg) -> str:
    env = _env_ko(r.broker, cfg)
    fill = r.fill_qty or 0
    if r.status == "filled":
        lines = [f"🛑 강제 손절 체결 ({env})", f"{r.ticker} {fill}주 @ {_usd(r.fill_price or 0.0)}"]
        if r.realized_pnl is not None:
            lines.append(f"실현 손익 {_signed_usd(r.realized_pnl)}")
        return "\n".join(lines)
    if fill > 0:
        price = f" @ {_usd(r.fill_price)}" if r.fill_price is not None else ""
        lines = [f"⚠️ 강제 손절 일부 체결 ({env})", f"{r.ticker} {fill}/{r.qty}주{price}"]
        if r.realized_pnl is not None:
            lines.append(f"실현 손익 {_signed_usd(r.realized_pnl)}")
        lines.append(f"사유: {_reason(r) if _reason(r) != '알 수 없음' else '장 마감·만료로 나머지 미체결'}")
        lines.append("남은 수량은 다음 판단 때 다시 손절 대상이 됩니다")
        return "\n".join(lines)
    title = {"rejected": "강제 손절 거절", "expired": "강제 손절 미실행 (만료)",
             "cancelled": "강제 손절 취소됨"}.get(r.status, "강제 손절 미실행")
    return "\n".join([f"⚠️ {title} ({env})", f"{r.ticker} {r.qty}주", f"사유: {_reason(r)}"])


def notify_stop_loss_updates(deps, now: datetime) -> int:
    """Announce every forced stop-loss row (created in the last few days) that reached a final state and was
    not announced yet. Run after each step that may record fills (open, post-close, account sync).
    Undelivered decision notices are retried first. A notice counts as sent only after a confirmed send.
    Returns the number of notices sent."""
    try:
        cfg = deps.runtime()
    except Exception:
        cfg = None
    try:
        flushed = _outbox_flush(deps)
    except Exception as e:  # noqa: BLE001
        log.warning(redact(f"stop-loss notice retry failed: {type(e).__name__}: {e}"))
        flushed = 0
    since = naive_utc(now - LOOKBACK)
    with deps.session_factory() as s:
        raw = get_kv(s, NOTIFIED_KEY)
        done = [x for x in raw if isinstance(x, int)] if isinstance(raw, list) else []
        rows = s.execute(select(OrderRow).where(OrderRow.kind == "stop_loss", OrderRow.side == "sell",
                                                OrderRow.status.in_(FINAL_STATUSES), OrderRow.created_at >= since)
                         .order_by(OrderRow.id)).scalars().all()
    first_run = raw is None
    if first_run:  # first run after this feature was deployed: older outcomes are history, not news
        quiet_before = naive_utc(now - FIRST_RUN_QUIET)
        done += [r.id for r in rows if r.created_at is not None and r.created_at < quiet_before]
    seen, sent = set(done), 0
    for r in rows:
        if r.id in seen:
            continue
        if _send(deps, _final_text(r, cfg)):
            done.append(r.id)
            seen.add(r.id)
            sent += 1
    if sent or first_run:
        with deps.session_factory() as s:
            set_kv(s, NOTIFIED_KEY, done[-NOTIFIED_KEEP:])
            s.commit()
    return sent + flushed
