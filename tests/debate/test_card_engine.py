"""C53 CardEngine: the same seats, evidence and decision rule as the real debate, but seats speak in cards only.
Its result is a normal DebateResult (so the existing trading path can use it), with the cards and graph in meta."""
import hashlib
import json

from engine_helpers import CHART, NEWS, NOW, SEAT_IDS, SEATS, ctx
from llm_fakes import NullBudget, ScriptedClient

from stockbot.config import DebateConfig
from stockbot.debate.card_engine import CardEngine
from stockbot.debate.engine import DebateResult, save_result
from stockbot.debate.prompts import seat_prompt
from stockbot.debate.schema import Action, Direction
from stockbot.debate.seats import DEFAULT_SEATS
from stockbot.llm.base import RateLimited
from stockbot.llm.router import LLMRouter
from stockbot.scoring.scoreboard import Scoreboard


def cbody(action, cards=("UPTREND",), sign="+", chains=(), replies=(), secret="SECRET PROSE"):
    plays = [{"id": f"p{i}", "card": c, "sign": sign, "power": 2, "term": "short"} for i, c in enumerate(cards, 1)]
    return json.dumps({"action": action, "confidence": 0.7, "rationale": secret, "plays": plays,
                       "chains": [list(c) for c in chains], "replies": list(replies)})


def router(script):
    return LLMRouter({seat: [ScriptedClient(r if isinstance(r, list) else [r])] for seat, r in script.items()},
                     NullBudget())


def card_engine(r, **kw):
    return CardEngine(DEFAULT_SEATS, r, DebateConfig(), now_fn=lambda: NOW, **kw)


def calls(r, seat):
    return r.chains[seat][0].calls


W1 = {s: 1.0 for s in SEAT_IDS}
SPLIT = {**{s: cbody("BUY", ("UPTREND", "VOL_SPIKE"), chains=[("p1", "p2")]) for s in CHART},
         **{s: cbody("HOLD", ("VALUATION_RICH",), sign="-") for s in NEWS}}


def test_unanimous_round0_ends_without_rebuttal():
    r = router({s: cbody("BUY") for s in SEAT_IDS})
    res = card_engine(r).run(ctx(), W1)
    assert isinstance(res, DebateResult) and res.direction == Direction.BUY_SIDE and len(res.rounds) == 1
    assert sum(len(calls(r, s)) for s in SEAT_IDS) == 10
    assert res.meta["engine"] == "card" and res.meta["calls"] == 10 and res.meta["output_tokens"] == 50
    assert res.resolved.action == Action.BUY and res.referee_summary == ""


def test_rebuttal_prompt_shows_only_compact_cards():
    r = router(SPLIT)
    res = card_engine(r).run(ctx(), W1)
    assert len(res.rounds) >= 2
    first, second = calls(r, "chart_trend")[0], calls(r, "chart_trend")[1]
    assert "p1 UPTREND+2s" in second.user and "news_macro HOLD .70 | p1 VALUATION_RICH-2s" in second.user
    assert "SECRET PROSE" not in second.user and "rationale" not in first.system
    assert "문장" in first.system                                    # the rules say: no sentences


def test_opinions_carry_compact_cards_instead_of_prose():
    res = card_engine(router(SPLIT)).run(ctx(), W1)
    o = next(o for o in res.rounds[0] if o.seat_id == "chart_trend")
    assert o.rationale == "chart_trend BUY .70 | p1 UPTREND+2s p2 VOL_SPIKE+2s | p1>p2"
    assert o.cards == ["UPTREND", "VOL_SPIKE"]
    n = next(o for o in res.rounds[0] if o.seat_id == "news_macro")
    assert n.cards == ["VALUATION_RICH"] and n.risks == []


def test_unsupported_actions_become_plain_sells():
    from stockbot.risk.portfolio import PositionView
    held = PositionView(ticker="NVDA", qty=10, avg_price=90, last_price=100)
    res = card_engine(router({s: cbody("SELL_REBUY", ("DOWNTREND",), sign="-") for s in SEAT_IDS})).run(
        ctx(holding=held), W1)
    assert {o.action for o in res.rounds[0]} == {Action.SELL}


