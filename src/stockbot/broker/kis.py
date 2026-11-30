"""KIS (Korea Investment & Securities) US-stock broker: read side (quote, positions, cash, check)."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from stockbot.broker.base import Quote
from stockbot.broker.kis_client import KisClient, KisError
from stockbot.broker.kis_parse import parse_positions, parse_quote, parse_usd_cash
from stockbot.broker.kis_symbols import kis_symbol, order_exchange, quote_exchange
from stockbot.risk.portfolio import PositionView
from stockbot.secrets_filter import redact
from stockbot.settings_store import set_kv

QUOTE_PATH = "/uapi/overseas-price/v1/quotations/price"
BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
PRESENT_PATH = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
CACHE_TTL_S = 30.0


@dataclass
class CheckReport:
    ok: bool
    lines: list[str] = field(default_factory=list)
    at: datetime | None = None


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
            return CheckReport(ok=False, lines=lines, at=now)
        with self._session_factory() as s:
            set_kv(s, "kis_check_ok", {"env": self.name, "at": now.isoformat()})
            s.commit()
        return CheckReport(ok=True, lines=lines, at=now)
