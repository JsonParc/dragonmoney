"""Ticker -> KIS exchange / symbol mapping (data from data_static/us_exchanges.csv)."""
from __future__ import annotations

import csv
from functools import lru_cache
from pathlib import Path

_CSV = Path(__file__).resolve().parents[3] / "data_static" / "us_exchanges.csv"

_QUOTE = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}


@lru_cache
def _load() -> dict[str, tuple[str, str]]:
    """ticker -> (order exchange, KIS symbol); empty if the CSV is missing."""
    if not _CSV.exists():
        return {}
    out: dict[str, tuple[str, str]] = {}
    with open(_CSV, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            t = (r.get("ticker") or "").strip()
            ex = (r.get("exchange") or "").strip()
            if t and ex in _QUOTE:
                out[t] = (ex, (r.get("kis_symbol") or "").strip() or t)
    return out


def order_exchange(ticker: str) -> str | None:
    """Order exchange code (NASD/NYSE/AMEX), or None if the ticker is not mapped."""
    row = _load().get(ticker)
    return row[0] if row else None


def quote_exchange(order_ex: str) -> str:
    """Quote exchange code for an order exchange code (NASD->NAS, NYSE->NYS, AMEX->AMS)."""
    return _QUOTE[order_ex]


def kis_symbol(ticker: str) -> str | None:
    """Symbol to send to KIS. Share-class tickers (with '.' or '-') only if listed explicitly."""
    if "." not in ticker and "-" not in ticker:
        return ticker
    row = _load().get(ticker)
    if row and row[1] != ticker:
        return row[1]
    return None
