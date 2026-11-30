"""Hard money limits for real-money (KIS live) orders (spec 5.2).

Read ONLY from environment Settings (STOCKBOT_LIVE_MAX_*), never from RuntimeConfig or the DB, so nothing
changeable from the web page or Telegram can raise them. A missing or nonsensical value makes the limits
incomplete, which closes the live gate (broker/live_gate.py).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import or_, select

from stockbot.market_calendar import KST, NY, Session, trading_session
from stockbot.models import OrderRow
from stockbot.orders_store import aware_utc, naive_utc
from stockbot.risk.rules import OrderIntent

# statuses of an order that has (or may have) reached KIS: counted at qty x limit_price
SENT_STATUSES = ("sending", "open", "cancelling", "unknown", "filled")
# a day order closed with a remainder: only its filled part was bought
PARTIAL_STATUSES = ("expired",)
# a row created up to this long after the close still belongs to the session (clock/ccnl slack)
SESSION_MARGIN = timedelta(hours=1)

ENV_NAMES = {"max_order_usd": "STOCKBOT_LIVE_MAX_ORDER_USD",
             "max_daily_buy_usd": "STOCKBOT_LIVE_MAX_DAILY_BUY_USD",
             "max_daily_loss_usd": "STOCKBOT_LIVE_MAX_DAILY_LOSS_USD"}


def _valid(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def usd(x: float) -> str:
    """$100 for whole dollars, $100.50 otherwise."""
    return f"${x:,.0f}" if float(x).is_integer() else f"${x:,.2f}"


@dataclass(frozen=True)
class HardLimits:
    max_order_usd: float | None
    max_daily_buy_usd: float | None
    max_daily_loss_usd: float | None

    @classmethod
    def from_settings(cls, settings) -> HardLimits:
        return cls(settings.live_max_order_usd, settings.live_max_daily_buy_usd, settings.live_max_daily_loss_usd)

    def missing(self) -> list[str]:
        """Env var names whose value is missing, zero/negative or not a finite number."""
        return [env for f, env in ENV_NAMES.items() if not _valid(getattr(self, f))]

    @property
    def complete(self) -> bool:
        return not self.missing()


def check_hard_limits(limits: HardLimits, intent: OrderIntent, price: float, today_buy_usd: float) -> str | None:
    """Reason to refuse this order, or None. Only buys are capped: a sell is never refused here (a
    misconfiguration must never trap a losing position). Anything that cannot be checked refuses the buy."""
    if intent.side == "sell":
        return None
    if intent.side != "buy":
        return f"알 수 없는 주문 방향: {intent.side!r}"
    if not limits.complete:
        return "하드 리밋 환경변수 미설정: " + ", ".join(limits.missing())
    if not isinstance(intent.qty, int) or intent.qty < 1:
        return f"주문 수량 오류: {intent.qty}"
    if not _valid(price):
        return f"주문 가격 오류: {price}"
    if not (isinstance(today_buy_usd, (int, float)) and math.isfinite(today_buy_usd) and today_buy_usd >= 0):
        return f"오늘 매수 합계 계산 오류: {today_buy_usd}"
    notional = intent.qty * price
    if notional > limits.max_order_usd:
        return (f"주문 1건 한도 {usd(limits.max_order_usd)} 초과: {intent.ticker} {intent.qty}주 × "
                f"${price:,.2f} = {usd(notional)}")
    if today_buy_usd + notional > limits.max_daily_buy_usd:
        return (f"하루 매수 한도 {usd(limits.max_daily_buy_usd)} 초과: 오늘 {usd(today_buy_usd)} + "
                f"이번 {usd(notional)} = {usd(today_buy_usd + notional)}")
    return None


# ------------------------------------------------------------------ today's buys
def _fields(message: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (message or "").split(";"):
        k, sep, v = part.partition("=")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


def _sent_before(r: OrderRow, sess: Session) -> bool:
    """True only when the row PROVES the order left before this session opened (so it belongs to an
    earlier session). Anything unclear is False: the row is counted (never undercount)."""
    open_utc = naive_utc(sess.open_kst)
    if r.created_at is not None and r.created_at >= open_utc:
        return False
    if r.filled_at is not None and r.filled_at < open_utc:  # a fill seen before the open: sent before it
        return True
    f = _fields(r.message)
    sent = f.get("SENT")
    if sent:
        try:
            ts = aware_utc(datetime.fromisoformat(sent))
            if ts < sess.open_kst:
                return True
        except (ValueError, TypeError):
            pass
    odt = f.get("ODT")
    if odt:
        try:
            d = datetime.strptime(odt, "%Y%m%d").date()
        except ValueError:
            d = None
        # an order sent at/after the open has an order date >= the open's calendar date, whether KIS dates
        # its orders in KST or in New York time (the open is on the same date in both).
        # ASSUMPTION (unverified until Task 9 on the KIS server): KIS never dates an order earlier than its
        # US session date. If that turns out false, delete this ODT proof: without it rows only overcount.
        if d is not None and d < min(sess.open_kst.astimezone(KST).date(), sess.open_kst.astimezone(NY).date()):
            return True
    return False


def _row_usd(r: OrderRow) -> float:
    if r.status in SENT_STATUSES:
        if r.limit_price is None or r.qty is None:
            raise ValueError(f"실전 매수 주문 #{r.id}에 지정가가 없어 오늘 매수 합계를 계산할 수 없음")
        v = r.qty * r.limit_price
    else:  # expired: only the filled part
        if not r.fill_qty:
            return 0.0
        price = r.fill_price if r.fill_price is not None else r.limit_price
        if price is None:
            raise ValueError(f"실전 매수 주문 #{r.id}의 체결가가 없어 오늘 매수 합계를 계산할 수 없음")
        v = r.fill_qty * price
    if not math.isfinite(v) or v < 0:
        raise ValueError(f"실전 매수 주문 #{r.id}의 금액 오류: {v}")
    return float(v)


def today_buy_usd(session_factory, broker_name: str, session_date: date) -> float:
    """Dollars this broker has sent (or may have sent) to buy in the US session of session_date.

    Counted: buy rows in sending/open/cancelling/unknown/filled at qty x limit_price, expired rows at
    their filled part. A row belongs to the session when it was created in [open, close + 1 h], and also
    when it was created earlier (staged before the open, sent at the open) unless its fill time, send
    time or KIS order date proves it was sent before the open. Raises (fail closed) on rows it cannot
    value and on a session_date that is not a trading day.
    """
    sess = trading_session(session_date)
    end = naive_utc(sess.close_kst + SESSION_MARGIN)
    with session_factory() as s:
        rows = s.execute(select(OrderRow).where(
            OrderRow.broker == broker_name, OrderRow.side == "buy",
            OrderRow.status.in_(SENT_STATUSES + PARTIAL_STATUSES),
            or_(OrderRow.created_at <= end, OrderRow.created_at.is_(None)))).scalars().all()
        return sum((_row_usd(r) for r in rows if not _sent_before(r, sess)), 0.0)
