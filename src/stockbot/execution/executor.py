"""Stages order intents (with approval where needed) and sends ready ones to the broker."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import select, update

from stockbot.broker.base import Broker, OrderResult
from stockbot.config import ModeState, trading_halted
from stockbot.execution.approvals import ApprovalQueue
from stockbot.execution.routing import route
from stockbot.models import OrderRow
from stockbot.notify import Notifier
from stockbot.orders_store import intent_from_row, naive_utc, row_from_intent
from stockbot.risk.rules import OrderIntent, allowed_while_halted
from stockbot.settings_store import load_runtime

KIND_KO = {"new_buy": "신규 매수", "add": "추가 매수", "rebuy": "되사기", "switch_buy": "교체 매수",
           "sell": "매도", "trim": "일부 매도", "stop_loss": "손절", "switch_sell": "교체 매도"}


STAGE_TTL = timedelta(hours=7)  # staged orders stay valid through the session they were staged for


class StageReport(BaseModel):
    staged_ids: list[int] = []
    approval_ids: list[int] = []
    duplicates: int = 0


class Executor:
    def __init__(self, session_factory, broker: Broker, approvals: ApprovalQueue, notifier: Notifier,
                 buy_block_fn=None):
        self._sf = session_factory
        self.broker = broker
        self.approvals = approvals
        self.notifier = notifier
        self._lock = threading.Lock()
        # AI cost lock (C38): () -> reason or None, read fresh for every batch / order. A buy of any kind (new, add,
        # rebuy, switch) is not sent while it returns a reason; sells and stop-losses are not affected.
        self.buy_block_fn = buy_block_fn

    def _cost_block(self) -> str | None:
        if self.buy_block_fn is None:
            return None
        try:
            return self.buy_block_fn()
        except Exception:  # noqa: BLE001 - cannot tell: no buy (fail closed)
            return "AI 비용 기록을 읽을 수 없어 매수 보류"

    def stage(self, intents: list[OrderIntent], mode: ModeState, rebuy_auto: bool,
              approval_expires_at: datetime) -> StageReport:
        auto, need = route(intents, mode, rebuy_auto)
        rep = StageReport()
        pending_msgs: list[tuple[int, OrderIntent]] = []
        with self._sf() as s:
            for i, needs in [(x, False) for x in auto] + [(x, True) for x in need]:
                if s.execute(select(OrderRow.id).where(OrderRow.idempotency_key == i.idempotency_key)).first():
                    rep.duplicates += 1
                    continue
                row = row_from_intent(i, "staged", needs)
                row.stage_expires_at = naive_utc(approval_expires_at + STAGE_TTL)
                s.add(row)
                s.flush()
                rep.staged_ids.append(row.id)
                if needs:
                    pending_msgs.append((row.id, i))
            s.commit()
        for order_id, i in pending_msgs:
            aid = self.approvals.create(order_id, approval_expires_at)
            rep.approval_ids.append(aid)
            price = f" 지정가 ${i.limit_price:,.2f}" if i.limit_price else ""
            self.notifier.send(
                f"🟡 승인 요청 #{aid}: {i.ticker} {i.qty}주 {KIND_KO.get(i.kind, i.kind)}{price}\n근거: {i.reason}\n"
                f"오늘 장 시작 전까지 승인하지 않으면 실행되지 않습니다.",
                buttons=[("승인", f"approve:{aid}"), ("거절", f"reject:{aid}"), ("자세히", f"detail:{order_id}")])
        return rep

    def execute_ready(self, now: datetime, allow_buys: bool = True, halted: bool = False) -> list[OrderResult]:
        """halted (/stop): only forced stop-loss and /liquidate sells run; every other staged order is cancelled."""
        with self._lock:
            return self._execute_ready(now, allow_buys, halted)

    def _execute_ready(self, now: datetime, allow_buys: bool, halted: bool = False) -> list[OrderResult]:
        self.approvals.expire(now)
        status = self.approvals.status_by_order()
        with self._sf() as s:
            rows = s.execute(select(OrderRow).where(OrderRow.status == "staged")).scalars().all()
            ready, dead = [], []
            cost = self._cost_block() if any(r.side == "buy" for r in rows) else None
            for r in rows:
                if r.stage_expires_at is not None and naive_utc(now) > r.stage_expires_at:
                    # keep why it was held back (e.g. a live order waiting for the account sync)
                    why = f" — 마지막 보류 사유: {r.message}" if r.guard_code and r.message else ""
                    r.status, r.message = "expired", "실행 시간을 놓쳐 만료" + why
                elif halted and not allowed_while_halted(r):
                    r.status, r.message = "cancelled", ("긴급 정지 중이라 매수 취소" if r.side == "buy"
                                                        else "긴급 정지 중이라 매도 취소 (강제 손절만 실행)")
                elif r.side == "buy" and not allow_buys:
                    r.status, r.message = "cancelled", "정지 중이라 매수 취소"
                elif r.side == "buy" and cost:
                    r.status, r.message, r.guard_code = "cancelled", f"{cost} — 매수 취소", "COST_LOCK"
                elif not r.needs_approval or status.get(r.id) == "approved":
                    ready.append(r)
                elif status.get(r.id) in ("expired", "rejected"):
                    dead.append(r)
            for r in dead:
                r.status, r.message = "expired" if status.get(r.id) == "expired" else "rejected", "미승인"
            s.commit()
            intents = [intent_from_row(r) for r in sorted(ready, key=lambda r: (r.side != "sell", r.id))]
        return self._send_each(intents, now)

    def execute_now(self, intents: list[OrderIntent], now: datetime) -> list[OrderResult]:
        with self._lock:
            return self._execute_now(intents, now)

    def _execute_now(self, intents: list[OrderIntent], now: datetime) -> list[OrderResult]:
        self.stage(intents, ModeState(automation="auto"), True, now)
        keys = {i.idempotency_key for i in intents}
        with self._sf() as s:
            rows = s.execute(select(OrderRow).where(OrderRow.status == "staged",
                                                    OrderRow.idempotency_key.in_(keys))).scalars().all()
            ordered = [intent_from_row(r) for r in sorted(rows, key=lambda r: (r.side != "sell", r.id))]
        return self._send_each(ordered, now)

    # ------------------------------------------------------------ /stop, re-checked for every order
    def _halted_now(self) -> bool:
        """The persisted /stop flag, read fresh (a /stop may arrive while a batch is being sent).
        Unreadable counts as halted (fail closed)."""
        try:
            with self._sf() as s:
                return trading_halted(load_runtime(s))
        except Exception:  # noqa: BLE001
            return True

    def _send_each(self, intents: list[OrderIntent], now: datetime) -> list[OrderResult]:
        out = []
        for i in intents:
            if not allowed_while_halted(i) and self._halted_now():
                out.append(self._hold_for_halt(i))
                continue
            if i.side == "buy":
                cost = self._cost_block()
                if cost:
                    out.append(self._hold_for_halt(i, f"{cost} — 매수 취소", "COST_LOCK"))
                    continue
            out.append(self.broker.place(i, now))
        return out

    def _hold_for_halt(self, intent: OrderIntent, msg: str | None = None, guard: str = "HALTED") -> OrderResult:
        """Never sent: the staged row is cancelled (compare-and-set; a row that already moved on is left alone)."""
        if msg is None:
            msg = "긴급 정지 중이라 매수 취소" if intent.side == "buy" else "긴급 정지 중이라 매도 취소 (강제 손절만 실행)"
        with self._sf() as s:
            s.execute(update(OrderRow).where(OrderRow.idempotency_key == intent.idempotency_key,
                                             OrderRow.status == "staged")
                      .values(status="cancelled", message=msg, guard_code=guard))
            s.commit()
            row = s.execute(select(OrderRow).where(OrderRow.idempotency_key == intent.idempotency_key)).scalar_one()
            status = row.status if row.status in ("filled", "open", "rejected", "expired", "cancelled") else "deferred"
            return OrderResult(status=status, fill_price=row.fill_price, fill_qty=row.fill_qty or 0, order_id=row.id,
                               ticker=row.ticker, side=row.side, message=row.message or "", guard=row.guard_code)
