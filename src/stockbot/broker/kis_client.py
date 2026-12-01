"""Korea Investment & Securities (KIS) REST client: token handling, pacing, paging, error classes.

Design rules: the token lives in memory only; secrets never appear in exception text (redact);
GETs retry rate limits / one auth refresh / brief transient trouble (5xx, gateway pages, timeouts); POSTs (orders) are never retried because a timeout leaves
the outcome unknown and a blind retry could double an order.
"""
from __future__ import annotations

import re
import threading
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
TRANSIENT_RETRY_SLEEPS = (1, 2)  # GETs only (reads are safe to repeat)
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


class KisTransientError(KisError):
    """Temporary KIS / network trouble on a read or on token issuance (5xx, a gateway error page, token
    service down). Nothing about the API itself looks different, so this never counts as a schema or
    credential problem."""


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
        self._last_issue_attempt: float | None = None
        self._last_issue_transient = False  # the last failed issuance was temporary trouble, not a rejection
        self._token_lock = threading.RLock()
        self._pace_lock = threading.Lock()
        register_secret(app_key)
        register_secret(app_secret)
        register_secret(account)
        register_secret(self.cano)
        register_secret(self.cano + self.acnt_prdt_cd)

    # ---- tr_id ----
    def tr(self, tr_id: str) -> str:
        """Mock server ids differ from live ones by the first letter T/J/C -> V."""
        if self.env == "mock" and tr_id[:1] in ("T", "J", "C"):
            return "V" + tr_id[1:]
        return tr_id

    # ---- token ----
    def token(self) -> str:
        with self._token_lock:
            now = self._clock()
            if self._token and now < self._token_expiry - TOKEN_REFRESH_MARGIN_S:
                return self._token
            if self._issue_blocked(now):
                if self._token and now < self._token_expiry:  # inside the refresh margin but still valid
                    return self._token
                cls = KisTransientError if self._last_issue_transient else KisAuthError
                raise cls("token issuance attempted within the last 60 seconds; not retrying yet")
            try:
                return self._issue_token(now)
            except KisError:
                if self._token and now < self._token_expiry:  # a failed refresh keeps a still-valid token
                    return self._token
                raise

    def _issue_blocked(self, now: float) -> bool:
        return self._last_issue_attempt is not None and now - self._last_issue_attempt < TOKEN_ISSUE_MIN_GAP_S

    def _issue_token(self, now: float) -> str:
        self._last_issue_attempt = now  # every attempt counts, success or failure
        self._last_issue_transient = True
        try:
            resp = self._http.post(
                self._base + TOKEN_PATH,
                json={"grant_type": "client_credentials", "appkey": self._app_key, "appsecret": self._app_secret},
            )
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise KisTransientError(redact(f"token issuance failed: {type(e).__name__}")) from None
        if resp.status_code >= 500:
            raise KisTransientError(redact(f"token issuance failed: HTTP {resp.status_code}"))
        self._last_issue_transient = False
        try:
            data = resp.json()
            tok = data["access_token"]
            expiry = datetime.strptime(data["access_token_token_expired"], TOKEN_EXPIRY_FORMAT).replace(tzinfo=KST)
        except Exception as e:  # any failure to obtain a usable token; a still-held old token is kept
            raise KisAuthError(redact(f"token issuance failed: {type(e).__name__}")) from None
        self._token = tok
        self._token_expiry = expiry.timestamp()
        register_secret(tok)
        return tok

    def _invalidate_token(self, failed_token: str) -> None:
        """Drop the token only if it is still the one that failed (another thread may have refreshed it)."""
        with self._token_lock:
            if self._token == failed_token:
                self._token = None

    # ---- transport ----
    def _pace(self) -> None:
        with self._pace_lock:
            now = self._clock()
            if self._last_call is not None:
                wait = self._gap - (now - self._last_call)
                if wait > 0:
                    self._sleep(wait)
            self._last_call = self._clock()

    def _request(
        self, method: str, path: str, tr_id: str, tok: str, *, params: dict | None = None,
        body: dict | None = None, extra_headers: dict | None = None, strict: bool = False,
    ) -> tuple[dict, dict]:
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
        return self._parse(resp, method, path, strict)

    @staticmethod
    def _parse(resp: httpx.Response, method: str, path: str, strict: bool = False) -> tuple[dict, dict]:
        rheaders = {k.lower(): v for k, v in resp.headers.items()}
        where = f"{method} {path}"
        try:
            data = resp.json()
        except ValueError:
            if resp.status_code in (401, 403):
                raise KisAuthError(redact(f"{where}: HTTP {resp.status_code}")) from None
            if resp.status_code >= 500:  # a gateway / server error page, not a changed API
                raise KisTransientError(redact(f"{where}: HTTP {resp.status_code} (server error page)")) from None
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
        if strict and (rt_cd is None or (str(rt_cd) != "0" and not msg_cd)):
            # an order outcome is only definite with an explicit rt_cd (and msg_cd on rejection)
            raise KisSchemaError(redact(f"{where}: response without a definite rt_cd (HTTP {resp.status_code})"))
        if rt_cd is None and resp.status_code >= 500:
            raise KisTransientError(redact(f"{where}: HTTP {resp.status_code} without rt_cd"))
        if (rt_cd is not None and str(rt_cd) != "0") or (rt_cd is None and resp.status_code >= 400):
            raise KisApiError(
                redact(f"{where}: rt_cd={rt_cd} msg_cd={msg_cd} msg={msg} (HTTP {resp.status_code})"),
                msg_cd=msg_cd, msg=redact(msg),
            )
        return data, rheaders

    # ---- public calls ----
    def get(self, path: str, tr_id: str, params: dict, *, extra_headers: dict | None = None) -> tuple[dict, dict]:
        """GET with up to 3 rate-limit retries (1/2/4 s), up to 2 retries of transient trouble (1/2 s) and
        one token refresh on auth failure."""
        refreshed = False
        rate_tries = 0
        transient_tries = 0
        while True:
            tok = self.token()
            try:
                return self._request("GET", path, tr_id, tok, params=params, extra_headers=extra_headers)
            except (KisTransientError, KisTimeout) as e:
                if transient_tries >= len(TRANSIENT_RETRY_SLEEPS):
                    if isinstance(e, KisTimeout):  # a read that never answered: temporary trouble too
                        raise KisTransientError(str(e)) from None
                    raise
                self._sleep(TRANSIENT_RETRY_SLEEPS[transient_tries])
                transient_tries += 1
            except KisRateLimited:
                if rate_tries >= len(RATE_RETRY_SLEEPS):
                    raise
                self._sleep(RATE_RETRY_SLEEPS[rate_tries])
                rate_tries += 1
            except KisAuthError:
                if refreshed:
                    raise
                refreshed = True
                self._invalidate_token(tok)

    def get_all(
        self, path: str, tr_id: str, params: dict, list_key: str = "output1",
        fk: str = "CTX_AREA_FK200", nk: str = "CTX_AREA_NK200", max_pages: int = 20,
    ) -> list[dict]:
        rows: list[dict] = []
        page_params = dict(params)
        extra: dict | None = None
        for _ in range(max_pages):
            body, headers = self.get(path, tr_id, page_params, extra_headers=extra)
            if list_key not in body:
                raise KisSchemaError(f"GET {path}: {list_key} missing from response")
            chunk = body[list_key]
            if not isinstance(chunk, list):
                raise KisSchemaError(f"GET {path}: {list_key} is not a list")
            rows.extend(chunk)
            if headers.get("tr_cont", "") not in ("M", "F"):
                break
            page_params = {**params, fk: body.get("ctx_area_fk200", ""), nk: body.get("ctx_area_nk200", "")}
            extra = {"tr_cont": "N"}
        else:
            raise KisSchemaError(f"GET {path}: more than {max_pages} pages; result truncated")
        return rows

    def post(self, path: str, tr_id: str, body: dict) -> dict:
        """POST (orders). Never retried: a timeout means the outcome is unknown (KisTimeout)."""
        tok = self.token()
        try:
            data, _ = self._request("POST", path, tr_id, tok, body=body, strict=True)
        except (KisSchemaError, KisTransientError) as e:
            # the order was sent but the answer is unusable: it may well have been accepted
            raise KisTimeout(redact(f"{e} (order outcome unknown)")) from None
        return data
