"""C53 card bot in Telegram: /card (summary vs the main bot), /cardpos, /carddebates [N], /cardgraph N,
/explain N (plain-language explanation on request only, saved), /cardreset (PIN)."""
import json
from datetime import timedelta

import pytest
from engine_helpers import SEAT_IDS
from llm_fakes import ScriptedClient
from pipe_fakes import NOW, SESSION, hold, make_deps

from stockbot.cardbot import build_card_bot, card_tick
from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.llm.base import LLMError
from stockbot.models import DebateRow
from stockbot.pipeline.daily import DailyCycle
from stockbot.telegram.commands import CommandService

T = NOW + timedelta(minutes=10)
BOTH = json.dumps({"action": "BUY", "confidence": 0.7, "rationale": "r", "size_pct": 0.1,
                   "plays": [{"id": "p1", "card": "UPTREND", "sign": "+", "power": 2, "term": "short"},
                             {"id": "p2", "card": "VOL_SPIKE", "sign": "+", "power": 1, "term": "short"}],
                   "chains": [["p2", "p1"]]})


@pytest.fixture
def bot():
    main = make_deps({s: [BOTH] for s in SEAT_IDS})
    hold(main, "UP5")
    e = make_engine("sqlite://")
    init_db(e)
    main.card = build_card_bot(main, session_factory=make_session_factory(e), now_fn=lambda: main.clock.now)
    DailyCycle(main).post_close(SESSION, NOW)
    card_tick(main, main.card, NOW + timedelta(minutes=5))
    with main.card.session_factory() as s:
        did = s.query(DebateRow.id).order_by(DebateRow.id).first()[0]
    return main, CommandService(main, main.settings), did


def text(svc, msg):
    return svc.handle_text(111, msg, T)


def test_card_summary_compares_both_bots(bot):
    _, svc, _ = bot
    t = text(svc, "/card").text
    assert "카드 봇" in t and "기존 봇" in t and "수익률" in t and "결론 일치" in t and "긴급 토론" in t


def test_cardpos_lists_the_card_bots_own_holdings(bot):
    _, svc, _ = bot
    t = text(svc, "/cardpos").text
    assert "카드 봇 모의 장부" in t and "UP5" in t


def test_carddebates_list_and_detail_with_buttons(bot):
    _, svc, did = bot
    r = text(svc, "/carddebates")
    assert any(cb == f"carddebate:{did}" for _, cb in r.buttons)
    d = text(svc, f"/carddebates {did}")
    assert "UPTREND+2s" in d.text and "p2>p1" in d.text
    assert ("🕸 그래프", f"cardgraph:{did}") in d.buttons and ("🗣 자연어로 설명", f"explain:{did}") in d.buttons
    assert svc.handle_callback(111, f"carddebate:{did}", T).text == d.text


def test_cardgraph_counts_nodes_and_edges(bot):
    _, svc, did = bot
    t = text(svc, f"/cardgraph {did}").text
    assert "카드 노드" in t and "chain" in t and "UPTREND" in t
    assert svc.handle_callback(111, f"cardgraph:{did}", T).text == t


def test_explain_calls_once_then_reuses(bot):
    main, svc, did = bot
    client = ScriptedClient(["차트팀은 상승 추세를 근거로 매수를 주장했다."])
    main.engine.router.chains["reporter"] = [client]
    first = text(svc, f"/explain {did}").text
    assert "상승 추세" in first
    assert svc.handle_callback(111, f"explain:{did}", T).text == first and len(client.calls) == 1
    assert "UPTREND" in client.calls[0].user and "p2>p1" in client.calls[0].user


def test_explain_failure_saves_nothing_and_can_retry(bot):
    main, svc, did = bot
    main.engine.router.chains["reporter"] = [ScriptedClient([LLMError("down")])]
    assert "만들지 못했습니다" in text(svc, f"/explain {did}").text
    with main.card.session_factory() as s:
        assert s.get(DebateRow, did).referee_summary == ""
    main.engine.router.chains["reporter"] = [ScriptedClient(["이제 됩니다."])]
    assert "이제 됩니다" in text(svc, f"/explain {did}").text


def test_cardreset_needs_pin(bot):
    main, svc, _ = bot
    assert "PIN" in text(svc, "/cardreset").text
    assert "다시 시작" in text(svc, "1234").text
    with main.card.session_factory() as s:
        assert s.query(DebateRow).count() == 0


def test_unknown_debate_and_card_bot_off(bot):
    main, svc, _ = bot
    assert "없습니다" in text(svc, "/carddebates 99999").text
    assert "없습니다" in text(svc, "/explain 99999").text
    main.card = None
    for cmd in ("/card", "/cardpos", "/carddebates", "/cardgraph 1", "/explain 1"):
        assert "꺼져" in text(svc, cmd).text
