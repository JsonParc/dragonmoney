"""C54: GET /api/news/urgency — the emergency triage summary for the news tab."""
from datetime import timedelta

from fastapi.testclient import TestClient
from pipe_fakes import MARKET_OPEN_NOW, make_deps
from test_urgency import SESS, _one, put_bars

from stockbot.pipeline import urgency as U
from stockbot.web.app import create_app


def test_urgency_api_needs_login_and_returns_summary():
    d = make_deps(frames={})
    _one(d, debated=True)
    put_bars(d, "NVDA", SESS, -0.05)
    U.grade_candidates(d, SESS)
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: MARKET_OPEN_NOW + timedelta(minutes=5)))
    assert c.get("/api/news/urgency").status_code == 401
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    u = c.get("/api/news/urgency").json()
    assert u["session"] == "2024-06-04" and u["used"] == 1 and u["max"] == 3
    assert u["recent"][0]["urgent"] is True and u["recent"][0]["effect"] > 0
    assert u["stats"]["hits"] == 1 and u["weights"] == {"geopolitical": 1.05}
    assert u["tag_names"]["geopolitical"] == "전쟁·지정학"
