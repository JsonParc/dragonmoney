"""Parsers for KIS responses. Every KIS field name lives here and nowhere else."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time

from stockbot.broker.base import Quote
from stockbot.broker.kis_client import KisSchemaError
from stockbot.risk.portfolio import PositionView


def _num(v, what: str) -> float:
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        raise KisSchemaError(f"KIS response field {what} is not a number") from None
    if not math.isfinite(x):
        raise KisSchemaError(f"KIS response field {what} is not finite")
    return x


def parse_quote(body: dict, ticker: str, now: datetime) -> Quote:
    out = body.get("output")
    if not isinstance(out, dict):
        raise KisSchemaError("KIS quote response has no output")
    last, base = out.get("last"), out.get("base")
    if last in (None, "") or base in (None, ""):
        raise KisSchemaError("KIS quote response missing last/base")
    price, prev = _num(last, "last"), _num(base, "base")
    if price <= 0 or prev <= 0:
        raise KisSchemaError("KIS quote price/prev close is not positive")
    return Quote(ticker=ticker, price=price, ts=now, prev_close=prev)


def parse_positions(rows: list[dict]) -> dict[str, PositionView]:
    out: dict[str, PositionView] = {}
    for r in rows:
        if not isinstance(r, dict):
            raise KisSchemaError("KIS balance row is not an object")
        for k in ("ovrs_pdno", "ovrs_cblc_qty", "pchs_avg_pric", "now_pric2"):
            if r.get(k) in (None, ""):
                raise KisSchemaError(f"KIS balance row missing {k}")
        qty = int(_num(r["ovrs_cblc_qty"], "ovrs_cblc_qty"))
        if qty <= 0:
            continue
        t = str(r["ovrs_pdno"]).strip()
        out[t] = PositionView(ticker=t, qty=qty, avg_price=_num(r["pchs_avg_pric"], "pchs_avg_pric"),
                              last_price=_num(r["now_pric2"], "now_pric2"))
    return out


def parse_usd_cash(body: dict) -> float:
    rows = body.get("output2")
    if not isinstance(rows, list):
        raise KisSchemaError("KIS present-balance response has no output2 list")
    for r in rows:
        if isinstance(r, dict) and r.get("crcy_cd") == "USD":
            if r.get("frcr_dncl_amt_2") in (None, ""):
                raise KisSchemaError("KIS USD row missing frcr_dncl_amt_2")
            return _num(r["frcr_dncl_amt_2"], "frcr_dncl_amt_2")
    raise KisSchemaError("KIS present-balance response has no USD row")


def parse_order_odno(body: dict) -> str | None:
    """Order number from a successful order/cancel response (output.ODNO), or None when absent."""
    out = body.get("output")
    if not isinstance(out, dict):
        return None
    odno = out.get("ODNO")
    if not isinstance(odno, str) or not odno.strip():
        return None
    return odno.strip()


def _yyyymmdd(v) -> str | None:
    s = str(v or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        datetime.strptime(s, "%Y%m%d")
    except ValueError:
        return None
    return s


def parse_order_date(body: dict) -> str | None:
    """Order date (YYYYMMDD) from an order response, if KIS includes one (output.ORD_DT)."""
    out = body.get("output")
    return _yyyymmdd(out.get("ORD_DT")) if isinstance(out, dict) else None


# fields that mark a ccnl row as an amendment/cancel request rather than an original order
_AMEND_FIELDS = ("orgn_odno", "rvse_cncl_dvsn", "rvse_cncl_dvsn_cd")


@dataclass(frozen=True)
class KisFill:
    """One inquire-ccnl row: an order with its cumulative fill state. (ord_dt, odno) identifies it."""
    odno: str
    ticker: str          # KIS symbol (pdno)
    side: str            # "buy" | "sell"
    ord_qty: int
    filled_qty: int
    avg_price: float     # average fill price; 0.0 when nothing filled
    remaining_qty: int   # not yet filled and still live (0 once done / cancelled)
    ord_time: time       # order time of day (time zone: kis.ORD_TZ)
    ord_dt: str = ""     # order date YYYYMMDD (time zone: kis.ORD_TZ)
    is_amendment: bool = False  # a cancel/amend row (any amendment field present and non-empty)
    original_odno: str = ""


_SIDES = {"01": "sell", "02": "buy"}


def _int(v, what: str) -> int:
    x = _num(v, what)
    if x < 0 or x != int(x):
        raise KisSchemaError(f"KIS response field {what} is not a non-negative integer")
    return int(x)


def _tmd(v) -> time:
    s = str(v or "").strip()
    if len(s) != 6 or not s.isdigit():
        raise KisSchemaError("KIS ccnl field ord_tmd is not HHMMSS")
    try:
        return time(int(s[:2]), int(s[2:4]), int(s[4:]))
    except ValueError:
        raise KisSchemaError("KIS ccnl field ord_tmd is not a valid time") from None


def parse_fills(rows: list[dict]) -> list[KisFill]:
    out: list[KisFill] = []
    for r in rows:
        if not isinstance(r, dict):
            raise KisSchemaError("KIS ccnl row is not an object")
        for k in ("odno", "pdno", "sll_buy_dvsn_cd", "ft_ord_qty", "ft_ccld_qty", "nccs_qty", "ord_tmd", "ord_dt"):
            if r.get(k) in (None, ""):
                raise KisSchemaError(f"KIS ccnl row missing {k}")
        ord_dt = _yyyymmdd(r["ord_dt"])
        if ord_dt is None:
            raise KisSchemaError("KIS ccnl field ord_dt is not YYYYMMDD")
        side = _SIDES.get(str(r["sll_buy_dvsn_cd"]).strip())
        if side is None:
            raise KisSchemaError("KIS ccnl row has an unknown sll_buy_dvsn_cd")
        ord_qty = _int(r["ft_ord_qty"], "ft_ord_qty")
        filled = _int(r["ft_ccld_qty"], "ft_ccld_qty")
        remaining = _int(r["nccs_qty"], "nccs_qty")
        if filled + remaining > ord_qty:
            raise KisSchemaError("KIS ccnl row has filled + remaining above the order quantity")
        avg = 0.0
        if filled > 0:
            avg = _num(r.get("ft_ccld_unpr3"), "ft_ccld_unpr3")
            if avg <= 0:
                raise KisSchemaError("KIS ccnl row has fills without a positive price")
        parent = str(r.get("orgn_odno") or "").strip()
        markers = [str(r.get(k) or "").strip() for k in _AMEND_FIELDS[1:]]
        if parent and (not parent.isdigit() or not int(parent)):
            raise KisSchemaError("KIS ccnl original order marker needs verification")
        if any(v not in ("", "01", "02") for v in markers):
            raise KisSchemaError("KIS ccnl amendment code needs verification (Task 9)")
        if len({v for v in markers if v}) > 1:
            raise KisSchemaError("KIS ccnl amendment codes disagree")
        out.append(KisFill(odno=str(r["odno"]).strip(), ticker=str(r["pdno"]).strip(), side=side,
                           ord_qty=ord_qty, filled_qty=filled, avg_price=avg, remaining_qty=remaining,
                           ord_time=_tmd(r["ord_tmd"]), ord_dt=ord_dt,
                           is_amendment=bool(parent or any(markers)), original_odno=parent))
    return out
