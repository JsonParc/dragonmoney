from __future__ import annotations

import hmac
import time
from typing import Callable

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

COOKIE = "stockbot_session"
MAX_AGE = 7 * 24 * 3600
MAX_FAILS = 5
LOCK_SECONDS = 300        # first lock: 5 minutes
LOCK_MAX_SECONDS = 3600   # each lock in a row doubles, up to 1 hour
SESSION_KEY = "session_version"
LINK_KEY = "web_login_link"
LINK_SECONDS = 300


def lock_seconds(streak: int, base: float = LOCK_SECONDS, cap: float = LOCK_MAX_SECONDS) -> float:
    """Lock length for the `streak`-th lock in a row (0-based): 5m, 10m, 20m, 40m, 60m, 60m ..."""
    return min(cap, base * 2 ** min(streak, 16))


def session_version(session_factory) -> int:
    from stockbot.models import RuntimeSetting

    with session_factory() as s:
        row = s.get(RuntimeSetting, SESSION_KEY)
        return int((row.value or {}).get("v", 0)) if row else 0


def bump_session_version(session_factory) -> int:
    """Invalidate every web session issued so far ("log out everywhere")."""
    from stockbot.models import RuntimeSetting

    with session_factory() as s:
        row = s.get(RuntimeSetting, SESSION_KEY)
        v = (int((row.value or {}).get("v", 0)) if row else 0) + 1
        s.merge(RuntimeSetting(key=SESSION_KEY, value={"v": v}))
        s.commit()
    return v


class Auth:
    """Single-admin password login. Lockout is global (one admin), escalates while attacks continue,
    alerts the owner, and can be cleared from Telegram (/unlockweb)."""

    def __init__(self, secret_key: str, password: str, version_fn: Callable[[], int] = lambda: 0,
                 on_lock: Callable[[float], None] | None = None, clock: Callable[[], float] = time.time):
        self._ser = URLSafeTimedSerializer(secret_key, salt="stockbot-web")
        self._link_ser = URLSafeTimedSerializer(secret_key, salt="stockbot-web-link")
        self._password = password
        self._version = version_fn
        self._on_lock = on_lock
        self._clock = clock
        self._fails = 0
        self._streak = 0
        self._locked_until = 0.0

    def locked_for(self) -> float:
        return max(0.0, self._locked_until - self._clock())

    def unlock(self) -> None:
        self._fails, self._streak, self._locked_until = 0, 0, 0.0

    def login(self, password: str) -> str:
        if self.locked_for() > 0:
            raise HTTPException(429, f"로그인 시도가 너무 많습니다. {int(self.locked_for() // 60) + 1}분 뒤에 다시 시도하세요.")
        if not hmac.compare_digest((password or "").encode("utf-8"), self._password.encode("utf-8")):
            self._fails += 1
            if self._fails >= MAX_FAILS:
                secs = lock_seconds(self._streak)
                self._locked_until = self._clock() + secs
                self._fails = 0
                self._streak += 1
                if self._on_lock:
                    try:
                        self._on_lock(secs)
                    except Exception:  # noqa: BLE001 — an alert failure must not change the login result
                        pass
            raise HTTPException(401, "비밀번호가 틀렸습니다.")
        self._fails, self._streak = 0, 0
        return self._ser.dumps({"u": "admin", "v": self._version()})

    # ---- one-time login link (C46): Telegram /weblogin (PIN) -> 5 minutes, single use, newest link only.
    # It does not go through the password lock: someone hammering the password can't keep the owner out.
    def issue_link(self, session_factory) -> str:
        import secrets

        from stockbot.settings_store import set_kv

        nonce = secrets.token_urlsafe(16)
        with session_factory() as s:
            set_kv(s, LINK_KEY, {"n": nonce, "exp": self._clock() + LINK_SECONDS})
            s.commit()
        return self._link_ser.dumps({"n": nonce})

    def redeem_link(self, session_factory, token: str) -> str | None:
        """A session cookie value for a valid, unused, unexpired link (it is used up), else None."""
        from stockbot.settings_store import get_kv, set_kv

        try:
            data = self._link_ser.loads(token or "")
        except BadSignature:
            return None
        with session_factory() as s:
            rec = get_kv(s, LINK_KEY) or {}
            ok = (isinstance(data, dict) and isinstance(rec, dict) and rec.get("n")
                  and hmac.compare_digest(str(data.get("n", "")), str(rec["n"])) and self._clock() < rec.get("exp", 0))
            if not ok:
                return None
            set_kv(s, LINK_KEY, {})   # single use
            s.commit()
        return self._ser.dumps({"u": "admin", "v": self._version()})

    def require(self, request: Request) -> None:
        token = request.cookies.get(COOKIE)
        if not token:
            raise HTTPException(401, "로그인이 필요합니다.")
        try:
            data = self._ser.loads(token, max_age=MAX_AGE)
        except (BadSignature, SignatureExpired):
            raise HTTPException(401, "로그인이 필요합니다.")
        if not isinstance(data, dict) or data.get("v", 0) != self._version():
            raise HTTPException(401, "로그인이 필요합니다.")


def is_https(request: Request) -> bool:
    """Render terminates TLS and forwards plain HTTP with X-Forwarded-Proto. A spoofed header can only
    make the cookie stricter (Secure), never weaker."""
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"
