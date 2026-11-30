"""Korea Investment & Securities (KIS) REST client: token handling, pacing, paging, error classes.

Design rules: the token lives in memory only; secrets never appear in exception text (redact);
GETs retry rate limits / one auth refresh; POSTs (orders) are never retried because a timeout leaves
the outcome unknown and a blind retry could double an order.
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Callable, Literal

import httpx

from stockbot.market_calendar import KST
from stockbot.secrets_filter import redact, register_secret

LIVE_URL = "https://openapi.koreainvestment.com:9443"
MOCK_URL = "https://openapivts.koreainvestment.com:29443"
TOKEN_PATH = "/oauth2/tokenP"
AUTH_CODES = {"EGW00121", "EGW00123"}
RATE_CODE = "EGW00201"
TOKEN_EXPIRY_FORMAT = "%Y-%m-%d %H:%M:%S"
TOKEN_REFRESH_MARGIN_S = 300.0
TOKEN_ISSUE_MIN_GAP_S = 60.0
RATE_RETRY_SLEEPS = (1, 2, 4)
CALL_GAP_S = {"live": 0.1, "mock": 0.5}
_ACCOUNT_RE = re.compile(r"^(\d{8})-?(\d{2})$")


class KisError(Exception):
    """Base class for KIS client failures."""


class KisAuthError(KisError):
    """Token missing/invalid/expired, or token issuance failed."""


class KisRateLimited(KisError):
    """KIS rejected the call for exceeding the rate limit (EGW00201)."""


class KisApiError(KisError):
    """KIS answered with rt_cd != 0."""

    def __init__(self, message: str, msg_cd: str = "", msg: str = ""):
        super().__init__(message)
        self.msg_cd = msg_cd
        self.msg = msg


class KisSchemaError(KisError):
    """The response was not the JSON we expected."""


class KisTimeout(KisError):
    """The request was (possibly) sent but no answer arrived: the outcome is unknown."""


class KisClient:
    def __init__(
        self,
        env: Literal["live", "mock"],
        app_key: str,
        app_secret: str,
        account: str,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if env not in ("live", "mock"):
            raise ValueError(f"env must be 'live' or 'mock', got {env!r}")
        m = _ACCOUNT_RE.match((account or "").strip())
        if not m:
            raise ValueError("account must look like '12345678-01' or '1234567801'")
        self.env = env
        self.cano, self.acnt_prdt_cd = m.group(1), m.group(2)
        self._base = LIVE_URL if env == "live" else MOCK_URL
        self._app_key = app_key
        self._app_secret = app_secret
        self._http = client or httpx.Client(timeout=10.0)
        self._clock = clock
        self._sleep = sleep
        self._gap = CALL_GAP_S[env]
        self._last_call: float | None = None
        self._token: str | None = None
        self._token_expiry: float = 0.0
        self._last_failed_issue: float | None = None
        register_secret(app_key)
        register_secret(app_secret)

    # ---- tr_id ----
    def tr(self, tr_id: str) -> str:
        """Mock server ids differ from live ones by the first letter T -> V."""
        if self.env == "mock" and tr_id.startswith("T"):
            return "V" + tr_id[1:]
        return tr_id

    # ---- token ----
    def token(self) -> str:
        now = self._clock()
        if self._token and now < self._token_expiry - TOKEN_REFRESH_MARGIN_S:
            return self._token
        return self._issue_token(now)

    def _issue_token(self, now: float) -> str:
        if self._last_failed_issue is not None and now - self._last_failed_issue < TOKEN_ISSUE_MIN_GAP_S:
            raise KisAuthError("token issuance failed recently; not retrying within 60 seconds")
        try:
            resp = self._http.post(
                self._base + TOKEN_PATH,
                json={"grant_type": "client_credentials", "appkey": self._app_key, "appsecret": self._app_secret},
            )
            data = resp.json()
            tok = data["access_token"]
            expiry = datetime.strptime(data["access_token_token_expired"], TOKEN_EXPIRY_FORMAT).replace(tzinfo=KST)
        except Exception as e:  # any failure to obtain a usable token
            self._last_failed_issue = now
            self._token = None
            raise KisAuthError(redact(f"token issuance failed: {type(e).__name__}")) from None
        self._token = tok
        self._token_expiry = expiry.timestamp()
        self._last_failed_issue = None
        register_secret(tok)
        return tok

    def _invalidate_token(self) -> None:
        self._token = None

    # ---- transport ----
    def _pace(self) -> None:
        now = self._clock()
        if self._last_call is not None:
            wait = self._gap - (now - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()

    def _request(
        self, method: str, path: str, tr_id: str, *, params: dict | None = None, body: dict | None = None,
        extra_headers: dict | None = None,
    ) -> tuple[dict, dict]:
        tok = self.token()
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {tok}",
            "appkey": self._app_key,
            "appsecret": self._app_secret,
            "tr_id": self.tr(tr_id),
            "custtype": "P",
        }
        if extra_headers:
            headers.update(extra_headers)
        self._pace()
        try:
            resp = self._http.request(method, self._base + path, params=params, json=body, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise KisTimeout(redact(f"{method} {path}: {type(e).__name__}")) from None
        return self._parse(resp, method, path)

    @staticmethod
    def _parse(resp: httpx.Response, method: str, path: str) -> tuple[dict, dict]:
        rheaders = {k.lower(): v for k, v in resp.headers.items()}
        where = f"{method} {path}"
        try:
            data = resp.json()
        except ValueError:
            if resp.status_code in (401, 403):
                raise KisAuthError(redact(f"{where}: HTTP {resp.status_code}")) from None
            raise KisSchemaError(redact(f"{where}: non-JSON body (HTTP {resp.status_code})")) from None
        if not isinstance(data, dict):
            raise KisSchemaError(redact(f"{where}: JSON body is not an object"))
        msg_cd = str(data.get("msg_cd") or "")
        msg = str(data.get("msg1") or "")
        if resp.status_code in (401, 403) or msg_cd in AUTH_CODES:
            raise KisAuthError(redact(f"{where}: auth failed (HTTP {resp.status_code} {msg_cd} {msg})"))
        if msg_cd == RATE_CODE:
            raise KisRateLimited(redact(f"{where}: rate limited ({msg})"))
        rt_cd = data.get("rt_cd")
        if (rt_cd is not None and str(rt_cd) != "0") or (rt_cd is None and resp.status_code >= 400):
            raise KisApiError(
                redact(f"{where}: rt_cd={rt_cd} msg_cd={msg_cd} msg={msg} (HTTP {resp.status_code})"),
                msg_cd=msg_cd, msg=redact(msg),
            )
        return data, rheaders

    # ---- public calls ----
    def get(self, path: str, tr_id: str, params: dict, *, extra_headers: dict | None = None) -> tuple[dict, dict]:
        """GET with up to 3 rate-limit retries (1/2/4 s) and one token refresh on auth failure."""
        refreshed = False
        rate_tries = 0
        while True:
            try:
                return self._request("GET", path, tr_id, params=params, extra_headers=extra_headers)
            except KisRateLimited:
                if rate_tries >= len(RATE_RETRY_SLEEPS):
                    raise
                self._sleep(RATE_RETRY_SLEEPS[rate_tries])
                rate_tries += 1
            except KisAuthError:
                if refreshed:
                    raise
                refreshed = True
                self._invalidate_token()

    def get_all(
        self, path: str, tr_id: str, params: dict, list_key: str = "output1",
        fk: str = "CTX_AREA_FK200", nk: str = "CTX_AREA_NK200", max_pages: int = 20,
    ) -> list[dict]:
        rows: list[dict] = []
        page_params = dict(params)
        extra: dict | None = None
        for _ in range(max_pages):
            body, headers = self.get(path, tr_id, page_params, extra_headers=extra)
            chunk = body.get(list_key) or []
            if not isinstance(chunk, list):
                raise KisSchemaError(f"GET {path}: {list_key} is not a list")
            rows.extend(chunk)
            if headers.get("tr_cont", "") not in ("M", "F"):
                break
            page_params = {**params, fk: body.get("ctx_area_fk200", ""), nk: body.get("ctx_area_nk200", "")}
            extra = {"tr_cont": "N"}
        return rows

    def post(self, path: str, tr_id: str, body: dict) -> dict:
        """POST (orders). Never retried: a timeout means the outcome is unknown (KisTimeout)."""
        data, _ = self._request("POST", path, tr_id, body=body)
        return data
