"""/redebate (C45): run the latest closed session's post-close again when EVERY debate of it came back empty.
C49: "empty" = no quorum (no direction and no deadlock), e.g. one seat answered while the rest hit free-tier limits.

Example: the post-close ran while AI calls were blocked (free provider not verified yet), so no seat answered and
nothing was decided. Before the next open the same prices and news are still the latest, so the debates can run
again. Only then, and only with nothing left to undo:
- the session has closed (post-close time) and the next session has not opened;
- its post-close finished (otherwise the automatic retries are still running) and no debate had a valid answer;
- no order is waiting and no approval is open (a second run must never stage an order twice);
- not stopped (/stop: no AI call at all);
- the seat scores those empty debates changed (older code penalised every seat) can be undone exactly: every
  later score change of that seat belongs to the same empty debates.
The empty debates (and their opinions, grades, score events and markers) are removed, then the normal post-close
runs again (same screening, risk checks, staging and approvals).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy import delete, select

from stockbot.config import trading_halted
from stockbot.market_calendar import KST, is_trading_day, next_trading_day, trading_session
from stockbot.models import (DebateGradeRow, DebateRow, DecisionRow, OpinionRow, OrderRow, RuntimeSetting, ScoreEvent,
                             SeatScore)
from stockbot.pipeline.daily import PENDING_STATUSES, DailyCycle
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

DIRECTION_TEXT = {"buy_side": "매수 쪽", "sell_side": "매도 쪽", "hold": "관망"}


def latest_closed_session(now: datetime) -> date | None:
    """The newest session whose post-close time has passed (same rule as the scheduler's catch-up)."""
    today = now.astimezone(KST).date()
    for k in range(7):
        d = today - timedelta(days=k)
        if is_trading_day(d) and trading_session(d).close_kst + timedelta(minutes=30) <= now:
            return d
    return None


def weight_of(ema: float, cfg) -> float:
    """The weight update_weight() gives for an EMA (the same formula)."""
    return min(cfg.weight_max, max(cfg.weight_min, 1 + cfg.weight_k * ema))


def _undo_plan(s, ids: list[int]) -> tuple[dict[str, list[float]], str]:
    """Per seat, the deltas of the empty debates newest first, or a reason they cannot be undone exactly."""
    events = s.execute(select(ScoreEvent).where(ScoreEvent.debate_id.in_(ids)).order_by(ScoreEvent.id)).scalars().all()
    plan: dict[str, list[float]] = {}
    for seat in sorted({e.seat_id for e in events}):
        mine = [e for e in events if e.seat_id == seat]
        later = s.execute(select(ScoreEvent.id).where(ScoreEvent.seat_id == seat, ScoreEvent.id > mine[0].id,
                                                      ScoreEvent.id.not_in([e.id for e in mine]))).first()
        if later is not None:
            return {}, f"{seat} 좌석 점수가 그 뒤에 다시 바뀌어 빈 토론의 감점을 정확히 되돌릴 수 없습니다"
        per_debate: dict[int, float] = {}
        for e in mine:   # one update per (debate, seat) call: the deltas of one call were summed
            per_debate[e.debate_id] = per_debate.get(e.debate_id, 0.0) + e.delta
        order = list(dict.fromkeys(e.debate_id for e in mine))
        plan[seat] = [per_debate[did] for did in reversed(order)]
    return plan, ""


def redebate_check(deps, now: datetime) -> tuple[date | None, list[int], str]:
    """(session, empty debate ids, problem); problem is '' when /redebate may run now."""
    session = latest_closed_session(now)
    if session is None:
        return None, [], "다시 토론할 장 마감 기록이 없습니다."
    if now >= trading_session(next_trading_day(session)).open_kst:
        return session, [], "다음 장이 이미 시작되어 지난 장의 토론은 다시 하지 않습니다."
    if trading_halted(deps.runtime()):
        return session, [], "긴급 정지 중이라 AI 토론을 하지 않습니다. /resume (PIN) 후 다시 시도하세요."
    if not DailyCycle(deps).done("post_close", session):
        return session, [], f"{session} 장 마감 작업이 아직 끝나지 않았습니다 (자동 재시도 중). 끝난 뒤 다시 시도하세요."
    with deps.session_factory() as s:
        ids = list(s.execute(select(DebateRow.id).where(DebateRow.as_of == session, DebateRow.kind == "regular"))
                   .scalars())
        # C49: a debate counts as held once it reached a quorum: a direction, or a deadlock between full teams.
        # One or two seats answering while the rest hit a rate limit decides nothing (no order, no team vote).
        decided = s.execute(select(DebateRow.id).where(
            DebateRow.id.in_(ids), (DebateRow.direction.is_not(None)) | (DebateRow.deadlock.is_(True)))).first() \
            if ids else None
        if decided is not None:
            return session, ids, (f"{session} 장에는 이미 AI가 답한 토론(결론 남)이 있어 다시 하지 않습니다 "
                                  "(같은 날 결과를 두 번 매매·채점하지 않기 위해).")
        waiting = s.execute(select(OrderRow.id).where(OrderRow.status.in_(PENDING_STATUSES))).first()
        if waiting is not None or deps.approvals.pending(now):
            return session, ids, "처리되지 않은 주문이나 승인 요청이 있어 다시 토론하지 않습니다 (주문이 두 번 생기지 않게)."
        if ids:
            _, why = _undo_plan(s, ids)
            if why:
                return session, ids, why + "."
    return session, ids, ""


def _clear(deps, session: date, ids: list[int]) -> None:
    cfg = deps.scoreboard.cfg
    with deps.session_factory() as s:
        plan, why = _undo_plan(s, ids) if ids else ({}, "")
        if why:
            raise RuntimeError(why)
        for seat, deltas in plan.items():
            row = s.get(SeatScore, seat)
            if row is None:
                continue
            ema = row.ema
            for delta in deltas:   # update_weight: ema' = (1 - a) * ema + a * delta  ->  ema = (ema' - a*delta) / (1 - a)
                ema = (ema - cfg.weight_ema_alpha * delta) / (1 - cfg.weight_ema_alpha)
            row.n = max(0, row.n - len(deltas))
            if row.n == 0:
                s.delete(row)
            else:
                row.ema, row.weight = ema, weight_of(ema, cfg)
        if ids:
            for model in (OpinionRow, DecisionRow, DebateGradeRow, ScoreEvent):
                s.execute(delete(model).where(model.debate_id.in_(ids)))
            s.execute(delete(DebateRow).where(DebateRow.id.in_(ids)))
            s.execute(delete(RuntimeSetting).where(RuntimeSetting.key.in_([f"kv:debate_recorded:{i}" for i in ids])))
        set_kv(s, f"done:post_close:{session.isoformat()}", False)
        set_kv(s, f"post_close_attempt:{session}", {})
        s.commit()


def redebate(deps, now: datetime) -> str:
    """Checks, clears the empty debates and runs the post-close again. Returns the message for the user."""
    cycle = DailyCycle(deps)
    with cycle._post_lock:   # no scheduled post-close in between the check and the clearing
        session, ids, problem = redebate_check(deps, now)
        if problem:
            return problem
        _clear(deps, session, ids)
    log.warning(f"redebate {session}: {len(ids)} empty debates removed, post-close runs again")
    rep = cycle.post_close(session, now)
    with deps.session_factory() as s:
        rows = s.execute(select(DebateRow).where(DebateRow.id.in_(rep.debates)).order_by(DebateRow.id)).scalars().all()
        answered = {r.debate_id for r in s.execute(select(OpinionRow).where(
            OpinionRow.debate_id.in_(rep.debates), OpinionRow.valid.is_(True))).scalars()}
        done = bool(get_kv(s, f"done:post_close:{session.isoformat()}"))
    lines = [f"🔁 {session} 장 다시 토론: 토론 {len(rows)}건"
             + ("" if done else " (장 마감 작업이 끝나지 않음 — 자동 재시도)")]
    for r in rows:
        what = ("AI 응답 없음" if r.id not in answered else
                "결론 없음(교착)" if r.deadlock else DIRECTION_TEXT.get(r.direction or "", "AI 답 부족 (정족수 미달)"))
        lines.append(f"- {r.ticker}: {what}")
    if rep.staged:
        lines.append(f"주문 준비 {len(rep.staged)}건 (반자동이면 승인 요청을 확인하세요: /pending)")
    if rows and not answered:
        lines.append("⚠️ 이번에도 AI가 답하지 않았습니다. /cost 에서 무료 확인과 잠금을 확인하세요.")
    lines.extend(rep.notes)
    return "\n".join(lines)
