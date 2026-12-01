"""LLM cost guard, stage 1 (plan docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md §4 and §9; C24, C27,
C38).

- Every provider attempt RESERVES its worst case before it is sent (input estimated from the text size, plus the
  full max_tokens of output, plus an image allowance), in KRW at the fx fixed on that row, and is checked atomically
  against the per-call, KST-daily, KST-monthly and cumulative limits (a write takes the SQLite write lock first, a
  process lock covers threads). Anything that cannot be priced is refused before sending.
- A reservation ends once: 'settled' (actual tokens at the row's price and fx), 'released' (definitely not billed)
  or 'uncertain' (maybe billed: counted at the reserved amount, never given back).
- Free-tier providers cost 0 only while the user verified the key as free (with an expiry); otherwise they are
  priced at list price. Zero-cost calls are still counted per day.
- Cost locks are separate from the trading pause and /resume: COST_MANUAL (/costlock), COST_RECOVERY (restart with
  unfinished calls, or a restore suspected), plus the daily / monthly / cumulative limits when reached. Any of them
  blocks paid calls and new buys; verified-free calls go on.
- A watermark file OUTSIDE the database (seq, cumulative KRW, db id, heartbeat) shows when the database went
  back in time (a restored backup) or when a whole-disk restore / long stop happened (heartbeat older than 24 h).
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal

from sqlalchemy import case, func, select

from stockbot.config import CostConfig
from stockbot.llm.base import CostBlocked, LLMClient, LLMRequest, LLMResponse
from stockbot.llm.pricing import IMAGE_TOKENS, PRICE_VERSION, TOKENS_PER_CHAR, family, list_price
from stockbot.market_calendar import KST
from stockbot.models import LLMSpend
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

LOCKS_KEY = "cost_locks"
SEQ_KEY = "cost_seq"
DB_ID_KEY = "cost_db_id"
MANUAL = "COST_MANUAL"
RECOVERY = "COST_RECOVERY"
DAILY, MONTHLY, TOTAL = "COST_DAILY", "COST_MONTHLY", "COST_TOTAL"
FREE_VERIFIED, PAID, UNKNOWN = "FREE_VERIFIED", "PAID", "UNKNOWN"
HEARTBEAT_STALE = timedelta(hours=24)
LOCK_NAMES = {MANUAL: "수동 비용 잠금", RECOVERY: "비용 복구 잠금", DAILY: "하루 한도", MONTHLY: "월 한도",
              TOTAL: "누적 한도"}


@dataclass
class Quote:
    free_status: str
    price: tuple[float, float]
    reserved_usd: float
    reserved_krw: float
    krw_per_usd: float


@dataclass
class Reservation:
    call_id: str
    row_id: int
    reserved_usd: float
    reserved_krw: float
    krw_per_usd: float
    free: bool
    price: tuple[float, float]
    seat: str = ""


def _utc_naive(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now


def _kst(now: datetime) -> tuple[str, str]:
    """(KST date, KST month) of an instant (a naive time is taken as UTC)."""
    t = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    k = t.astimezone(KST)
    return k.date().isoformat(), k.strftime("%Y-%m")


def _parse_time(v) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _counted():
    """What a row counts against the limits: the settled cost, the reserved worst case while open or uncertain,
    nothing once released."""
    return case((LLMSpend.state == "settled", func.coalesce(LLMSpend.cost_krw, 0.0)),
                (LLMSpend.state == "released", 0.0),
                else_=func.coalesce(LLMSpend.reserved_krw, 0.0))


def won(x: float) -> str:
    return f"{x:,.0f}원"


class BudgetTracker:
    def __init__(self, session_factory, cfg: CostConfig, *, cfg_fn: Callable[[], CostConfig] | None = None,
                 watermark_path: Path | None = None, notifier=None):
        self._sf = session_factory
        self.cfg = cfg
        self._cfg_fn = cfg_fn
        self._wm = Path(watermark_path) if watermark_path is not None else None
        self.notifier = notifier
        self._lock = threading.Lock()
        self._migrate()

    # ------------------------------------------------------------ config
    def config(self) -> CostConfig:
        """The limits read fresh (the runtime settings; PIN-gated changes apply at once)."""
        return self._cfg_fn() if self._cfg_fn is not None else self.cfg

    def _migrate(self) -> None:
        """Rows written before the per-call ledger: settled, their USD kept, KRW at the calculation fx once
        (never recomputed later), price 'legacy', KST day/month from their time."""
        with self._lock, self._sf() as s:
            old = s.execute(select(LLMSpend).where(LLMSpend.price_version.is_(None),
                                                   LLMSpend.call_id.is_(None))).scalars().all()
            if not old:
                return
            fx = self.config().krw_per_usd
            for r in old:
                r.state, r.price_version, r.krw_per_usd = "settled", "legacy", fx
                r.reserved_usd = r.cost_usd
                r.cost_krw = r.reserved_krw = (r.cost_usd or 0.0) * fx
                r.kst_date, r.kst_month = _kst(r.at)
            s.commit()

    # ------------------------------------------------------------ pricing
    def free_status(self, client: LLMClient, now: datetime, cfg: CostConfig | None = None) -> str:
        cfg = cfg or self.config()
        if not client.is_free:
            return PAID
        rec = cfg.free_verified.get(family(client.provider))
        until = _parse_time(rec.get("until")) if isinstance(rec, dict) else None
        return FREE_VERIFIED if until is not None and until > (now if now.tzinfo else
                                                                 now.replace(tzinfo=timezone.utc)) else UNKNOWN

    def quote(self, client: LLMClient, req: LLMRequest, now: datetime, cfg: CostConfig | None = None) -> Quote:
        """The worst case of one attempt. Raises CostBlocked when it cannot be priced."""
        cfg = cfg or self.config()
        fx = cfg.krw_per_usd
        if not (isinstance(fx, (int, float)) and math.isfinite(fx) and fx > 0):
            raise CostBlocked(f"계산 환율이 올바르지 않음: {fx!r}")
        status = self.free_status(client, now, cfg)
        if status == FREE_VERIFIED:
            return Quote(status, (0.0, 0.0), 0.0, 0.0, fx)
        price = list_price(client.model)
        if price is None:
            raise CostBlocked(f"{client.provider}/{client.model}: 가격을 모르는 모델이라 호출하지 않음")
        est_in = math.ceil((len(req.system) + len(req.user)) * TOKENS_PER_CHAR)
        if req.image_png is not None and client.supports_image:
            est_in += IMAGE_TOKENS
        usd = (est_in * price[0] + max(req.max_tokens, 0) * price[1]) / 1_000_000
        return Quote(status, price, usd, usd * fx, fx)

    # ------------------------------------------------------------ sums and locks
    def _sums(self, s, now: datetime) -> dict[str, float]:
        day, month = _kst(now)
        q = select(func.coalesce(func.sum(_counted()), 0.0))
        return {"day": float(s.execute(q.where(LLMSpend.kst_date == day)).scalar_one()),
                "month": float(s.execute(q.where(LLMSpend.kst_month == month)).scalar_one()),
                "total": float(s.execute(q).scalar_one())}

    def spend_krw(self, now: datetime) -> dict[str, float]:
        with self._sf() as s:
            return self._sums(s, now)

    def month_spend(self, now: datetime) -> float:
        """USD of the KST month: settled cost plus the reserved worst case of open / uncertain calls."""
        _, month = _kst(now)
        usd = case((LLMSpend.state == "settled", LLMSpend.cost_usd), (LLMSpend.state == "released", 0.0),
                   else_=func.coalesce(LLMSpend.reserved_usd, 0.0))
        with self._sf() as s:
            return float(s.execute(select(func.coalesce(func.sum(usd), 0.0))
                                   .where(LLMSpend.kst_month == month)).scalar_one())

    def state(self, now: datetime) -> Literal["ok", "alert", "capped"]:
        cfg, sums = self.config(), self.spend_krw(now)
        if (sums["day"] >= cfg.daily_cap_krw or sums["month"] >= cfg.monthly_cap_krw
                or sums["total"] >= cfg.total_cap_krw):
            return "capped"
        if sums["month"] >= cfg.alert_ratio * cfg.monthly_cap_krw:
            return "alert"
        return "ok"

    @staticmethod
    def _stored_locks(s) -> dict[str, dict]:
        v = get_kv(s, LOCKS_KEY)
        if v is None:
            return {}
        if not isinstance(v, dict) or not all(isinstance(x, dict) for x in v.values()):
            return {RECOVERY: {"reason": "비용 잠금 기록을 읽을 수 없음"}}  # fail closed
        return dict(v)

    def locks(self, now: datetime) -> dict[str, dict]:
        """Stored locks plus the limits already reached ({kind: {"reason": ...}})."""
        cfg = self.config()
        with self._sf() as s:
            out = self._stored_locks(s)
            sums = self._sums(s, now)
        for kind, key, cap in ((DAILY, "day", cfg.daily_cap_krw), (MONTHLY, "month", cfg.monthly_cap_krw),
                               (TOTAL, "total", cfg.total_cap_krw)):
            if sums[key] >= cap:
                out[kind] = {"reason": f"AI 비용 {LOCK_NAMES[kind]} 도달 ({won(sums[key])} / {won(cap)})"}
        return out

    def buy_block_reason(self, now: datetime) -> str | None:
        """Why new buys are blocked by cost (None = not). Unreadable counts as blocked."""
        try:
            locks = self.locks(now)
        except Exception as e:  # noqa: BLE001
            return redact(f"AI 비용 기록을 읽을 수 없음: {type(e).__name__}")
        if not locks:
            return None
        return "AI 비용 잠금: " + "; ".join(str(v.get("reason") or LOCK_NAMES.get(k, k)) for k, v in locks.items())

    def set_lock(self, kind: str, reason: str, now: datetime | None = None) -> None:
        with self._lock, self._sf() as s:
            locks = self._stored_locks(s)
            locks[kind] = {"reason": reason, "since": (now or datetime.now(timezone.utc)).isoformat()}
            set_kv(s, LOCKS_KEY, locks)
            s.commit()

    def clear_lock(self, kind: str) -> bool:
        with self._lock, self._sf() as s:
            locks = self._stored_locks(s)
            had = locks.pop(kind, None) is not None
            set_kv(s, LOCKS_KEY, locks)
            s.commit()
        return had

    # ------------------------------------------------------------ reserve / finish
    def reserve(self, seat: str, client: LLMClient, req: LLMRequest, now: datetime, attempt: int = 0) -> Reservation:
        """Reserve one attempt's worst case, atomically against every limit and lock. Raises CostBlocked."""
        cfg = self.config()
        q = self.quote(client, req, now, cfg)
        if q.reserved_krw > cfg.per_call_cap_krw:
            raise CostBlocked(f"{client.provider}/{client.model}: 호출 1건 최대 {won(q.reserved_krw)} > "
                              f"호출당 한도 {won(cfg.per_call_cap_krw)}")
        day, month = _kst(now)
        with self._lock, self._sf() as s:
            seq = int(get_kv(s, SEQ_KEY) or 0) + 1
            set_kv(s, SEQ_KEY, seq)
            s.flush()  # the first write takes the SQLite write lock: other writers wait until this commits
            if q.reserved_krw > 0:
                locks = self._stored_locks(s)
                if locks:
                    raise CostBlocked("AI 비용 잠금 중: " + "; ".join(LOCK_NAMES.get(k, k) for k in locks))
            sums = self._sums(s, now) if q.reserved_krw > 0 else {}
            for name, key, cap in (("하루", "day", cfg.daily_cap_krw), ("월", "month", cfg.monthly_cap_krw),
                                   ("누적", "total", cfg.total_cap_krw)):
                # a zero-cost (verified free) call adds nothing: it goes on after a cap (count-limited below)
                if q.reserved_krw > 0 and sums[key] + q.reserved_krw > cap:
                    raise CostBlocked(f"AI 비용 {name} 한도: {won(sums[key])} + 이번 호출 최대 "
                                      f"{won(q.reserved_krw)} > {won(cap)}")
            if q.free_status == FREE_VERIFIED:
                n = s.execute(select(func.count(LLMSpend.id)).where(
                    LLMSpend.kst_date == day, LLMSpend.free_status == FREE_VERIFIED)).scalar_one()
                if n >= cfg.free_daily_calls:
                    raise CostBlocked(f"무료 호출 하루 횟수 한도 {cfg.free_daily_calls}회 도달")
            row = LLMSpend(month=month, provider=client.provider, model=client.model, cost_usd=0.0,
                           at=_utc_naive(now), call_id=uuid.uuid4().hex, seq=seq, state="reserved", seat_id=seat,
                           attempt=attempt, free_status=q.free_status,
                           price_version="free" if q.free_status == FREE_VERIFIED else PRICE_VERSION,
                           krw_per_usd=q.krw_per_usd, reserved_usd=q.reserved_usd, reserved_krw=q.reserved_krw,
                           kst_date=day, kst_month=month)
            s.add(row)
            s.commit()
            res = Reservation(row.call_id, row.id, q.reserved_usd, q.reserved_krw, q.krw_per_usd,
                              q.free_status == FREE_VERIFIED, q.price, seat)
        return res

    def _finish(self, res: Reservation, state: str, resp: LLMResponse | None = None) -> bool:
        """End a reservation once (compare-and-set on 'reserved'). False when it already ended."""
        over = None
        with self._lock, self._sf() as s:
            row = s.get(LLMSpend, res.row_id)
            if row is None or row.call_id != res.call_id or row.state != "reserved":
                return False
            row.state, row.settled_at = state, datetime.now(timezone.utc).replace(tzinfo=None)
            if state == "settled" and resp is not None:
                tin, tout = int(resp.input_tokens or 0), int(resp.output_tokens or 0)
                usd = 0.0 if res.free else (tin * res.price[0] + tout * res.price[1]) / 1_000_000
                row.input_tokens, row.output_tokens = tin, tout
                row.cost_usd, row.cost_krw = usd, usd * (row.krw_per_usd or res.krw_per_usd)
                if row.cost_krw > (row.reserved_krw or 0.0) + 1e-9:
                    over = (row.cost_krw, row.reserved_krw)
            s.commit()
        if over:
            log.warning("LLM call cost %.2f KRW above its reservation %.2f KRW (counted from now on)", *over)
        self._write_watermark()
        return True

    def settle(self, res: Reservation, resp: LLMResponse) -> bool:
        return self._finish(res, "settled", resp)

    def release(self, res: Reservation) -> bool:
        return self._finish(res, "released")

    def uncertain(self, res: Reservation) -> bool:
        return self._finish(res, "uncertain")

    def _record(self, now: datetime, provider: str, model: str, usd: float, krw: float, fx: float,
                version: str, kst: tuple[str, str] | None = None) -> None:
        day, month = kst or _kst(now)
        with self._lock, self._sf() as s:
            seq = int(get_kv(s, SEQ_KEY) or 0) + 1
            set_kv(s, SEQ_KEY, seq)
            s.add(LLMSpend(month=month, provider=provider, model=model, cost_usd=usd, at=_utc_naive(now),
                           call_id=uuid.uuid4().hex, seq=seq, state="settled", attempt=0, free_status=PAID,
                           price_version=version, krw_per_usd=fx, reserved_usd=usd, reserved_krw=krw,
                           cost_krw=krw, kst_date=day, kst_month=month,
                           settled_at=datetime.now(timezone.utc).replace(tzinfo=None)))
            s.commit()
        self._write_watermark()

    def record(self, resp: LLMResponse, now: datetime) -> None:
        """A cost known after the fact (USD), recorded as settled at the current calculation fx."""
        if resp.cost_usd <= 0:
            return
        fx = self.config().krw_per_usd
        self._record(now, resp.provider, resp.model, resp.cost_usd, resp.cost_usd * fx, fx, "manual")

    def record_krw(self, krw: float, now: datetime, provider: str = "manual") -> None:
        fx = self.config().krw_per_usd
        self._record(now, provider, "-", krw / fx, krw, fx, "manual")

    # ------------------------------------------------------------ watermark (outside the database)
    def _db_state(self, s) -> tuple[str, int, float]:
        db_id = get_kv(s, DB_ID_KEY)
        if not isinstance(db_id, str) or not db_id:
            db_id = uuid.uuid4().hex
            set_kv(s, DB_ID_KEY, db_id)
            s.commit()
        seq = get_kv(s, SEQ_KEY)
        return db_id, int(seq) if isinstance(seq, int) else 0, self._sums(s, datetime.now(timezone.utc))["total"]

    def _read_watermark(self):
        """dict, None (no file) or 'bad' (unreadable)."""
        if self._wm is None or not self._wm.exists():
            return None
        try:
            v = json.loads(self._wm.read_text(encoding="utf-8"))
            if not (isinstance(v, dict) and isinstance(v.get("db_id"), str) and isinstance(v.get("seq"), int)
                    and isinstance(v.get("total_krw"), (int, float))):
                return "bad"
            return v
        except Exception:  # noqa: BLE001
            return "bad"

    def _write_watermark(self, heartbeat: datetime | None = None, force: bool = False) -> None:
        """Seq and cumulative KRW never move backwards in the file; the heartbeat only moves forward. Frozen while
        a recovery lock stands (the file is the evidence), unless `force` (the unlock)."""
        if self._wm is None:
            return
        try:
            with self._sf() as s:
                if not force and RECOVERY in self._stored_locks(s):
                    return
                db_id, seq, total = self._db_state(s)
            old = self._read_watermark()
            hb = heartbeat
            if isinstance(old, dict) and not force:
                if old.get("db_id") == db_id:
                    seq, total = max(seq, old["seq"]), max(total, float(old["total_krw"]))
                prev = _parse_time(old.get("heartbeat_at"))
                hb = max(x for x in (hb, prev) if x is not None) if (hb or prev) else None
            hb = hb or datetime.now(timezone.utc)
            data = {"db_id": db_id, "seq": seq, "total_krw": total, "heartbeat_at": hb.isoformat()}
            self._wm.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._wm.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self._wm)
        except Exception as e:  # noqa: BLE001 - the next write tries again; startup compares what is there
            log.error(redact(f"cost watermark write failed: {type(e).__name__}: {e}"))

    def heartbeat(self, now: datetime) -> None:
        self._write_watermark(heartbeat=now)

    def startup_check(self, now: datetime) -> list[str]:
        """At bot start: unfinished reservations become 'uncertain'; the database is compared with the watermark.
        Any problem sets COST_RECOVERY (paid calls and new buys blocked until /costunlock recovery, PIN)."""
        problems: list[str] = []
        with self._lock, self._sf() as s:
            open_rows = s.execute(select(LLMSpend).where(LLMSpend.state == "reserved")).scalars().all()
            for r in open_rows:
                r.state = "uncertain"
            s.commit()
        if open_rows:
            problems.append(f"결과를 모르는 AI 호출 {len(open_rows)}건 "
                            f"(최대 {won(sum(r.reserved_krw or 0.0 for r in open_rows))}으로 계산)")
        if self._wm is not None:
            with self._sf() as s:
                db_id, seq, total = self._db_state(s)
            wm = self._read_watermark()
            t = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
            if wm is None:
                if seq > 0:
                    problems.append("DB 밖 비용 기록 파일이 없음")
            elif wm == "bad":
                problems.append("DB 밖 비용 기록 파일을 읽을 수 없음")
            else:
                if wm["db_id"] != db_id:
                    problems.append("DB 밖 비용 기록이 다른 DB의 것 (DB 교체·복원 의심)")
                elif seq < wm["seq"] or total + 0.5 < float(wm["total_krw"]):
                    problems.append(f"DB의 비용 기록이 DB 밖 기록보다 오래됨 (백업 복원 의심: DB 누적 {won(total)}, "
                                    f"기록 {won(float(wm['total_krw']))})")
                hb = _parse_time(wm.get("heartbeat_at"))
                if hb is None or t - hb > HEARTBEAT_STALE:
                    problems.append("마지막 생존 기록이 24시간 넘게 지남 (서버 전체 복원 또는 장기 중단 의심)")
        if problems:
            self.set_lock(RECOVERY, "; ".join(problems), now)
            self._notify("⛔ AI 비용 복구 잠금: " + "; ".join(problems) + "\n유료 AI 호출과 신규 매수를 막았습니다 "
                         "(확인된 무료 호출·매도·손절은 계속). 제공사 콘솔에서 실제 사용액을 확인한 뒤 "
                         "/costunlock recovery (PIN)")
        else:
            self._write_watermark(heartbeat=now)
        return problems

    def unlock_recovery(self, now: datetime) -> str:
        """/costunlock recovery (PIN): put back spend the database lost (watermark total above the database's) as a
        'restore correction' row, then lift the lock and rewrite the watermark from the database."""
        wm = self._read_watermark()
        fx = self.config().krw_per_usd
        with self._sf() as s:
            total = self._sums(s, now)["total"]
        diff = float(wm["total_krw"]) - total if isinstance(wm, dict) else 0.0
        if diff > 0.5:
            _, month = _kst(now)
            self._record(now, "restore_correction", "-", diff / fx, diff, fx, "correction", kst=("", month))
        with self._lock, self._sf() as s:
            if isinstance(wm, dict):
                seq = int(get_kv(s, SEQ_KEY) or 0)
                set_kv(s, SEQ_KEY, max(seq, int(wm["seq"])))
            locks = self._stored_locks(s)
            locks.pop(RECOVERY, None)
            set_kv(s, LOCKS_KEY, locks)
            s.commit()
        self._write_watermark(heartbeat=now, force=True)
        note = (f"사라진 지출 {won(diff)}을 복원 보정으로 다시 넣었습니다." if diff > 0.5
                else "보정할 차이는 없습니다." if isinstance(wm, dict)
                else "DB 밖 기록을 읽을 수 없어 보정 없이 해제합니다 — 제공사 콘솔 사용액을 확인하세요.")
        return "AI 비용 복구 잠금을 해제했습니다. " + note

    def _notify(self, text: str) -> None:
        if self.notifier is None:
            log.warning(redact(text))
            return
        try:
            self.notifier.send(redact(text))
        except Exception as e:  # noqa: BLE001
            log.warning(redact(f"cost alert failed: {type(e).__name__}"))
