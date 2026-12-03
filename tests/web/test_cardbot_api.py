"""C53 card bot on the web: GET /api/card (balance vs the main bot, both equity curves, seat weights),
GET /api/card/debates, GET /api/card/debates/{id} (rounds, graph, card meanings), POST .../explain."""
import json
from datetime import timedelta

import pytest
from engine_helpers import SEAT_IDS
from fastapi.testclient import TestClient
from llm_fakes import ScriptedClient
from pipe_fakes import NOW, SESSION, hold, make_deps

from stockbot.cardbot import build_card_bot, card_tick
from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.models import DebateRow
from stockbot.pipeline.daily import DailyCycle
from stockbot.web.app import create_app

T = NOW + timedelta(minutes=10)
BOTH = json.dumps({"action": "BUY", "confidence": 0.7, "rationale": "r", "size_pct": 0.1,
                   "plays": [{"id": "p1", "card": "UPTREND", "sign": "+", "power": 2, "term": "short"}]})


@pytest.fixture
def web():
    main = make_deps({s: [BOTH] for s in SEAT_IDS})
    hold(main, "UP5")
    e = make_engine("sqlite://")
    init_db(e)
    main.card = build_card_bot(main, session_factory=make_session_factory(e), now_fn=lambda: main.clock.now)
    DailyCycle(main).post_close(SESSION, NOW)
    card_tick(main, main.card, NOW + timedelta(minutes=5))
    with main.card.session_factory() as s:
        did = s.query(DebateRow.id).order_by(DebateRow.id).first()[0]
    c = TestClient(create_app(main, main.settings, static_dir=None, now_fn=lambda: T))
    return main, c, did


def login(c):
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200


def test_card_routes_need_login(web):
    _, c, did = web
    for path in ("/api/card", "/api/card/debates", f"/api/card/debates/{did}"):
        assert c.get(path).status_code == 401
    assert c.post(f"/api/card/debates/{did}/explain").status_code == 401


def test_card_summary_has_both_bots_curves_and_weights(web):
    _, c, _ = web
    login(c)
    d = c.get("/api/card").json()
    s = d["summary"]
    assert s["card"]["equity"] > 0 and s["main"]["equity"] > 0 and s["debates"] >= 1
    assert {"ticker", "qty", "avg_price", "last_price", "pnl_pct", "value"} <= set(s["card"]["positions"][0])
    assert set(d["curves"]) == {"card", "main"} and d["curves"]["card"]
    assert d["weights"]["chart_trend"] == 1.0


def test_card_debate_list_and_detail(web):
    _, c, did = web
    login(c)
    rows = c.get("/api/card/debates").json()
    assert rows[0]["id"] and "main_direction" in rows[0] and "agree" in rows[0]
    d = c.get(f"/api/card/debates/{did}").json()
    assert d["graph"]["nodes"] and d["card_rounds"][0][0]["plays"][0]["card"] == "UPTREND"
    assert d["card_names"]["UPTREND"] == "상승 추세"
    assert c.get("/api/card/debates/99999").status_code == 404


def test_explain_route(web):
    main, c, did = web
    login(c)
    main.engine.router.chains["reporter"] = [ScriptedClient(["설명 문장."])]
    assert c.post(f"/api/card/debates/{did}/explain").json() == {"text": "설명 문장."}


def test_card_bot_off_is_a_clear_404(web):
    main, c, _ = web
    login(c)
    main.card = None
    r = c.get("/api/card")
    assert r.status_code == 404 and "꺼져" in r.json()["detail"]