def test_result_is_accepted_by_save_result_and_the_scoreboard(session_factory):
    res = card_engine(router({s: cbody("BUY") for s in SEAT_IDS})).run(ctx(), W1)
    with session_factory() as s:
        did = save_result(s, res)
        s.commit()
    Scoreboard(session_factory, DebateConfig(), SEAT_IDS).record_debate(did, res, ref_price=100.0)


def test_graph_has_play_chain_reply_and_carry_edges():
    script = dict(SPLIT)
    script["chart_trend"] = [cbody("BUY", ("UPTREND", "VOL_SPIKE"), chains=[("p1", "p2")]),
                             cbody("BUY", ("UPTREND", "VOL_SPIKE"), chains=[("p1", "p2")],
                                   replies=[{"to": "news_macro.p1", "rel": "PRICED_IN"},
                                            {"to": "news_news.p1", "rel": "REBUT", "card": "TREND_OVERRIDES"},
                                            {"to": "ghost.p1", "rel": "SUPPORT"}])]
    res = card_engine(router(script)).run(ctx(), W1)
    g = res.meta["graph"]
    kinds = {e["kind"] for e in g["edges"]}
    assert {"plays", "chain", "reply", "carry"} <= kinds
    reply = [e for e in g["edges"] if e["kind"] == "reply"]
    assert {"src": "1:chart_trend", "dst": "0:news_macro:p1", "kind": "reply", "rel": "PRICED_IN"} in reply
    assert not any(e["dst"].startswith("0:ghost") for e in reply)
    assert {"src": "0:chart_trend:p1", "dst": "0:chart_trend:p2", "kind": "chain"} in g["edges"]
    assert {"src": "0:chart_trend:p1", "dst": "1:chart_trend:p1", "kind": "carry"} in g["edges"]
    node = next(n for n in g["nodes"] if n["id"] == "0:chart_trend:p1")
    assert node == {"id": "0:chart_trend:p1", "kind": "card", "round": 0, "seat": "chart_trend", "team": "chart",
                    "card": "UPTREND", "sign": "+", "power": 2, "term": "short"}
    rebut = next(o for o in res.rounds[1] if o.seat_id == "chart_trend").counters
    assert [(c.target, c.card, c.counter) for c in rebut] == [("news_news", "VALUATION_RICH", "TREND_OVERRIDES")]


def test_guard_reason_makes_no_calls_and_everyone_abstains():
    r = router({s: cbody("BUY") for s in SEAT_IDS})
    res = card_engine(r, guard=lambda: "카드 봇 무료 예비분 보호").run(ctx(), W1)
    assert sum(len(calls(r, s)) for s in SEAT_IDS) == 0 and res.direction is None
    assert all(not o.valid and o.fail == "provider" and o.error == "카드 봇 무료 예비분 보호" for o in res.rounds[0])


def test_half_provider_failures_call_on_ai_out():
    hits = []
    script = {s: cbody("BUY") for s in SEAT_IDS}
    for s in SEAT_IDS[:5]:
        script[s] = RateLimited("quota", daily=True)
    card_engine(router(script), on_ai_out=lambda: hits.append(1)).run(ctx(), W1)
    assert hits == [1]


def test_main_seat_prompt_unchanged():
    c = ctx(political_reactions=["x"], political_digest=["y"], case_digest="c", regression={"a": 1},
            fundamentals_digest=["f"], scoreboard_text="sb")
    want = {"chart_trend": "d7c529e4173f04be", "news_fundamental": "576ddc7a91252e28",
            "chart_political": "88e8d8dd620cb908", "news_macro": "cc7cc0be06b75f78",
            "news_case": "7185240a7fbcd582", "news_political": "97e4045db733ce29"}
    for seat, h in want.items():
        r = seat_prompt(SEATS[seat], c, 0, [])
        assert hashlib.sha256((r.system + "|" + r.user).encode()).hexdigest()[:16] == h, seat
