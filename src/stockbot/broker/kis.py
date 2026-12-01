"""KIS (Korea Investment & Securities) US-stock broker.

Read side: quote, positions, cash, check. Order side: place (limit orders only), ccnl sync, cancel on
expiry, lost-response reconciliation.

Order row status machine (rows with broker == self.name):
    staged/executing (claimed) -> sending (committed BEFORE the POST) -> open | rejected | unknown
    open -> filled | cancelling -> expired/filled
    unknown -> open/filled (adopted from ccnl) | stays unknown + manual-cleanup alert after its session
               (| rejected "미접수 확인" only when AUTO_CLOSE_UNMATCHED is True)
    open/cancelling of the just-closed session -> filled | expired (day orders), or unknown when the
               order never appeared in ccnl
An order whose outcome is unknown is NEVER re-sent, and blocks new orders on its ticker.
Orders are identified by (order date, odno): KIS order numbers are only unique per date.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from stockbot.broker.base import OrderResult, Quote
from stockbot.broker.kis_client import (
    KisApiError, KisAuthError, KisClient, KisError, KisRateLimited, KisSchemaError, KisTimeout, KisTransientError,
)
from stockbot.broker.kis_parse import (
    KisFill, parse_fills, parse_order_date, parse_order_odno, parse_positions, parse_quote, parse_usd_cash,
)
from stockbot.broker.kis_symbols import kis_symbol, order_exchange, quote_exchange
from stockbot.market_calendar import (
    KST, NY, Session, is_market_open, is_trading_day, previous_trading_day, trading_session,
)
from stockbot.models import OrderRow
from stockbot.orders_store import aware_utc, naive_utc, row_from_intent
from stockbot.risk.guards import FillRecord, check_quote
from stockbot.risk.portfolio import PositionView
from stockbot.risk.rules import OrderIntent
from stockbot.secrets_filter import redact
from stockbot.settings_store import set_kv

log = logging.getLogger(__name__)

QUOTE_PATH = "/uapi/overseas-price/v1/quotations/price"
BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
PRESENT_PATH = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
CANCEL_PATH = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
CCNL_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
TR_BUY, TR_SELL, TR_CANCEL, TR_CCNL = "TTTT1002U", "TTTT1006U", "TTTT1004U", "TTTS3035R"
CACHE_TTL_S = 30.0

UNKNOWN_MSG = "응답 유실 — 확인 중"
NOT_RECEIVED_MSG = "미접수 확인"
MANUAL_MSG = "주문 결과 확인 불가 — 앱에서 확인 후 수동 정리 필요"
# Time zone of ccnl ord_dt/ord_tmd and of the ccnl date-range params. The brief says KST; unverified
# until checked on the KIS mock server (Task 9). Every ccnl date/time use goes through this constant.
ORD_TZ = KST
# Close an unknown order that never showed up in ccnl as "미접수 확인" after its session? Off until the
# ccnl date/time semantics are verified: a wrong miss would unblock a ticker while a real order exists.
AUTO_CLOSE_UNMATCHED = False
UNRESOLVED = ("open", "cancelling", "unknown")
# statuses whose recorded fills count (an order that went 'unknown' after a partial fill keeps its fill_qty)
FILL_STATUSES = ("filled", "expired", "open", "cancelling", "unknown")
# KIS stamps ord_tmd with its own clock; allow a little skew against our send time
SEND_TIME_TOLERANCE = timedelta(seconds=30)
# ccnl may lag right after the close: wait a bit before declaring an unknown order "not received"
UNKNOWN_GRACE = timedelta(minutes=15)
# window around a session used to place an HHMMSS ord_tmd on the right KST calendar date
SESSION_MARGIN = timedelta(hours=1)


def limit_price(side: str, last: float) -> float:
    """Marketable limit: buy ceil(last x 1.005), sell floor(last x 0.995); 2 decimals (4 below $1)."""
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be buy or sell, got {side!r}")
    buy = side == "buy"
    raw = Decimal(str(last)) * (Decimal("1.005") if buy else Decimal("0.995"))
    return float(_tick(raw, up=buy))


def _tick(value: Decimal, up: bool) -> Decimal:
    """Round to a valid US price tick (0.01 at/above $1, 0.0001 below), up or down."""
    step = Decimal("0.01") if value >= 1 else Decimal("0.0001")
    return value.quantize(step, rounding=ROUND_CEILING if up else ROUND_FLOOR)


def _fields(message: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (message or "").split(";"):
        k, sep, v = part.partition("=")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


def odno_of(row: OrderRow) -> str | None:
    """KIS order number stored on the row (message 'ODNO=<odno>;ODT=<YYYYMMDD>[;AVG=<avg>]'), or None."""
    msg = row.message or ""
    if not msg.startswith("ODNO="):
        return None
    return _fields(msg).get("ODNO") or None


def odt_of(row: OrderRow) -> str | None:
    """KIS order date (YYYYMMDD, ORD_TZ) stored with the order number, or None."""
    msg = row.message or ""
    if not msg.startswith("ODNO="):
        return None
    return _fields(msg).get("ODT") or None


def _avg_of(message: str | None) -> float | None:
    v = _fields(message).get("AVG")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _sent_of(message: str | None) -> datetime | None:
    v = _fields(message).get("SENT")
    try:
        ts = datetime.fromisoformat(v) if v else None
    except ValueError:
        return None
    return aware_utc(ts)


def _odno_msg(odno: str, odt: str, avg: float | None) -> str:
    return f"ODNO={odno};ODT={odt}" + (f";AVG={avg!r}" if avg is not None else "")


def _session_for(t: datetime) -> Session:
    """The latest US session that opened at or before t."""
    d = t.astimezone(NY).date()
    if is_trading_day(d):
        s = trading_session(d)
        if t >= s.open_kst:
            return s
    return trading_session(previous_trading_day(d))


def _fill_dt(f: KisFill) -> datetime:
    """Full order timestamp of a ccnl row (its own ord_dt + ord_tmd, in ORD_TZ)."""
    d = datetime.strptime(f.ord_dt, "%Y%m%d").date()
    return datetime.combine(d, f.ord_time, tzinfo=ORD_TZ)


def _ccnl_dates(sess: Session) -> tuple[date, date]:
    """ccnl date range (ORD_TZ calendar dates) covering exactly one session."""
    return sess.open_kst.astimezone(ORD_TZ).date(), sess.close_kst.astimezone(ORD_TZ).date()


def _guard_for(e: BaseException) -> str:
    if isinstance(e, KisAuthError):
        return "KIS_AUTH"
    if isinstance(e, KisSchemaError):
        return "KIS_SCHEMA"
    if isinstance(e, KisRateLimited):
        return "KIS_RATE"
    if isinstance(e, KisTimeout):
        return "KIS_TIMEOUT"
    if isinstance(e, KisTransientError):
        return "KIS_TRANSIENT"
    if isinstance(e, KisApiError):
        return "KIS_API"
    return "KIS_ERROR"


@dataclass
class CheckReport:
    ok: bool
    lines: list[str] = field(default_factory=list)
    at: datetime | None = None
    error: Exception | None = None  # the KIS error that failed the check, if any


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class KisBroker:
    def __init__(self, client: KisClient, session_factory, notifier, name: str,
                 *, now_fn: Callable[[], datetime] = _utc_now):
        self.client = client
        self._session_factory = session_factory
        self._notifier = notifier
        self.name = name
        self._now = now_fn
        self._lock = threading.Lock()
        self._pos_cache: tuple[float, dict[str, PositionView]] | None = None
        self._cash_cache: tuple[float, float] | None = None
        self._order_lock = threading.RLock()  # one order-side operation at a time in this process
        self._alerted: set[tuple] = set()

    def _t(self) -> float:
        return self._now().timestamp()

    def get_quote(self, ticker: str) -> Quote:
        ex, sym = order_exchange(ticker), kis_symbol(ticker)
        if ex is None or sym is None:
            raise KisError(f"KIS 거래소 코드 없음: {ticker}")
        body, _ = self.client.get(
            QUOTE_PATH, self.client.tr("HHDFS00000300"),
            {"AUTH": "", "EXCD": quote_exchange(ex), "SYMB": sym})
        return parse_quote(body, ticker, self._now())

    def positions(self) -> dict[str, PositionView]:
        with self._lock:
            now = self._t()
            if self._pos_cache and now - self._pos_cache[0] < CACHE_TTL_S:
                return dict(self._pos_cache[1])
            # live NASD covers all of the US; mock NASD is Nasdaq only, so ask each exchange
            exchanges = ("NASD", "NYSE", "AMEX") if self.client.env == "mock" else ("NASD",)
            rows: list[dict] = []
            for ex in exchanges:  # any failure aborts the whole call: never a partial portfolio
                rows.extend(self.client.get_all(
                    BALANCE_PATH, self.client.tr("TTTS3012R"),
                    {"CANO": self.client.cano, "ACNT_PRDT_CD": self.client.acnt_prdt_cd,
                     "OVRS_EXCG_CD": ex, "TR_CRCY_CD": "USD",
                     "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}))
            pos = parse_positions(rows)
            self._pos_cache = (now, pos)
            return dict(pos)

    def cash(self) -> float:
        with self._lock:
            now = self._t()
            if self._cash_cache and now - self._cash_cache[0] < CACHE_TTL_S:
                return self._cash_cache[1]
            body, _ = self.client.get(
                PRESENT_PATH, self.client.tr("CTRP6504R"),
                {"CANO": self.client.cano, "ACNT_PRDT_CD": self.client.acnt_prdt_cd,
                 "WCRC_FRCR_DVSN_CD": "02", "NATN_CD": "840", "TR_MKET_CD": "00", "INQR_DVSN_CD": "00"})
            usd = parse_usd_cash(body)
            self._cash_cache = (now, usd)
            return usd

    def invalidate(self) -> None:
        """Drop cached positions and cash (call after fills)."""
        with self._lock:
            self._pos_cache = None
            self._cash_cache = None

    def equity(self) -> float:
        return self.cash() + sum(p.value for p in self.positions().values())

    def check(self, now: datetime) -> CheckReport:
        lines: list[str] = []
        try:
            self.client.token()
            lines.append("토큰 OK")
            lines.append(f"보유 {len(self.positions())}종목")
            lines.append(f"달러 현금 ${self.cash():,.2f}")
            q = self.get_quote("AAPL")
            lines.append(f"AAPL 시세 ${q.price:,.2f}")
        except KisError as e:
            lines.append(redact(str(e)))
            return CheckReport(ok=False, lines=lines, at=now, error=e)
        with self._session_factory() as s:
            set_kv(s, "kis_check_ok", {"env": self.name, "at": now.isoformat()})
            s.commit()
        return CheckReport(ok=True, lines=lines, at=now)

    # ------------------------------------------------------------ alerts
    def _alert(self, key: tuple, text: str) -> None:
        """At most one delivered alert per key per process; a failed send is retried on the next call.
        A failing notifier never breaks order handling."""
        if key in self._alerted:
            return
        if self._notifier is None:
            self._alerted.add(key)
            return
        try:
            delivered = self._notifier.send(redact(text)) is not False  # False = not delivered: retry later
        except Exception as e:
            log.warning(redact(f"KIS alert failed: {type(e).__name__}"))
            return
        if delivered:
            self._alerted.add(key)

    # ------------------------------------------------------------ order rows
    @staticmethod
    def _result(r: OrderRow) -> OrderResult:
        msg, guard = r.message or "", r.guard_code
        if r.status in ("staged", "executing", "sending"):
            status = "deferred"
        elif r.status == "unknown":
            status, msg, guard = "deferred", UNKNOWN_MSG, "KIS_UNKNOWN"
        elif r.status == "cancelling":
            status = "open"
        else:
            status = r.status
        return OrderResult(status=status, fill_price=r.fill_price, fill_qty=r.fill_qty or 0, order_id=r.id,
                           ticker=r.ticker, side=r.side, message=msg, guard=guard)

    def _claim(self, intent: OrderIntent) -> int | None:
        """Atomically move the order to 'executing' (compare-and-set). Returns the row id if we own it."""
        with self._session_factory() as s:
            row = s.execute(select(OrderRow).where(
                OrderRow.idempotency_key == intent.idempotency_key)).scalar_one_or_none()
            if row is None:
                row = row_from_intent(intent, "executing", False, self.name)
                s.add(row)
                try:
                    s.commit()
                except IntegrityError:
                    return None
                return row.id
            res = s.execute(update(OrderRow).where(OrderRow.id == row.id, OrderRow.status == "staged")
                            .values(status="executing", broker=self.name))
            s.commit()
            return row.id if res.rowcount == 1 else None

    def _finish(self, oid: int, **values) -> OrderResult:
        with self._session_factory() as s:
            row = s.get(OrderRow, oid)
            for k, v in values.items():
                setattr(row, k, v)
            s.commit()
            return self._result(row)

    def _reject(self, oid: int, message: str, guard: str | None) -> OrderResult:
        return self._finish(oid, status="rejected", message=redact(message), guard_code=guard)

    # ------------------------------------------------------------ place
    def place(self, intent: OrderIntent, now: datetime,
              pre_send_check: Callable[[OrderIntent, float], str | tuple[str, str] | None] | None = None,
              ) -> OrderResult:
        """Send one limit order for this intent, at most once ever (idempotency key + 'sending' commit).

        pre_send_check(intent, price) runs right before the POST with the final limit price; a returned
        reason string (or a (guard, reason) tuple) refuses the order and nothing is sent.
        """
        with self._order_lock:
            oid = self._claim(intent)
            if oid is None:
                with self._session_factory() as s:
                    row = s.execute(select(OrderRow).where(
                        OrderRow.idempotency_key == intent.idempotency_key)).scalar_one()
                    return self._result(row)
            try:
                return self._place_claimed(oid, intent, now, pre_send_check)
            except Exception as e:  # never leave the row 'executing'/'sending' behind
                log.error(redact(f"KIS place failed for order #{oid}: {type(e).__name__}: {e}"))
                return self._fail_safe(oid, e)

    def _fail_safe(self, oid: int, e: Exception) -> OrderResult:
        unknown = False
        with self._session_factory() as s:
            row = s.get(OrderRow, oid)
            if row.status == "executing":  # 'sending' is committed before any POST: nothing was sent
                row.status, row.guard_code = "rejected", _guard_for(e)
                row.message = redact(f"주문 처리 오류 (미전송): {type(e).__name__}: {e}")
            elif row.status == "sending":  # the POST may have gone out: never re-send, reconcile instead
                row.status, unknown = "unknown", True
            s.commit()
            res = self._result(row)
            ticker, side, qty = row.ticker, row.side, row.qty
        if unknown:
            self._alert_unknown(oid, ticker, side, qty)
        return res

    def _alert_unknown(self, oid: int, ticker: str, side: str, qty: int) -> None:
        side_ko = "매수" if side == "buy" else "매도"
        self._alert(("unknown", oid), f"⚠️ {ticker} {side_ko} {qty}주 주문 #{oid}: 응답 유실 — 다시 보내지 않고 "
                                      f"체결 조회로 확인합니다. 확인될 때까지 이 종목 신규 주문 보류")

    def _place_claimed(self, oid: int, intent: OrderIntent, now: datetime, pre_send_check) -> OrderResult:
        t, side, qty = intent.ticker, intent.side, intent.qty
        with self._session_factory() as s:
            row = s.get(OrderRow, oid)
            stored = (row.ticker, row.side, row.qty)
        if stored != (t, side, qty):  # the stored order is the one we answer for: never send something else
            return self._reject(oid, f"주문 내용 불일치 (저장 {stored}, 요청 {(t, side, qty)})", "KIS_INTENT_MISMATCH")
        if not is_market_open(now):  # no reservation orders: retry on a later run, nothing sent
            return self._finish(oid, status="staged", message="장이 닫혀 있어 주문 보류")
        with self._session_factory() as s:
            blocking = s.execute(select(OrderRow.id).where(
                OrderRow.broker == self.name, OrderRow.ticker == t, OrderRow.id != oid,
                OrderRow.status.in_(("unknown", "sending")))).first()
        if blocking:
            return self._reject(oid, f"{t}: 응답 유실 주문 #{blocking[0]} 확인 전이라 신규 주문 보류",
                                "KIS_UNKNOWN_PENDING")
        ex, sym = order_exchange(t), kis_symbol(t)
        if ex is None or sym is None:
            res = self._reject(oid, f"KIS 거래소 코드 없음: {t} (실전 주문 대상 아님)", "KIS_NO_SYMBOL")
            self._alert(("no_symbol", t), f"⚠️ {t}: KIS 거래소 코드가 없어 실전 주문에서 제외합니다")
            return res
        if qty < 1:
            return self._reject(oid, f"주문 수량 오류: {qty}", "KIS_BAD_QTY")
        try:
            q = self.get_quote(t)
        except Exception as e:
            return self._reject(oid, f"시세 조회 실패: {e}", _guard_for(e))
        trip = check_quote(q.price, q.ts, now, q.prev_close)
        if trip:
            return self._reject(oid, trip.message, trip.code)
        buy = side == "buy"
        last = Decimal(str(q.price))
        tick = Decimal(str(limit_price(side, q.price)))
        if intent.limit_price is not None:  # an explicit limit (e.g. rebuy): never pay more / take less
            cap = _tick(Decimal(str(intent.limit_price)), up=not buy)  # buy limit floored, sell limit ceiled
            if (buy and last > cap) or (not buy and last < cap):
                return self._reject(oid, f"지정가 ${cap} 미도달 (현재 ${q.price})", "KIS_LIMIT_NOT_REACHED")
            tick = min(tick, cap) if buy else max(tick, cap)
        price_str = str(_tick(tick, up=buy))  # already on a tick: this only fixes the decimals shown
        price = float(price_str)  # exactly what is sent, checked and stored
        if price <= 0:
            return self._reject(oid, f"지정가 계산 오류: {price_str}", "BAD_QUOTE")
        avg = None
        if side == "sell":
            try:
                pos = self.positions().get(sym)
            except Exception as e:
                return self._reject(oid, f"잔고 조회 실패: {e}", _guard_for(e))
            if pos is None or pos.qty < qty:
                return self._reject(oid, f"보유 수량 부족: {t} 보유 {pos.qty if pos else 0}주 < 매도 {qty}주",
                                    "KIS_NO_POSITION")
            avg = pos.avg_price
        # last check, after every KIS lookup (a /stop or pause may land while they run); nothing else before POST
        if pre_send_check is not None:
            try:
                refusal = pre_send_check(intent, price)
            except Exception as e:
                refusal = (_guard_for(e), f"주문 전 점검 실패: {e}")
            if refusal:
                guard, reason = refusal if isinstance(refusal, tuple) else ("PRE_SEND", refusal)
                return self._reject(oid, str(reason), guard)
        # commit 'sending' BEFORE the POST: a crash from here on can only ever become 'unknown'
        sent = self._now().astimezone(timezone.utc)  # actual send time (the caller's now may be stale)
        with self._session_factory() as s:
            moved = s.execute(update(OrderRow).where(OrderRow.id == oid, OrderRow.status == "executing").values(
                status="sending", limit_price=price, guard_code=None,
                message=f"SENT={sent.isoformat()}" + (f";AVG={avg!r}" if avg is not None else "")))
            s.commit()
        if moved.rowcount != 1:  # someone else changed the row: do not send
            with self._session_factory() as s:
                return self._result(s.get(OrderRow, oid))
        body = {
            "CANO": self.client.cano, "ACNT_PRDT_CD": self.client.acnt_prdt_cd, "OVRS_EXCG_CD": ex,
            "PDNO": sym, "ORD_QTY": str(qty), "OVRS_ORD_UNPR": price_str, "CTAC_TLNO": "",
            "MGCO_APTM_ODNO": "", "SLL_TYPE": "00" if side == "sell" else "", "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",
        }
        try:
            data = self.client.post(ORDER_PATH, self.client.tr(TR_BUY if side == "buy" else TR_SELL), body)
        except KisApiError as e:  # explicit rt_cd != 0 with a msg_cd: definitely not accepted
            res = self._reject(oid, f"KIS 주문 거절 [{e.msg_cd}] {e.msg}", "KIS_API")
        except KisAuthError as e:  # explicit auth failure code: not accepted
            res = self._reject(oid, f"KIS 인증 오류로 주문 거절: {e}", "KIS_AUTH")
        except KisTransientError as e:  # post() turns send-side trouble into KisTimeout: this one is the
            # token lookup BEFORE the request, so nothing was sent
            res = self._reject(oid, f"KIS 일시 오류로 주문 미전송: {e}", "KIS_TRANSIENT")
        except Exception as e:  # KisTimeout, rate limit, anything else: the outcome is unknown
            log.warning(redact(f"KIS order #{oid} outcome unknown: {type(e).__name__}: {e}"))
            res = self._finish(oid, status="unknown")
        else:
            odno = parse_order_odno(data)
            if odno:
                odt = parse_order_date(data)
                # logged before the DB write so the order number survives a failing write
                log.info(redact(f"KIS order #{oid} accepted: ODNO={odno} ODT={odt} {t} {side} {qty} @ {price_str}"))
                if odt:
                    res = self._finish(oid, status="open", message=_odno_msg(odno, odt, avg))
                else:
                    # Do not manufacture a date from an unverified KIS timezone. Preserve the ODNO for
                    # the operator, but require reconciliation/manual confirmation before further orders.
                    res = self._finish(oid, status="unknown", message=_odno_msg(odno, "", avg)
                                       + f";SENT={sent.isoformat()}")
            else:
                log.warning(redact(f"KIS order #{oid}: success answer without ODNO; outcome unknown"))
                res = self._finish(oid, status="unknown")
        if res.guard == "KIS_UNKNOWN":
            self._alert_unknown(oid, t, side, qty)
        self.invalidate()
        return res

    # ------------------------------------------------------------ startup
    def mark_interrupted(self) -> int:
        """Recover claims before sending separately from possibly transmitted orders. Never resend here."""
        with self._order_lock:
            with self._session_factory() as s:
                rows = s.execute(select(OrderRow).where(OrderRow.broker == self.name,
                                                        OrderRow.status.in_(("executing", "sending")))).scalars().all()
                for r in rows:
                    if r.status == "executing":
                        r.status, r.guard_code = "rejected", "INTERRUPTED_BEFORE_SEND"
                        r.message = "재시작 복구: 전송 전 중단된 주문 (미전송, 자동 재전송 안 함)"
                    else:
                        r.status = "unknown"
                s.commit()
                info = [(r.id, r.ticker, r.side, r.qty) for r in rows if r.status == "unknown"]
            for oid, t, side, qty in info:
                self._alert_unknown(oid, t, side, qty)
            return len(rows)

    # ------------------------------------------------------------ sync
    def _ccnl_params(self, start: str, end: str) -> dict:
        mock = self.client.env == "mock"
        return {
            "CANO": self.client.cano, "ACNT_PRDT_CD": self.client.acnt_prdt_cd,
            "PDNO": "" if mock else "%", "ORD_STRT_DT": start, "ORD_END_DT": end,
            "SLL_BUY_DVSN": "00", "CCLD_NCCS_DVSN": "00", "OVRS_EXCG_CD": "" if mock else "%",
            "SORT_SQN": "DS", "ORD_DT": "", "ORD_GNO_BRNO": "", "ODNO": "",
            "CTX_AREA_FK200": "", "CTX_AREA_NK200": "",
        }

    def session_orders(self, now: datetime) -> list[KisFill]:
        """Every KIS order (inquire-ccnl) of the current or just-closed session. Raises on failure."""
        start, end = _ccnl_dates(_session_for(now))
        raw = self.client.get_all(CCNL_PATH, self.client.tr(TR_CCNL),
                                  self._ccnl_params(start.strftime("%Y%m%d"), end.strftime("%Y%m%d")),
                                  list_key="output")
        return parse_fills(raw)

    def process_open_orders(self, now: datetime, allow_buys: bool = True) -> list[OrderResult]:
        """One inquire-ccnl over the current (or just-closed) session, then: record fills, finish orders,
        cancel expired remainders, reconcile unknowns; after the session close + grace, finalise the
        session's open/cancelling orders (KIS US orders are day orders).

        The ccnl range always covers exactly one session (never widened for old rows: that would end in
        page truncation and a permanent error). Orders it cannot cover become 'unknown' + manual alert.
        KIS is the truth for orders already sent, so fills are recorded whatever allow_buys says.
        A failing ccnl query raises (nothing changed). Returns results for rows that changed.
        """
        with self._order_lock:
            with self._session_factory() as s:
                if s.execute(select(OrderRow.id).where(OrderRow.broker == self.name,
                                                       OrderRow.status.in_(UNRESOLVED))).first() is None:
                    return []
            cur = _session_for(now)
            start, end = _ccnl_dates(cur)
            start_s, end_s = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
            raw = self.client.get_all(CCNL_PATH, self.client.tr(TR_CCNL), self._ccnl_params(start_s, end_s),
                                      list_key="output")
            fills = parse_fills(raw)
            by_key: dict[tuple[str, str], KisFill] = {}
            for f in fills:
                if (f.ord_dt, f.odno) in by_key:
                    raise KisSchemaError("KIS ccnl lists the same order (date, odno) twice")
                by_key[(f.ord_dt, f.odno)] = f
            closed = now > cur.close_kst + UNKNOWN_GRACE
            alerts: list[tuple[tuple, str]] = []
            to_cancel: list[tuple[int, str, str, int]] = []
            changed: list[OrderResult] = []
            filled_changed = False
            with self._session_factory() as s:
                rows = s.execute(select(OrderRow).where(OrderRow.broker == self.name,
                                                        OrderRow.status.in_(UNRESOLVED))
                                 .order_by(OrderRow.id)).scalars().all()
                linked: set[tuple[str, str]] = set()
                linked_undated: set[str] = set()  # defensive: rows with an odno but no date exclude it everywhere
                for lr in s.execute(select(OrderRow).where(OrderRow.broker == self.name,
                                                           OrderRow.message.like("ODNO=%"))).scalars():
                    o, d = odno_of(lr), odt_of(lr)
                    if o and d:
                        linked.add((d, o))
                    elif o:
                        linked_undated.add(o)
                for r in rows:
                    before = (r.status, r.fill_qty)
                    if r.status == "unknown":
                        self._reconcile_unknown(r, fills, by_key, linked, linked_undated, cur, closed, alerts)
                    if r.status in ("open", "cancelling"):
                        odno, odt = odno_of(r), odt_of(r)
                        f = by_key.get((odt, odno)) if odno and odt else None
                        if f is not None:
                            self._apply_fill(r, f, now, closed, alerts)
                            if (r.status == "open" and f.remaining_qty > 0 and r.expires_at is not None
                                    and naive_utc(now) > r.expires_at and is_market_open(now)):
                                to_cancel.append((r.id, r.ticker, odno, f.remaining_qty))
                        elif closed or not odno or not odt or odt < start_s:
                            # its session is over (or not covered by this ccnl) and KIS never showed it
                            r.status = "unknown"
                            self._manual(r, alerts)
                    if (r.status, r.fill_qty) != before:
                        filled_changed = filled_changed or r.fill_qty != before[1]
                        changed.append(self._result(r))
                s.commit()
            for key, text in alerts:
                self._alert(key, text)
            if filled_changed:
                self.invalidate()
            for oid, t, odno, remaining in to_cancel:
                res = self._cancel(oid, t, odno, remaining)
                if res is not None:
                    changed = [c for c in changed if c.order_id != oid] + [res]
            return changed

    @staticmethod
    def _manual(r: OrderRow, alerts: list) -> None:
        alerts.append((("unknown_manual", r.id),
                       f"⚠️ {r.ticker} {'매수' if r.side == 'buy' else '매도'} {r.qty}주 주문 #{r.id}: {MANUAL_MSG} "
                       f"(이 종목 신규 주문 보류 유지)"))

    def _reconcile_unknown(self, r: OrderRow, fills: list[KisFill], by_key: dict, linked: set,
                           linked_undated: set, cur: Session, closed: bool, alerts: list) -> None:
        odno, odt = odno_of(r), odt_of(r)
        if odno and odt:  # an order we knew but lost track of: only its own (date, odno) brings it back
            if (odt, odno) in by_key:
                r.status = "open"
            else:
                self._manual(r, alerts)
            return
        sent, sym = _sent_of(r.message), kis_symbol(r.ticker)
        if sent is None or sym is None:  # cannot match safely: stay unknown (ticker stays blocked)
            self._manual(r, alerts)
            return
        sess = _session_for(sent)
        if sess.open_kst != cur.open_kst:  # its session is not covered by this ccnl: never guess
            self._manual(r, alerts)
            return
        cands = []
        for f in fills:
            if (f.is_amendment or (f.ord_dt, f.odno) in linked or f.odno in linked_undated
                    or f.ticker != sym or f.side != r.side or f.ord_qty != r.qty):
                continue
            if sent - SEND_TIME_TOLERANCE <= _fill_dt(f) <= sess.close_kst + SESSION_MARGIN:
                cands.append(f)
        if len(cands) == 1:
            c = cands[0]
            r.status, r.message = "open", _odno_msg(c.odno, c.ord_dt, _avg_of(r.message))
            linked.add((c.ord_dt, c.odno))
            alerts.append((("unknown_adopted", r.id),
                           f"ℹ️ {r.ticker} 응답 유실 주문 #{r.id}: 주문번호 {c.odno}({c.ord_dt})로 접수 확인"))
        elif len(cands) > 1:
            alerts.append((("unknown_ambiguous", r.id),
                           f"⚠️ {r.ticker} 응답 유실 주문 #{r.id}: 체결 조회에 맞는 후보가 {len(cands)}건이라 "
                           f"자동 연결하지 않음 — 직접 확인 필요 (이 종목 신규 주문 보류 유지)"))
        elif closed:
            if AUTO_CLOSE_UNMATCHED:
                r.status, r.message, r.guard_code = "rejected", NOT_RECEIVED_MSG, "KIS_NOT_RECEIVED"
                alerts.append((("unknown_rejected", r.id),
                               f"⚠️ {r.ticker} 응답 유실 주문 #{r.id}: 장 마감 후에도 체결 조회에 없어 미접수로 닫습니다"))
            else:
                self._manual(r, alerts)

    def _apply_fill(self, r: OrderRow, f: KisFill, now: datetime, closed: bool, alerts: list) -> None:
        if f.ticker != kis_symbol(r.ticker) or f.side != r.side or f.ord_qty != r.qty:
            # the stored link is wrong: never act on someone else's order
            r.status = "unknown"
            alerts.append((("ccnl_mismatch", r.id),
                           f"⚠️ 주문 #{r.id} {r.ticker}: 체결 조회 내용이 주문과 다름 "
                           f"(KIS {f.ticker} {f.side} {f.ord_qty}주) — 반영하지 않음. {MANUAL_MSG}"))
            return
        if f.filled_qty > 0:
            r.fill_qty, r.fill_price, r.commission = f.filled_qty, f.avg_price, 0.0
            if r.filled_at is None:
                r.filled_at = naive_utc(now)
            avg = _avg_of(r.message)
            if r.side == "sell" and avg is not None:
                r.realized_pnl = (f.avg_price - avg) * f.filled_qty
        if f.filled_qty >= r.qty:
            r.status = "filled"
        elif (r.status == "cancelling" and f.remaining_qty == 0) or closed:
            # cancel resolved, or the session (day order) is over: keep only the filled part
            r.status = "expired"

    def _cancel(self, oid: int, ticker: str, odno: str, remaining: int) -> OrderResult | None:
        ex, sym = order_exchange(ticker), kis_symbol(ticker)
        if ex is None or sym is None:
            return None
        body = {
            "CANO": self.client.cano, "ACNT_PRDT_CD": self.client.acnt_prdt_cd, "OVRS_EXCG_CD": ex,
            "PDNO": sym, "ORGN_ODNO": odno, "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": str(remaining),
            "OVRS_ORD_UNPR": "0", "MGCO_APTM_ODNO": "", "ORD_SVR_DVSN_CD": "0",
        }
        try:
            self.client.post(CANCEL_PATH, self.client.tr(TR_CANCEL), body)
        except KisTimeout:
            pass  # the cancel may or may not have landed: 'cancelling', ccnl decides (never assume)
        except Exception as e:  # explicit refusal (or anything else): stay open, retry on the next sync
            self._alert(("cancel_failed", oid),
                        f"⚠️ {ticker} 주문 #{oid} 미체결분 취소 실패: {type(e).__name__}: {e} — 다음 동기화에서 재시도")
            return None
        with self._session_factory() as s:
            moved = s.execute(update(OrderRow).where(OrderRow.id == oid, OrderRow.status == "open")
                              .values(status="cancelling"))
            s.commit()
            return self._result(s.get(OrderRow, oid)) if moved.rowcount == 1 else None

    # ------------------------------------------------------------ fills / pnl
    def fills_since(self, since: datetime) -> list[FillRecord]:
        with self._session_factory() as s:
            rows = s.execute(select(OrderRow).where(
                OrderRow.broker == self.name, OrderRow.status.in_(FILL_STATUSES), OrderRow.fill_qty > 0,
                OrderRow.filled_at.is_not(None), OrderRow.filled_at >= naive_utc(since))
                .order_by(OrderRow.filled_at, OrderRow.id)).scalars().all()
        return [FillRecord(ticker=r.ticker, side=r.side, qty=r.fill_qty, price=r.fill_price,
                           filled_at=aware_utc(r.filled_at)) for r in rows]

    def realized_pnls(self) -> list[float]:
        with self._session_factory() as s:
            return [p for p in s.execute(select(OrderRow.realized_pnl).where(
                OrderRow.broker == self.name, OrderRow.side == "sell", OrderRow.status.in_(FILL_STATUSES),
                OrderRow.realized_pnl.is_not(None)).order_by(OrderRow.filled_at, OrderRow.id)).scalars()]
