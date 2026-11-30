"""Parsers for KIS responses. Every KIS field name lives here and nowhere else."""
from __future__ import annotations

import math
from datetime import datetime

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
