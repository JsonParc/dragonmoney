from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import html
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from stockbot.web.auth import COOKIE, MAX_AGE, Auth, is_https, session_version
from stockbot.web.routes import build_router

# C46. The page loads its own scripts and the Pretendard font from jsDelivr (web-ui/index.html); nothing may frame it.
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; "
                                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                                "font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob:; "
                                "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; "
                                "frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

LINK_HTML = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>주식 봇 로그인</title>
<style>body{font-family:system-ui,sans-serif;max-width:420px;margin:3rem auto;padding:0 1rem;text-align:center}
button{font-size:1.1rem;padding:.7rem 1.6rem;border-radius:8px;border:0;background:#2c6e8f;color:#fff}</style>
</head><body>
<h1>주식 봇 관리 로그인</h1>
<p>텔레그램에서 받은 일회용 링크입니다 (5분, 한 번만).</p>
<form method="post" action="/api/login/link"><input type="hidden" name="t" value="{TOKEN}">
<button type="submit">로그인</button></form>
</body></html>
"""

LINK_BAD_HTML = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>링크 만료</title></head><body style="font-family:system-ui,sans-serif;max-width:420px;margin:3rem auto;
padding:0 1rem;text-align:center"><h1>링크를 쓸 수 없습니다</h1>
<p>이미 썼거나, 5분이 지났거나, 더 새 링크가 나왔습니다. 텔레그램에서 /weblogin (PIN)으로 다시 받으세요.</p>
</body></html>
"""

PRIVACY_HTML = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>개인정보처리방침 · Privacy Policy</title>
<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 1rem;line-height:1.6}</style>
</head><body>
<h1>개인정보처리방침</h1>
<p>이 서비스는 운영자 한 사람이 자기 주식 기록을 관리하려고 쓰는 개인용 프로그램이며, 다른 사용자를 받지 않습니다.</p>
<ul>
<li>Google 계정 연동은 운영자 본인의 Google 드라이브에 데이터베이스 백업 파일을 올리는 데만 씁니다.</li>
<li>요청하는 권한은 <code>drive.file</code> 하나이며, 이 앱이 만든 백업 폴더와 파일에만 접근합니다.
드라이브의 다른 파일은 읽거나 바꾸지 않습니다.</li>
<li>Google에서 받은 정보를 제3자에게 팔거나 공유하지 않고, 광고에 쓰지 않습니다.</li>
<li>접근 토큰은 서버 환경변수에만 보관합니다. https://myaccount.google.com/connections 에서 언제든 연결을 해제할 수 있습니다.</li>
<li>문의: OAuth 동의 화면에 적힌 지원 이메일.</li>
</ul>
<h1>Privacy Policy</h1>
<p>This is a single-user personal tool. Google access is used only to upload the operator's own database backups to
the operator's own Google Drive, with the <code>drive.file</code> scope (only files this app created). No Google
user data is sold, shared with third parties or used for advertising. Tokens are kept only in server environment
variables and can be revoked at any time at https://myaccount.google.com/connections. Contact: the support email
shown on the OAuth consent screen.</p>
</body></html>
"""


def create_app(deps, settings, static_dir: Path | None = None,
               now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> FastAPI:
    app = FastAPI(title="JsonParc Stock Bot", docs_url=None, redoc_url=None, openapi_url=None)
    sf = deps.session_factory

    def on_lock(secs: float) -> None:
        deps.notifier.send(f"🔐 웹 로그인 비밀번호가 5번 틀려 {int(secs // 60)}분 잠갔습니다. 본인이 아니라면 누군가 시도 중입니다.\n"
                           "잠금 해제: /unlockweb · 모든 로그인 끊기: /logoutall (둘 다 PIN)")

    auth = Auth(settings.secret_key, settings.web_password, version_fn=lambda: session_version(sf), on_lock=on_lock)
    deps.web_auth = auth  # Telegram /unlockweb, /weblogin
    app.include_router(build_router(deps, settings, auth, now_fn))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if is_https(request):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy():
        # Google needs a privacy policy URL to publish the backup OAuth app (C44); public, no data shown
        return PRIVACY_HTML

    @app.get("/login-link", response_class=HTMLResponse)
    def login_link_page(t: str = ""):
        # GET only shows a button: Telegram's link preview fetches the URL, and must not use the link up (C46)
        return LINK_HTML.replace("{TOKEN}", html.escape(t, quote=True))

    @app.post("/api/login/link")
    async def login_link(request: Request):
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        token = auth.redeem_link(sf, (form.get("t") or [""])[0])
        if token is None:
            return HTMLResponse(LINK_BAD_HTML, status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, token, max_age=MAX_AGE, httponly=True, samesite="lax", secure=is_https(request))
        try:
            deps.notifier.send("🔑 텔레그램 일회용 링크로 웹 관리페이지에 로그인했습니다. 본인이 아니라면 /logoutall (PIN)")
        except Exception:  # noqa: BLE001 — the login itself is done
            pass
        return response

    if static_dir is not None and Path(static_dir).exists():
        root = Path(static_dir).resolve()

        @app.get("/{path:path}")
        def spa(path: str):
            if path.startswith("api/"):
                return JSONResponse({"detail": "not found"}, status_code=404)
            target = (root / path).resolve()
            if path and target.is_file() and root in target.parents:
                return FileResponse(target)
            return FileResponse(root / "index.html")

    return app
