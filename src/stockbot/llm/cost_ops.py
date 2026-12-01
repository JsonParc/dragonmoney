"""Telegram cost commands (plan docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md §4.7, §9; C38).

/cost              the KRW sums against every limit, open/uncertain calls, locks, paid seats, verified free providers
/costlock          lock paid calls and new buys now (no PIN: it only reduces spending)
/costunlock manual|recovery   (PIN) lift one lock; recovery first puts lost spend back from the outside record
/costlimit daily|monthly|call|total <원>   (PIN) change one limit
/paidseat <seat> on|off   (PIN) let a seat fall back to paid providers after every free one failed
/freeverify <gemini|groq> <근거>|off   (PIN) count that provider as free for 90 days (evidence recorded)

Settings changes are compare-and-set on the runtime revision (re-applied on a conflict). Cost locks are separate
from the trading pause: /resume never lifts them.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import func, select

from stockbot.llm.budget import MANUAL, RECOVERY, LOCK_NAMES, won
from stockbot.models import LLMSpend
from stockbot.secrets_filter import redact

log = logging.getLogger(__name__)

LIMIT_FIELDS = {"daily": ("daily_cap_krw", "하루"), "하루": ("daily_cap_krw", "하루"),
                "monthly": ("monthly_cap_krw", "월"), "월": ("monthly_cap_krw", "월"),
                "call": ("per_call_cap_krw", "호출당"), "호출": ("per_call_cap_krw", "호출당"),
                "total": ("total_cap_krw", "누적"), "누적": ("total_cap_krw", "누적")}
LIMIT_MAX_KRW = 100_000_000
LIMIT_USAGE = "사용법: /costlimit daily|monthly|call|total 금액(원)  예) /costlimit total 2000000 (PIN)"
UNLOCK_USAGE = "사용법: /costunlock manual 또는 /costunlock recovery (PIN)"
PAID_USAGE = "사용법: /paidseat 좌석 on|off (PIN)  좌석: "
FREE_USAGE = "사용법: /freeverify gemini|groq 확인 근거 (90일 유효) 또는 /freeverify gemini|groq off (PIN)"
FREE_FAMILIES = ("gemini", "groq")
FREE_VALID = timedelta(days=90)


def _seats() -> list[str]:
    from stockbot.llm.router import SEAT_IDS
    return list(SEAT_IDS)


def cost_text(deps, now: datetime) -> str:
    b = deps.budget
    cfg = b.config()
    sums = b.spend_krw(now)
    locks = b.locks(now)
    with deps.session_factory() as s:
        n, amount = s.execute(select(func.count(LLMSpend.id), func.coalesce(func.sum(LLMSpend.reserved_krw), 0.0))
                              .where(LLMSpend.state.in_(("uncertain", "reserved")))).one()
    lines = [f"AI 비용 (봇 내부 계산, 1달러 = {cfg.krw_per_usd:,.0f}원)",
             f"오늘 {won(sums['day'])} / {won(cfg.daily_cap_krw)}",
             f"이번 달 {won(sums['month'])} / {won(cfg.monthly_cap_krw)} (약 ${b.month_spend(now):,.2f})",
             f"누적 {won(sums['total'])} / {won(cfg.total_cap_krw)}",
             f"호출당 {won(cfg.per_call_cap_krw)} 이하 · 무료 호출 하루 {cfg.free_daily_calls}회"]
    if n:
        lines.append(f"진행 중·결과 불명 호출 {n}건 (최대 {won(amount)}으로 계산)")
    lines.append("잠금: " + "; ".join(str(v.get("reason") or LOCK_NAMES.get(k, k)) for k, v in locks.items())
                 if locks else "잠금 없음")
    lines.append("유료 AI: 꺼짐" if not cfg.paid_seats else
                 "유료 AI 허용 좌석: " + ", ".join(cfg.paid_seats) + " (무료가 모두 실패할 때만)")
    verified = [f"{k} (~{str(v.get('until', ''))[:10]})" for k, v in sorted(cfg.free_verified.items())
                if isinstance(v, dict) and b.free_status(_Fam(k), now, cfg) == "FREE_VERIFIED"]
    lines.append("무료 확인: " + (", ".join(verified) if verified else "없음 (무료 제공자도 목록 가격으로 예산에 계산)"))
    lines.append("실제 카드 청구액은 각 제공사 콘솔 기준입니다.")
    return "\n".join(lines)


class _Fam:
    """A stand-in client for free_status(): a free-tier provider family."""

    is_free = True

    def __init__(self, provider: str):
        self.provider = provider


def cost_lock(deps, now: datetime) -> str:
    deps.budget.set_lock(MANUAL, "사용자 비용 잠금 (/costlock)", now)
    log.warning("cost lock set by the user (/costlock)")
    return ("🔒 AI 비용을 잠갔습니다: 유료 AI 호출과 신규 매수를 막습니다 (확인된 무료 호출·매도·손절은 계속).\n"
            "해제: /costunlock manual (PIN). /resume으로는 풀리지 않습니다.")


def parse_unlock(arg: str) -> str | None:
    return {"manual": MANUAL, "recovery": RECOVERY}.get(arg.strip().lower())


def cost_unlock(deps, kind: str, now: datetime) -> str:
    b = deps.budget
    with deps.session_factory() as s:
        stored = b._stored_locks(s)
    if kind not in stored:
        return f"{LOCK_NAMES.get(kind, kind)}이 걸려 있지 않습니다."
    if kind == RECOVERY:
        msg = b.unlock_recovery(now)
    else:
        b.clear_lock(kind)
        msg = f"{LOCK_NAMES.get(kind, kind)}을 해제했습니다."
    log.warning(redact(f"cost lock {kind} lifted by the user"))
    left = b.locks(now)
    return msg + ("\n남은 잠금: " + "; ".join(str(v.get("reason")) for v in left.values()) if left else "")


def parse_costlimit(arg: str) -> tuple[str, str, float] | None:
    parts = arg.split()
    if len(parts) != 2 or parts[0].lower() not in LIMIT_FIELDS:
        return None
    try:
        amount = float(parts[1].replace(",", "").replace("원", ""))
    except ValueError:
        return None
    if not (math.isfinite(amount) and 0 < amount <= LIMIT_MAX_KRW):
        return None
    field, name = LIMIT_FIELDS[parts[0].lower()]
    return field, name, amount


def set_cost_limit(deps, field: str, name: str, amount: float) -> str:
    from stockbot.pause import update_runtime

    def fn(cfg):
        old = getattr(cfg.cost, field)
        setattr(cfg.cost, field, amount)
        return old
    old = update_runtime(deps, fn)
    log.warning(f"cost limit {field} changed by the user: {old} -> {amount}")
    return f"AI 비용 {name} 한도: {won(old)} → {won(amount)}"


def parse_paidseat(arg: str) -> tuple[str, bool] | None:
    parts = arg.split()
    if len(parts) != 2 or parts[0] not in _seats() or parts[1].lower() not in ("on", "off"):
        return None
    return parts[0], parts[1].lower() == "on"


def set_paid_seat(deps, seat: str, on: bool) -> str:
    from stockbot.pause import update_runtime

    def fn(cfg):
        seats = [x for x in cfg.cost.paid_seats if x != seat] + ([seat] if on else [])
        cfg.cost.paid_seats = seats
        return seats
    seats = update_runtime(deps, fn)
    log.warning(f"paid seat {seat} {'on' if on else 'off'} by the user")
    return (f"{seat}: 유료 대체 {'허용' if on else '끔'}.\n"
            + ("유료 허용 좌석: " + ", ".join(seats) + " (무료가 모두 실패할 때만, 같은 예산 한도 안에서)"
               if seats else "유료 AI: 꺼짐"))


def parse_freeverify(arg: str) -> tuple[str, str | None] | None:
    fam, _, rest = arg.strip().partition(" ")
    fam, rest = fam.lower(), rest.strip()
    if fam not in FREE_FAMILIES or not rest:
        return None
    return fam, (None if rest.lower() == "off" else rest[:300])


def set_free_verified(deps, fam: str, evidence: str | None, now: datetime) -> str:
    from stockbot.pause import update_runtime

    until = now + FREE_VALID

    def fn(cfg):
        v = dict(cfg.cost.free_verified)
        if evidence is None:
            v.pop(fam, None)
        else:
            v[fam] = {"until": until.isoformat(), "evidence": evidence, "at": now.isoformat()}
        cfg.cost.free_verified = v
    update_runtime(deps, fn)
    log.warning(redact(f"free status of {fam} {'cleared' if evidence is None else 'verified'} by the user"))
    if evidence is None:
        return f"{fam} 무료 확인을 지웠습니다. 이제 목록 가격으로 예산에 계산합니다."
    return (f"{fam} 무료 확인: {evidence}\n90일 유효 (~{until.date().isoformat()}). 그 뒤에는 다시 확인할 때까지 "
            f"목록 가격으로 예산에 계산합니다.")
