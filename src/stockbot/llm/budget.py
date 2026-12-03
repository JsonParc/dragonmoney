"""LLM cost guard, stage 1 (plan docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md §4 and §9; C24, C27,
C38, C39; Codex re-review §7.18).

- Every provider attempt RESERVES its worst case before it is sent, in KRW at the fx fixed on that row, checked
  atomically against the per-call, KST-daily, KST-monthly and cumulative limits (a write takes the SQLite write
  lock first, a process lock covers threads). The worst case is a proven bound (pricing.py BOUNDS): UTF-8 bytes of
  the input, the PNG's own size for an image, and max_tokens only where it is a hard cap on billed output. Anything
  that cannot be bounded or priced is refused before sending.
- A reservation ends once: 'settled' (actual tokens at the price of the model that actually answered), 'released'
  (definitely not billed) or 'uncertain' (maybe billed, or the usage / the served model's price cannot be read:
  counted at the reserved amount, never given back).
- A free-tier provider costs 0 only while the user verified THAT KEY as free (key id + expiry). Otherwise it is
  treated exactly like a paid provider (C39): paid seats only, list price. Zero-cost calls are counted per day.
- Cost locks are separate from the trading pause and /resume: COST_MANUAL (/costlock), COST_RECOVERY (unfinished
  calls at start, or evidence that the database lost spend), the daily / monthly / cumulative limits when reached
  (these block paid calls and new buys), and COST_RESTART, set at every start (C39: a whole-disk restore of a recent
  snapshot cannot be told from a restart), which blocks paid calls only until the user confirms. Verified-free
  calls always go on.
- A record file OUTSIDE the database keeps only IRREVERSIBLE spend (settled cost, uncertain reservations,
  corrections; never an open reservation, which may still be released): seq, cumulative, per KST day (45 days) and
  per KST month (3 months), db id, heartbeat. A database with less than the record lost spend (a restored backup);
  unlocking puts it back on its own day and month. Without a trustworthy record (missing, unreadable, another
  database) only amounts the user read from the provider consoles unlock it (audited).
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
from stockbot.llm.pricing import (BOUNDED_OUTPUT_PROVIDERS, PRICE_VERSION, billed_model, family, image_token_bound,
                                  input_token_bound, list_price)
from stockbot.market_calendar import KST
from stockbot.models import LLMSpend
from stockbot.secrets_filter import redact
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

LOCKS_KEY = "cost_locks"
SEQ_KEY = "cost_seq"
DB_ID_KEY = "cost_db_id"
AUDIT_KEY = "cost_audit"
MANUAL = "COST_MANUAL"
RECOVERY = "COST_RECOVERY"
RESTART = "COST_RESTART"
DAILY, MONTHLY, TOTAL = "COST_DAILY", "COST_MONTHLY", "COST_TOTAL"
PAID_ONLY_LOCKS = {RESTART}          # block paid calls only, never buys
FREE_VERIFIED, PAID, UNKNOWN = "FREE_VERIFIED", "PAID", "UNKNOWN"
HEARTBEAT_STALE = timedelta(hours=24)
RECORD_DAYS = 45
RECORD_MONTHS = 3
LOCK_NAMES = {MANUAL: "수동 비용 잠금", RECOVERY: "비용 복구 잠금", RESTART: "재시작 후 유료 AI 확인 전",
              DAILY: "하루 한도", MONTHLY: "월 한도", TOTAL: "누적 한도"}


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


def _aware(now: datetime) -> datetime:
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _kst(now: datetime) -> tuple[str, str]:
    """(KST date, KST month) of an instant (a naive time is taken as UTC)."""
    k = _aware(now).astimezone(KST)
    return k.date().isoformat(), k.strftime("%Y-%m")


def _free_count(s, kst_day: str) -> int:
    return s.execute(select(func.count(LLMSpend.id)).where(
        LLMSpend.kst_date == kst_day, LLMSpend.free_status == FREE_VERIFIED)).scalar_one()


def _parse_time(v) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return _aware(t)


def _counted():
    """What a row counts against the limits: the settled cost, the reserved worst case while open or uncertain,
    nothing once released."""
    return case((LLMSpend.state == "settled", func.coalesce(LLMSpend.cost_krw, 0.0)),
                (LLMSpend.state == "released", 0.0),
                else_=func.coalesce(LLMSpend.reserved_krw, 0.0))


def _irreversible():
    """Spend that can never go away: settled cost and uncertain reservations (an open one may still be released)."""
    return case((LLMSpend.state == "settled", func.coalesce(LLMSpend.cost_krw, 0.0)),
                (LLMSpend.state == "uncertain", func.coalesce(LLMSpend.reserved_krw, 0.0)),
                else_=0.0)


def _same_model(served: str, requested: str) -> bool:
    """The served name is the requested model (or what the provider routes it to), possibly as a dated snapshot."""
    served = served.removeprefix("models/")
    return any(served == m or served.startswith(m + "-") for m in {requested, billed_model(requested)})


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
        # the outside record is read, merged and replaced under this one lock, with the database read inside it, so
        # a late writer can never put older values back (COST-R7)
        self._wm_lock = threading.RLock()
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
        """FREE_VERIFIED only for a free-tier provider whose CURRENT key the user verified (not expired)."""
        cfg = cfg or self.config()
        if not client.is_free:
            return PAID
        rec = cfg.free_verified.get(family(client.provider))
        if not isinstance(rec, dict) or rec.get("key_id") != getattr(client, "key_id", None):
            return UNKNOWN
        until = _parse_time(rec.get("until"))
        return FREE_VERIFIED if until is not None and until > _aware(now) else UNKNOWN

    def quote(self, client: LLMClient, req: LLMRequest, now: datetime, cfg: CostConfig | None = None) -> Quote:
        """The proven worst case of one attempt. Raises CostBlocked when it cannot be bounded or priced."""
        cfg = cfg or self.config()
        fx = cfg.krw_per_usd
        if not (isinstance(fx, (int, float)) and math.isfinite(fx) and fx > 0):
            raise CostBlocked(f"계산 환율이 올바르지 않음: {fx!r}")
        status = self.free_status(client, now, cfg)
        if status == FREE_VERIFIED:
            return Quote(status, (0.0, 0.0), 0.0, 0.0, fx)
        if family(client.provider) not in BOUNDED_OUTPUT_PROVIDERS:
            raise CostBlocked(f"{client.provider}/{client.model}: 출력 비용 상한을 보장할 수 없어 유료로는 호출하지 않음 "
                              f"(무료 키로 확인 등록하면 사용)")
        price = list_price(client.model)
        if price is None:
            raise CostBlocked(f"{client.provider}/{client.model}: 가격을 모르는 모델이라 호출하지 않음")
        tokens_in = input_token_bound(req.system, req.user)
        if req.image_png is not None and client.supports_image:
            img = image_token_bound(req.image_png)
            if img is None:
                raise CostBlocked("이미지 크기를 읽을 수 없어 비용 상한을 계산할 수 없음")
            tokens_in += img
        usd = (tokens_in * price[0] + max(req.max_tokens, 0) * price[1]) / 1_000_000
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
        """Why new buys are blocked by cost (None = not). The restart lock blocks paid calls only (C39).
        Unreadable counts as blocked."""
        try:
            locks = {k: v for k, v in self.locks(now).items() if k not in PAID_ONLY_LOCKS}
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

    def free_calls_today(self, now: datetime) -> int:
        """C53: verified-free calls of this KST day (the count the free daily limit is checked against)."""
        with self._sf() as s:
            return _free_count(s, _kst(now)[0])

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
                if _free_count(s, day) >= cfg.free_daily_calls:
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
        """End a reservation once (compare-and-set on 'reserved'). False when it already ended.

        Settling a paid call needs readable usage and the price of the model that actually answered; without
        either the call stays 'uncertain' at its reserved worst case (COST-R5)."""
        over = None
        with self._lock, self._sf() as s:
            row = s.get(LLMSpend, res.row_id)
            if row is None or row.call_id != res.call_id or row.state != "reserved":
                return False
            price = res.price
            if state == "settled" and resp is not None and not res.free:
                served = (resp.meta or {}).get("model")
                if not resp.usage_ok:
                    state = "uncertain"
                elif isinstance(served, str) and served and not _same_model(served, row.model):
                    p = list_price(served.removeprefix("models/"))
                    if p is None:
                        state = "uncertain"
                        log.warning(redact(f"LLM call answered by {served!r} (asked {row.model!r}): no price, "
                                           f"kept at its reservation"))
                    else:
                        price = p
            row.state, row.settled_at = state, datetime.now(timezone.utc).replace(tzinfo=None)
            if state == "settled" and resp is not None:
                tin, tout = int(resp.input_tokens or 0), int(resp.output_tokens or 0)
                usd = 0.0 if res.free else (tin * price[0] + tout * price[1]) / 1_000_000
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

    def settle_usage(self, res: Reservation, provider: str, model: str, input_tokens: int, output_tokens: int,
                     served: str | None = None) -> bool:
        """A billed failure (e.g. a refusal with usage): settled at that usage."""
        return self.settle(res, LLMResponse(text="", provider=provider, model=model, input_tokens=input_tokens,
                                            output_tokens=output_tokens, meta={"model": served} if served else {}))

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

    # ------------------------------------------------------------ irreversible spend and the outside record
    @staticmethod
    def _irr_by(s, column, keys) -> dict[str, float]:
        keys = [k for k in keys if k]
        if not keys:
            return {}
        rows = s.execute(select(column, func.sum(_irreversible())).where(column.in_(keys)).group_by(column)).all()
        got = {k: float(v or 0.0) for k, v in rows}
        return {k: got.get(k, 0.0) for k in keys}

    def _irr(self, s, now: datetime) -> dict:
        """Irreversible spend: total, per KST day (last RECORD_DAYS) and per KST month (last RECORD_MONTHS)."""
        k = _aware(now).astimezone(KST)
        days = [(k.date() - timedelta(days=i)).isoformat() for i in range(RECORD_DAYS)]
        months, y, m = [], k.year, k.month
        for _ in range(RECORD_MONTHS):
            months.append(f"{y:04d}-{m:02d}")
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        total = float(s.execute(select(func.coalesce(func.sum(_irreversible()), 0.0))).scalar_one())
        return {"total": total,
                "days": {d: v for d, v in self._irr_by(s, LLMSpend.kst_date, days).items() if v > 0},
                "months": {mo: v for mo, v in self._irr_by(s, LLMSpend.kst_month, months).items() if v > 0}}

    def _db_state(self, s, now: datetime | None = None) -> tuple[str, int, dict]:
        db_id = get_kv(s, DB_ID_KEY)
        if not isinstance(db_id, str) or not db_id:
            db_id = uuid.uuid4().hex
            set_kv(s, DB_ID_KEY, db_id)
            s.commit()
        seq = get_kv(s, SEQ_KEY)
        return db_id, int(seq) if isinstance(seq, int) else 0, self._irr(s, now or datetime.now(timezone.utc))

    def _read_watermark(self):
        """dict, None (no file) or 'bad' (unreadable)."""
        if self._wm is None or not self._wm.exists():
            return None
        try:
            v = json.loads(self._wm.read_text(encoding="utf-8"))
            if not (isinstance(v, dict) and isinstance(v.get("db_id"), str) and isinstance(v.get("seq"), int)
                    and isinstance(v.get("total_krw"), (int, float))
                    and isinstance(v.get("days", {}), dict) and isinstance(v.get("months", {}), dict)):
                return "bad"
            return v
        except Exception:  # noqa: BLE001
            return "bad"

    def _write_watermark(self, heartbeat: datetime | None = None, force: bool = False) -> None:
        """Only irreversible spend is written, so no value in the file ever has to go down (COST-R1); every value
        is the larger of the file and the database. Frozen while a recovery lock stands (the file is the evidence),
        unless `force` (the unlock rewrites it from the corrected database)."""
        if self._wm is None:
            return
        with self._wm_lock:
            self._write_watermark_locked(heartbeat, force)

    def _write_watermark_locked(self, heartbeat: datetime | None, force: bool) -> None:
        try:
            now = heartbeat or datetime.now(timezone.utc)
            with self._sf() as s:
                if not force and RECOVERY in self._stored_locks(s):
                    return
                db_id, seq, irr = self._db_state(s, now)
            total, days, months = irr["total"], dict(irr["days"]), dict(irr["months"])
            old = self._read_watermark()
            hb = heartbeat
            if isinstance(old, dict) and not force and old.get("db_id") == db_id:
                seq, total = max(seq, old["seq"]), max(total, float(old["total_krw"]))
                for mine, theirs in ((days, old.get("days", {})), (months, old.get("months", {}))):
                    for key, v in theirs.items():
                        if isinstance(v, (int, float)):
                            mine[key] = max(mine.get(key, 0.0), float(v))
                prev = _parse_time(old.get("heartbeat_at"))
                hb = max(x for x in (hb, prev) if x is not None) if (hb or prev) else None
            cut_day, _ = _kst(now - timedelta(days=RECORD_DAYS - 1))
            keep_months = set(self._irr_months(now))
            data = {"db_id": db_id, "seq": seq, "total_krw": total,
                    "days": {d: v for d, v in sorted(days.items()) if d >= cut_day},
                    "months": {m: v for m, v in sorted(months.items()) if m in keep_months},
                    "heartbeat_at": (hb or datetime.now(timezone.utc)).isoformat()}
            self._wm.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._wm.with_name(f".{self._wm.name}.{uuid.uuid4().hex}.tmp")  # never shared between writers
            try:
                tmp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(tmp, self._wm)
            finally:
                if tmp.exists():
                    tmp.unlink()
        except Exception as e:  # noqa: BLE001 - the next write tries again; startup compares what is there
            log.error(redact(f"cost watermark write failed: {type(e).__name__}: {e}"))

    @staticmethod
    def _irr_months(now: datetime) -> list[str]:
        k = _aware(now).astimezone(KST)
        out, y, m = [], k.year, k.month
        for _ in range(RECORD_MONTHS):
            out.append(f"{y:04d}-{m:02d}")
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        return out

    def heartbeat(self, now: datetime) -> None:
        self._write_watermark(heartbeat=now)

    def startup_check(self, now: datetime) -> list[str]:
        """At bot start: unfinished reservations become 'uncertain'; the database is compared with the outside
        record (COST_RECOVERY on any doubt: paid calls and new buys blocked until /costunlock recovery, PIN); and
        COST_RESTART is set (paid calls only, until /costunlock restart, PIN; C39). Returns the recovery problems."""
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
            wm = self._read_watermark()
            with self._sf() as s:
                db_id, seq, irr = self._db_state(s, now)
                if isinstance(wm, dict):
                    db_days = self._irr_by(s, LLMSpend.kst_date, list(wm.get("days", {})))
                    db_months = self._irr_by(s, LLMSpend.kst_month, list(wm.get("months", {})))
            if wm is None:
                if seq > 0:
                    problems.append("DB 밖 비용 기록 파일이 없음")
            elif wm == "bad":
                problems.append("DB 밖 비용 기록 파일을 읽을 수 없음")
            else:
                if wm["db_id"] != db_id:
                    problems.append("DB 밖 비용 기록이 다른 DB의 것 (DB 교체·복원 의심)")
                else:
                    lost = [k for k, v in wm.get("days", {}).items() if float(v) > db_days.get(k, 0.0) + 0.5]
                    lost += [k for k, v in wm.get("months", {}).items() if float(v) > db_months.get(k, 0.0) + 0.5]
                    if seq < wm["seq"] or irr["total"] + 0.5 < float(wm["total_krw"]) or lost:
                        problems.append(f"DB의 비용 기록이 DB 밖 기록보다 적음 (백업 복원 의심: DB 누적 "
                                        f"{won(irr['total'])}, 기록 {won(float(wm['total_krw']))})")
                hb = _parse_time(wm.get("heartbeat_at"))
                if hb is None or _aware(now) - hb > HEARTBEAT_STALE:
                    problems.append("마지막 생존 기록이 24시간 넘게 지남 (서버 전체 복원 또는 장기 중단 의심)")
        self.set_lock(RESTART, "재시작: 비용 기록 확인 전 유료 AI 호출 잠금", now)
        if problems:
            self.set_lock(RECOVERY, "; ".join(problems), now)
            self._notify("⛔ AI 비용 복구 잠금: " + "; ".join(problems) + "\n유료 AI 호출과 신규 매수를 막았습니다 "
                         "(확인된 무료 호출·매도·손절은 계속). 제공사 콘솔에서 실제 사용액을 확인한 뒤 "
                         "/costunlock recovery (PIN)")
        else:
            self._write_watermark(heartbeat=now)
            try:
                paid_seats = list(self.config().paid_seats)
            except Exception:  # noqa: BLE001
                paid_seats = []
            if paid_seats:  # nothing to confirm while no seat may use a paid provider
                self._notify("🔒 재시작: 유료 AI 호출을 잠갔습니다 (서버 복원과 재시작을 구분할 수 없어서). "
                             "확인된 무료 AI·매매는 계속합니다.\n콘솔 사용액이 /cost 와 같으면 /costunlock restart, 다르면 /costunlock recovery 오늘 이번달 누적 (콘솔 금액, PIN)")
        return problems

    def unlock_recovery(self, now: datetime, amounts: tuple[float, float, float] | None = None) -> tuple[bool, str]:
        """/costunlock recovery (PIN). With a trustworthy outside record (this database's), the spend the
        database lost is put back on its own KST day and month, then the total (COST-R2). Without one (missing,
        unreadable, another database) it stays locked unless `amounts` = (today, this month, cumulative) in KRW,
        read by the user from the provider consoles (COST-R3); amounts only ever raise the sums. Every unlock is
        audited. Lifts COST_RECOVERY and COST_RESTART."""
        wm = self._read_watermark()
        fx = self.config().krw_per_usd
        with self._sf() as s:
            db_id, seq, irr = self._db_state(s, now)
            trusted = isinstance(wm, dict) and wm["db_id"] == db_id
            db_days = self._irr_by(s, LLMSpend.kst_date, list(wm.get("days", {}))) if trusted else {}
            db_months = self._irr_by(s, LLMSpend.kst_month, list(wm.get("months", {}))) if trusted else {}
        if not trusted and amounts is None:
            why = ("DB 밖 비용 기록이 없거나 읽을 수 없음" if not isinstance(wm, dict)
                   else "DB 밖 비용 기록이 다른 DB의 것")
            return False, (f"복구 잠금을 풀지 않았습니다: {why}. 각 제공사 콘솔에서 확인한 사용액을 원화로 넣어 주세요 "
                           f"(1달러 = {fx:,.0f}원으로 환산):\n/costunlock recovery 오늘 이번달 누적  예) /costunlock "
                           f"recovery 1200 35000 210000")
        today, month = _kst(now)
        corrections: list[tuple[str, str, float]] = []
        add_day: dict[str, float] = {}
        add_month: dict[str, float] = {}
        if trusted:
            for d, v in wm.get("days", {}).items():
                diff = float(v) - db_days.get(d, 0.0)
                if diff > 0.5:
                    corrections.append((d, d[:7], diff))
                    add_day[d] = add_day.get(d, 0.0) + diff
                    add_month[d[:7]] = add_month.get(d[:7], 0.0) + diff
            for m, v in wm.get("months", {}).items():
                diff = float(v) - (db_months.get(m, 0.0) + add_month.get(m, 0.0))
                if diff > 0.5:
                    corrections.append(("", m, diff))
                    add_month[m] = add_month.get(m, 0.0) + diff
            diff = float(wm["total_krw"]) - (irr["total"] + sum(c[2] for c in corrections))
            if diff > 0.5:
                corrections.append(("", "", diff))
        if amounts is not None:
            with self._sf() as s:
                cur_day = self._irr_by(s, LLMSpend.kst_date, [today]).get(today, 0.0) + add_day.get(today, 0.0)
                cur_month = (self._irr_by(s, LLMSpend.kst_month, [month]).get(month, 0.0)
                             + add_month.get(month, 0.0))
            cur_total = irr["total"] + sum(c[2] for c in corrections)
            a_day, a_month, a_total = (float(x) for x in amounts)
            d1 = max(a_day - cur_day, 0.0)
            d2 = max(a_month - (cur_month + d1), 0.0)
            d3 = max(a_total - (cur_total + d1 + d2), 0.0)
            corrections += [c for c in ((today, month, d1), ("", month, d2), ("", "", d3)) if c[2] > 0.5]
        for day, mo, krw in corrections:
            self._record(now, "restore_correction", "-", krw / fx, krw, fx, "correction", kst=(day, mo))
        with self._lock, self._sf() as s:
            if isinstance(wm, dict) and trusted:
                set_kv(s, SEQ_KEY, max(int(get_kv(s, SEQ_KEY) or 0), int(wm["seq"])))
            locks = self._stored_locks(s)
            locks.pop(RECOVERY, None)
            locks.pop(RESTART, None)
            set_kv(s, LOCKS_KEY, locks)
            audit = get_kv(s, AUDIT_KEY) if isinstance(get_kv(s, AUDIT_KEY), list) else []
            audit.append({"at": _aware(now).isoformat(), "trusted_record": trusted,
                          "amounts": [round(float(x)) for x in amounts] if amounts is not None else None,
                          "corrections": [[d, m, round(k, 2)] for d, m, k in corrections]})
            set_kv(s, AUDIT_KEY, audit[-50:])
            s.commit()
        self._write_watermark(heartbeat=now, force=True)
        put_back = sum(c[2] for c in corrections)
        log.warning(redact(f"cost recovery unlocked by the user: trusted={trusted} amounts={amounts} "
                           f"put back {put_back:.0f} KRW"))
        note = (f"사라진 지출 {won(put_back)}을 날짜·월별 복원 보정으로 다시 넣었습니다." if put_back > 0.5
                else "보정할 차이는 없습니다.")
        return True, "AI 비용 복구 잠금을 해제했습니다 (재시작 확인 포함). " + note

    def _notify(self, text: str) -> None:
        if self.notifier is None:
            log.warning(redact(text))
            return
        try:
            self.notifier.send(redact(text))
        except Exception as e:  # noqa: BLE001
            log.warning(redact(f"cost alert failed: {type(e).__name__}"))
