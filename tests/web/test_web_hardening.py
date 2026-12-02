"""C46: security headers on every response, a one-time web login link from Telegram (/weblogin, PIN) that works
even while someone keeps the password login locked, and the 'debates running' state for the web."""
from datetime import timedelta

from fastapi.testclient import TestClient
from pipe_fakes import NOW, SESSION, make_deps

from stockbot.pipeline.daily import DailyCycle
from stockbot.telegram.commands import CommandService
from stockbot.web.app import create_app

T = NOW + timedelta(hours=2)


def _client(deps, tmp_path=None):
    static = None
    if tmp_path is not None:
        (tmp_path / "index.html").write_text("<html>spa</html>", encoding="utf-8")
        static = tmp_path
    return TestClient(create_app(deps, deps.settings, static_dir=static, now_fn=lambda: T))


def test_every_response_carries_the_security_headers(tmp_path):
    deps = make_deps()
    c = _client(deps, tmp_path)
    for path in ("/healthz", "/", "/privacy", "/api/dashboard"):
        h = c.get(path).headers
        assert h["x-frame-options"] == "DENY", path
        assert "frame-ancestors 'none'" in h["content-security-policy"], path
        assert "script-src 'self'" in h["content-security-policy"], path
        assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer", path


def test_hsts_only_over_https():
    deps = make_deps()
    c = _client(deps)
    assert "strict-transport-security" not in c.get("/healthz").headers
    h = c.get("/healthz", headers={"x-forwarded-proto": "https"}).headers
    assert h["strict-transport-security"].startswith("max-age=")


def _link(deps, svc, now=T):
    assert "PIN" in svc.handle_text(111, "/weblogin", now).text
    text = svc.handle_text(111, "1234", now).text
    token = text.split("/login-link?t=")[1].split()[0]
    return text, token


def test_weblogin_link_logs_in_once_even_while_the_password_login_is_locked(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://bot.example")
    deps = make_deps()
    c = _client(deps)
    for _ in range(5):
        c.post("/api/login", json={"password": "wrong"})
    assert c.post("/api/login", json={"password": "pw"}).status_code == 429     # locked by someone else
    text, token = _link(deps, CommandService(deps, deps.settings))
    assert "https://bot.example/login-link?t=" in text and "5분" in text
    page = c.get(f"/login-link?t={token}")                                   # a link preview only GETs:
    assert page.status_code == 200 and "<form" in page.text                  # nothing is used up by it
    assert c.get("/api/dashboard").status_code == 401
    r = c.post("/api/login/link", data={"t": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert c.get("/api/dashboard").status_code == 200
    c2 = _client(deps)
    assert c2.post("/api/login/link", data={"t": token}, follow_redirects=False).status_code == 401  # used


def test_weblogin_link_expires_and_a_new_one_replaces_the_old():
    deps = make_deps()
    c = _client(deps)
    svc = CommandService(deps, deps.settings)
    _, old = _link(deps, svc)
    _, new = _link(deps, svc)
    assert c.post("/api/login/link", data={"t": old}, follow_redirects=False).status_code == 401
    deps.web_auth._clock = lambda: 10 ** 12                                  # far past the 5 minutes
    assert c.post("/api/login/link", data={"t": new}, follow_redirects=False).status_code == 401


def test_weblogin_link_rejects_forged_tokens():
    deps = make_deps()
    c = _client(deps)
    assert c.post("/api/login/link", data={"t": "abc"}, follow_redirects=False).status_code == 401
    assert c.post("/api/login/link", data={}, follow_redirects=False).status_code == 401


def test_weblogin_needs_the_pin():
    deps = make_deps()
    _client(deps)
    svc = CommandService(deps, deps.settings)
    svc.handle_text(111, "/weblogin", T)
    assert "login-link" not in svc.handle_text(111, "0000", T).text


def test_redebate_status_shows_running_debates():
    deps = make_deps()
    DailyCycle(deps).post_close(SESSION, NOW)
    c = _client(deps)
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    st = c.get("/api/redebate").json()
    assert st["running"] is False and st["debated"] == 5
    lock = deps.__dict__["_post_close_lock"]
    lock.acquire()
    try:
        assert c.get("/api/redebate").json()["running"] is True
    finally:
        lock.release()
