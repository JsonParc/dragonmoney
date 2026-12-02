"""Telegram cost commands (plan docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md §4.7, §9; C38).

/cost              the KRW sums against every limit, open/uncertain calls, locks, paid seats, verified free providers
/costlock          lock paid calls and new buys now (no PIN: it only reduces spending)
/costunlock manual|restart|recovery [오늘 이번달 누적]   (PIN) lift one lock: restart = the per-start paid lock
                   (C39); recovery puts lost spend back from the outside record, or - without a trustworthy
                   record - from the amounts the user read on the provider consoles (KRW, or $ for USD)
/costlimit daily|monthly|call|total <원>   (PIN) change one limit
/paidseat <seat> on|off   (PIN) let a seat fall back to paid providers after every free one failed
/freeverify <gemini|groq> <근거>|off   (PIN) count the CURRENT key of that provider as free for 90 days
                   (evidence and key id recorded; another key needs a new verification)

Settings changes are compare-and-set on the runtime revision (re-applied on a conflict). Cost locks are separate
from the trading pause: /resume never lifts them.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import func, select

from stockbot.llm.budget import LOCK_NAMES, MANUAL, RECOVERY, RESTART, won
from stockbot.llm.pricing import key_id
from stockbot.models import LLMSpend
from stockbot.secrets_filter import redact

log = logging.getLogger(__name__)

LIMIT_FIELDS = {"daily": ("daily_cap_krw", "하루"), "하루": ("daily_cap_krw", "하루"),
                "monthly": ("monthly_cap_krw", "월"), "월": ("monthly_cap_krw", "월"),
                "call": ("per_call_cap_krw", "호출당"), "호출": ("per_call_cap_krw", "호출당"),
                "total": ("total_cap_krw", "누적"), "누적": ("total_cap_krw", "누적")}
LIMIT_MAX_KRW = 100_000_000
LIMIT_USAGE = "사용법: /costlimit daily|monthly|call|total 금액(원)  예) /costlimit total 2000000 (PIN)"
UNLOCK_USAGE = ("사용법: /costunlock manual | restart | recovery (PIN)\n"
                "DB 밖 기록이 없을 때: /costunlock recovery 오늘 이번달 누적 (콘솔에서 확인한 금액, 원 또는 $)")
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
    if RESTART in locks or RECOVERY in locks:
        lines.append("확인 방법: 콘솔 사용액이 /cost 와 같으면 /costunlock restart, 다르면 /costunlock recovery 오늘 이번달 누적 (콘솔 금액, PIN)")
    lines.append("잠금: " + "; ".join(str(v.get("reason") or LOCK_NAMES.get(k, k)) for k, v in locks.items())
                 if locks else "잠금 없음")
    lines.append("유료 AI: 꺼짐" if not cfg.paid_seats else
                 "유료 AI 허용 좌석: " + ", ".join(cfg.paid_seats) + " (무료가 모두 실패할 때만)")
    verified = [f"{k} (~{str(v.get('until', ''))[:10]})" for k, v in sorted(cfg.free_verified.items())
                if isinstance(v, dict) and b.free_status(_Fam(k, _key_of(deps, k)), now, cfg) == "FREE_VERIFIED"]
    lines.append("무료 확인: " + (", ".join(verified) if verified else
                                 "없음 (확인 전 무료 제공자는 유료로 취급: 유료 허용 좌석에서만)"))
    lines.append("실제 카드 청구액은 각 제공사 콘솔 기준입니다.")
    return "\n".join(lines)


class _Fam:
    """A stand-in client for free_status(): a free-tier provider family with its current key id."""

    is_free = True

    def __init__(self, provider: str, kid: str | None):
        self.provider, self.key_id = provider, kid


def _key_of(deps, fam: str) -> str | None:
    """The id of the key the bot uses for a free-tier provider family (never the key itself)."""
    return key_id(getattr(deps.settings, f"{fam}_key", None))


def cost_lock(deps, now: datetime) -> str:
    deps.budget.set_lock(MANUAL, "사용자 비용 잠금 (/costlock)", now)
    log.warning("cost lock set by the user (/costlock)")
    return ("🔒 AI 비용을 잠갔습니다: 유료 AI 호출과 신규 매수를 막습니다 (확인된 무료 호출·매도·손절은 계속).\n"
            "해제: /costunlock manual (PIN). /resume으로는 풀리지 않습니다.")


def _amount(text: str, fx: float) -> float | None:
    t = text.replace(",", "").replace("원", "").strip()
    usd = t.startswith("$")
    try:
        v = float(t.lstrip("$"))
    except ValueError:
        return None
    v = v * fx if usd else v
    return v if math.isfinite(v) and 0 <= v <= LIMIT_MAX_KRW * 10 else None


def parse_unlock(arg: str, fx: float = 1500.0) -> tuple[str, tuple[float, float, float] | None] | None:
    """('COST_MANUAL' | 'COST_RESTART' | 'COST_RECOVERY', amounts or None), or None for bad input."""
    parts = arg.split()
    if not parts:
        return None
    kind = {"manual": MANUAL, "restart": RESTART, "recovery": RECOVERY}.get(parts[0].lower())
    if kind is None:
        return None
    if len(parts) == 1:
        return kind, None
    if kind != RECOVERY or len(parts) != 4:
        return None
    vals = [_amount(p, fx) for p in parts[1:]]
    if any(v is None for v in vals) or not (vals[0] <= vals[1] <= vals[2]):
        return None
    return kind, (vals[0], vals[1], vals[2])


def cost_unlock(deps, parsed: tuple[str, tuple | None], now: datetime) -> str:
    b = deps.budget
    kind, amounts = parsed
    with deps.session_factory() as s:
        stored = b._stored_locks(s)
    # recovery = put console amounts in (always allowed with amounts: they only raise the sums), or settle a
    # recovery / restart confirmation from the outside record (COST-R6)
    allowed = kind in stored or (kind == RECOVERY and (amounts is not None or RESTART in stored))
    if not allowed:
        return f"{LOCK_NAMES.get(kind, kind)} 잠금이 걸려 있지 않습니다."
    if kind == RECOVERY:
        ok, msg = b.unlock_recovery(now, amounts)
        if not ok:
            return msg
    else:
        b.clear_lock(kind)
        msg = f"{LOCK_NAMES.get(kind, kind)} 잠금을 해제했습니다."
        if kind == RESTART:
            sums = b.spend_krw(now)
            msg += (f"\n봇 기록: 오늘 {won(sums['day'])} · 이번 달 {won(sums['month'])} · 누적 {won(sums['total'])}. "
                    f"나중에라도 콘솔 사용액이 더 크면 /costunlock recovery 오늘 이번달 누적 (PIN)으로 넣으세요.")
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
    kid = _key_of(deps, fam)
    if evidence is not None and kid is None:
        return f"{fam} 키가 설정되어 있지 않아 확인할 키가 없습니다 (환경변수 STOCKBOT_{fam.upper()}_KEY)."

    def fn(cfg):
        v = dict(cfg.cost.free_verified)
        if evidence is None:
            v.pop(fam, None)
        else:
            v[fam] = {"until": until.isoformat(), "evidence": evidence, "at": now.isoformat(), "key_id": kid}
        cfg.cost.free_verified = v
    update_runtime(deps, fn)
    log.warning(redact(f"free status of {fam} {'cleared' if evidence is None else 'verified'} by the user"))
    if evidence is None:
        return f"{fam} 무료 확인을 지웠습니다. 이제 목록 가격으로 예산에 계산합니다."
    return (f"{fam} 무료 확인 (지금 키 {kid[:6]}…): {evidence}\n90일 유효 (~{until.date().isoformat()}). 그 뒤나 키를 "
            f"바꾸면 다시 확인할 때까지 유료로 취급합니다 (유료 허용 좌석에서만).\n"
            f"만료 14·7·1일 전과 만료 때 텔레그램으로 알려 드립니다.")


# C43: reminder stages, latest first wins; a stage is sent once per verification (stored as rec["warned"])
_STAGE_RANK = {"14": 3, "7": 2, "1": 1, "expired": 0, "key": -1}


def _stage(rec: dict, kid: str | None, now: datetime) -> tuple[str, datetime | None] | None:
    from stockbot.llm.budget import _aware, _parse_time

    if rec.get("key_id") != kid:
        return "key", None
    until = _parse_time(rec.get("until"))
    if until is None:
        return "expired", None
    left = until - _aware(now)
    for days, name in ((0, "expired"), (1, "1"), (7, "7"), (14, "14")):
        if left <= timedelta(days=days):
            return name, until
    return None


def _reminder(fam: str, stage: str, until: datetime | None, now: datetime) -> str:
    from stockbot.llm.budget import _aware

    again = (f"콘솔에서 아직 무료인지 확인하고 /freeverify {fam} 확인 근거 (PIN)를 보내 주세요. 확인 전에는 {fam}를 유료로 "
             f"취급해 유료 허용 좌석이 없으면 {fam} AI 호출이 막힙니다.")
    if stage == "key":
        return f"⚠️ {fam} 키가 바뀌었거나 없어져 무료 확인이 무효가 되었습니다. " + again
    if stage == "expired":
        return f"⛔ {fam} 무료 확인이 만료되었습니다. " + again
    days = max(1, math.ceil((until - _aware(now)).total_seconds() / 86400))
    return f"⏰ {fam} 무료 확인이 {days}일 뒤 만료됩니다 (~{until.date().isoformat()}). " + again


def free_expiry_check(deps, now: datetime) -> list[str]:
    """Hourly (scheduler): remind the user before a free verification runs out, or when its key changed, so the
    free AI calls are not silently blocked while nobody watches (C43). Each stage is stored before it is sent,
    so restarts and the hourly repeat never send it twice; a new /freeverify starts the stages again."""
    from stockbot.pause import update_runtime

    cfg = deps.budget.config()
    due: list[tuple[str, str, datetime | None, str]] = []
    for fam, rec in sorted(cfg.free_verified.items()):
        if not isinstance(rec, dict):
            continue
        hit = _stage(rec, _key_of(deps, fam), now)
        if hit is None:
            continue
        stage, until = hit
        sent = rec.get("warned")
        if sent in _STAGE_RANK and _STAGE_RANK[sent] <= _STAGE_RANK[stage]:
            continue
        due.append((fam, stage, until, str(rec.get("at"))))
    if not due:
        return []

    def fn(c):
        v = dict(c.cost.free_verified)
        done = []
        for fam, stage, _, at in due:
            rec = v.get(fam)
            if isinstance(rec, dict) and str(rec.get("at")) == at:     # not re-verified in between
                v[fam] = {**rec, "warned": stage}
                done.append(fam)
        c.cost.free_verified = v
        return done
    done = set(update_runtime(deps, fn))
    texts = [_reminder(fam, stage, until, now) for fam, stage, until, _ in due if fam in done]
    for t in texts:
        log.warning(redact(f"free verification reminder: {t}"))
        deps.notifier.send(t)
    return texts
