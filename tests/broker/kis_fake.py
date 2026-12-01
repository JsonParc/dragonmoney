"""In-process fake KIS server for tests (httpx.MockTransport).

Program responses per (method, path, tr_id):
    fake.set("GET", "/p", "TR1", body={...}, headers={"tr_cont": "D"})   # standing response
    fake.queue("GET", "/p", "TR1", body={...}, headers={"tr_cont": "M"}) # one-shot, served in order first
    fake.set("GET", "/p", "TR1", handler=lambda call: (status, body, headers))  # dynamic
tr_id None matches any tr_id. fail_next(path, kind) injects a one-shot failure for any method/tr_id on path.
Inspect fake.calls (API requests), fake.token_calls, fake.token_issues, fake.issued_token.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

import httpx

from stockbot.market_calendar import KST

TOKEN_PATH = "/oauth2/tokenP"


@dataclass
class Call:
    method: str
    path: str
    tr_id: str
    url: str
    headers: dict
    params: dict
    body: dict | None


@dataclass
class _Resp:
    status: int = 200
    body: object = field(default_factory=lambda: {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "ok"})
    headers: dict = field(default_factory=dict)
    text: str | None = None
    handler: Callable | None = None


class FakeKis:
    def __init__(self, now: Callable[[], float] | None = None, token_ttl_s: float = 86400.0):
        self._now = now or (lambda: datetime.now(timezone.utc).timestamp())
        self.token_ttl_s = token_ttl_s
        self.calls: list[Call] = []
        self.token_calls: list[dict] = []
        self.token_issues = 0
        self.issued_token = ""
        self.token_fails = False  # standing: token endpoint answers 500
        self._standing: dict[tuple, _Resp] = {}
        self._queued: dict[tuple, list[_Resp]] = {}
        self._failures: dict[str, list[str]] = {}

    # ---- programming ----
    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def set(self, method, path, tr_id=None, *, body=None, status=200, headers=None, text=None, handler=None):
        self._standing[(method.upper(), path, tr_id)] = self._mk(body, status, headers, text, handler)

    def queue(self, method, path, tr_id=None, *, body=None, status=200, headers=None, text=None, handler=None):
        self._queued.setdefault((method.upper(), path, tr_id), []).append(
            self._mk(body, status, headers, text, handler))

    def fail_next(self, path: str, kind: str, method: str | None = None) -> None:
        if kind not in ("timeout", "auth", "rate", "http500"):
            raise ValueError(kind)
        self._failures.setdefault(path, []).append((kind, method.upper() if method else None))

    def calls_to(self, path: str) -> list[Call]:
        return [c for c in self.calls if c.path == path]

    @staticmethod
    def _mk(body, status, headers, text, handler) -> _Resp:
        r = _Resp(status=status, headers=dict(headers or {}), text=text, handler=handler)
        if body is not None:
            r.body = body
        return r

    # ---- serving ----
    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATH:
            return self._token(request)
        raw = request.content
        body = json.loads(raw) if raw else None
        call = Call(request.method, path, request.headers.get("tr_id", ""), str(request.url),
                    dict(request.headers), dict(request.url.params), body)
        self.calls.append(call)
        kinds = self._failures.get(path) or []
        for i, (kind, m) in enumerate(kinds):
            if m is None or m == call.method:
                kinds.pop(i)
                return self._failure(kind, request)
        resp = None
        for key in ((call.method, path, call.tr_id), (call.method, path, None)):
            q = self._queued.get(key)
            if q:
                resp = q.pop(0)
                break
        if resp is None:
            for key in ((call.method, path, call.tr_id), (call.method, path, None)):
                if key in self._standing:
                    resp = self._standing[key]
                    break
        if resp is None:
            return httpx.Response(404, json={"rt_cd": "1", "msg_cd": "NOROUTE", "msg1": f"no route {call.method} {path} {call.tr_id}"})
        if resp.handler:
            out = resp.handler(call)
            if isinstance(out, httpx.Response):
                return out
            status, rbody, rheaders = out
            return httpx.Response(status, json=rbody, headers=rheaders)
        if resp.text is not None:
            return httpx.Response(resp.status, text=resp.text, headers=resp.headers)
        return httpx.Response(resp.status, json=resp.body, headers=resp.headers)

    def _failure(self, kind: str, request: httpx.Request) -> httpx.Response:
        if kind == "timeout":
            raise httpx.ReadTimeout("fake timeout", request=request)
        if kind == "auth":
            return httpx.Response(401, json={"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "token expired"})
        if kind == "rate":
            return httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "too many requests"})
        return httpx.Response(500, text="Internal Server Error")

    def _token(self, request: httpx.Request) -> httpx.Response:
        self.token_calls.append(json.loads(request.content))
        kinds = self._failures.get(TOKEN_PATH)
        if self.token_fails or kinds:
            if kinds:
                kinds.pop(0)
            return httpx.Response(500, text="token service down")
        self.token_issues += 1
        self.issued_token = f"fake-access-token-{self.token_issues:04d}-abcdef"
        expiry = datetime.fromtimestamp(self._now() + self.token_ttl_s, KST)
        return httpx.Response(200, json={
            "access_token": self.issued_token,
            "access_token_token_expired": expiry.strftime("%Y-%m-%d %H:%M:%S"),
            "token_type": "Bearer",
            "expires_in": int(self.token_ttl_s),
        })


# ---- fixture builders for the read endpoints (field names mirror KIS) ----
QUOTE_PATH = "/uapi/overseas-price/v1/quotations/price"
BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
PRESENT_PATH = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
_OK = {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "ok"}


def quote_body(last="187.25", base="185.00") -> dict:
    out = {}
    if last is not None:
        out["last"] = last
    if base is not None:
        out["base"] = base
    return {**_OK, "output": out}


def balance_body(holdings: list[tuple[str, int, str, str]]) -> dict:
    """holdings: (ticker, qty, avg price, current price)."""
    rows = [{"ovrs_pdno": t, "ovrs_cblc_qty": str(q), "pchs_avg_pric": a, "now_pric2": p}
            for t, q, a, p in holdings]
    return {**_OK, "output1": rows, "output2": {}, "ctx_area_fk200": "", "ctx_area_nk200": ""}


def present_balance_body(usd="512.30") -> dict:
    return {**_OK, "output1": [], "output2": [
        {"crcy_cd": "KRW", "frcr_dncl_amt_2": "0"},
        {"crcy_cd": "USD", "frcr_dncl_amt_2": usd},
    ], "output3": {}}


# ---- fixture builders for the order endpoints ----
ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
CANCEL_PATH = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
CCNL_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"


def order_body(odno="0000123", ord_dt: str | None = "20261202") -> dict:
    out = {"KRX_FWDG_ORD_ORGNO": "01790", "ODNO": odno, "ORD_TMD": "000001"}
    if ord_dt is not None:
        out["ORD_DT"] = ord_dt
    return {**_OK, "msg1": "주문 전송 완료 되었습니다.", "output": out}


def order_error_body(msg1="주문가능금액이 부족합니다.", msg_cd="APBK0952") -> dict:
    return {"rt_cd": "1", "msg_cd": msg_cd, "msg1": msg1}


def ccnl_row(odno: str, pdno: str = "AAPL", side: str = "buy", ord_qty: int = 1, filled: int = 0,
             price: str = "0", remaining: int | None = None, tmd: str = "000010", ord_dt: str = "20261202",
             orgn_odno: str = "") -> dict:
    """One inquire-ccnl output row; remaining defaults to ord_qty - filled. ord_dt/tmd are KST."""
    rem = ord_qty - filled if remaining is None else remaining
    return {"ord_dt": ord_dt, "odno": odno, "orgn_odno": orgn_odno, "pdno": pdno, "prdt_name": pdno,
            "sll_buy_dvsn_cd": "01" if side == "sell" else "02", "ft_ord_qty": str(ord_qty),
            "ft_ord_unpr3": "188.14", "ft_ccld_qty": str(filled), "ft_ccld_unpr3": price,
            "nccs_qty": str(rem), "ord_tmd": tmd, "ovrs_excg_cd": "NASD"}


def ccnl_body(rows: list[dict]) -> dict:
    return {**_OK, "output": rows, "ctx_area_fk200": "", "ctx_area_nk200": ""}
