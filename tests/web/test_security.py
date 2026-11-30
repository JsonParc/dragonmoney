from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pipe_fakes import NOW, make_deps

from stockbot.telegram.commands import PinGuard
from stockbot.web.app import create_app
from stockbot.web.auth import Auth, bump_session_version

T = NOW + timedelta(hours=2)


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def deps():
    return make_deps()


@pytest.fixture
def client(deps):
    return TestClient(create_app(deps, deps.settings, static_dir=None, now_fn=lambda: T))


def _fail(auth, n=5):
    for _ in range(n):
        with pytest.raises(Exception):
            auth.login("wrong")


def test_cookie_is_secure_behind_https_proxy(client):
    r = client.post("/api/login", json={"password": "pw"}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_cookie_not_secure_on_plain_local_http(client):
    r = client.post("/api/login", json={"password": "pw"})
    assert "secure" not in r.headers["set-cookie"].lower()


def test_lockout_escalates_and_caps():
    clock = FakeClock()
    auth = Auth("k", "pw", clock=clock)
    _fail(auth)
    assert auth.locked_for() == pytest.approx(300)
    clock.t += 301
    _fail(auth)
    assert auth.locked_for() == pytest.approx(600)  # second lock in a row doubles
    for _ in range(10):
        clock.t += 100_000
        _fail(auth)
    assert auth.locked_for() == pytest.approx(3600)  # capped at one hour


def test_successful_login_resets_escalation():
    clock = FakeClock()
    auth = Auth("k", "pw", clock=clock)
    _fail(auth)
    clock.t += 301
    auth.login("pw")
    _fail(auth)
    assert auth.locked_for() == pytest.approx(300)


def test_unlock_clears_lockout():
    auth = Auth("k", "pw", clock=FakeClock())
    _fail(auth)
    auth.unlock()
    assert auth.locked_for() == 0 and auth.login("pw")


def test_lockout_sends_telegram_alert(client, deps):
    for _ in range(5):
        client.post("/api/login", json={"password": "x"})
    assert any("웹 로그인" in m.text and "/unlockweb" in m.text for m in deps.notifier.messages)


def test_logout_all_invalidates_existing_sessions(client, deps):
    client.post("/api/login", json={"password": "pw"})
    assert client.get("/api/dashboard").status_code == 200
    bump_session_version(deps.session_factory)
    assert client.get("/api/dashboard").status_code == 401
    client.post("/api/login", json={"password": "pw"})
    assert client.get("/api/dashboard").status_code == 200


def test_pin_lock_escalates_and_alerts(deps):
    alerts = []
    g = PinGuard(on_lock=alerts.append)
    for _ in range(5):
        g.check(deps.settings, "0000", NOW)
    assert g.locked_until == NOW + timedelta(minutes=5) and alerts
    later = NOW + timedelta(minutes=6)
    for _ in range(5):
        g.check(deps.settings, "0000", later)
    assert g.locked_until == later + timedelta(minutes=10)
