import json

from engine_helpers import CHART, NEWS, SEATS, W1, body, ctx, engine, scripted_router

from stockbot.debate.cards import CARDS
from stockbot.debate.prompts import seat_prompt
from stockbot.debate.schema import OpinionBody
from stockbot.risk.portfolio import PositionView


def _parse(**kw):
    return OpinionBody.model_validate({"action": "BUY", "confidence": 0.6, "rationale": "r", **kw})


def test_cards_are_normalised_and_unknown_ones_dropped():
    b = _parse(cards=["rsi_oversold", "RSI_OVERSOLD", "MADE_UP", " vol_spike "])
    assert b.cards == ["RSI_OVERSOLD", "VOL_SPIKE"]


def test_cards_capped_at_five():
    b = _parse(cards=list(CARDS)[:9])
    assert len(b.cards) == 5


def test_bad_counters_are_dropped_not_fatal():
    b = _parse(counters=[{"target": "chart_trend", "card": "rsi_oversold", "counter": "downtrend"},
                         {"target": "x", "card": "NOPE", "counter": "DOWNTREND"},
                         "garbage", {"card": "RSI_OVERSOLD"}])
    assert [(c.target, c.card, c.counter) for c in b.counters] == [("chart_trend", "RSI_OVERSOLD", "DOWNTREND")]


def test_risks_are_cards_too():
    assert _parse(risks=["priced_in", "nonsense"]).risks == ["PRICED_IN"]


def test_opinion_without_cards_still_valid():
    b = _parse()
    assert b.cards == [] and b.counters == [] and b.risks == []


def test_prompt_lists_the_card_vocabulary():
    req = seat_prompt(SEATS["chart_trend"], ctx(), 0, [])
    assert "RSI_OVERSOLD" in req.system and "PRICED_IN" in req.system and "counters" in req.system


def test_rebuttal_prompt_shows_prior_cards():
    script = {**{c: [body("BUY", cards=["BREAKOUT"])] * 2 for c in CHART},
              **{n: [body("SELL", cards=["GUIDANCE_CUT"])] * 2 for n in NEWS}}
    held = PositionView(ticker="NVDA", qty=1, avg_price=1, last_price=1)
    res = engine(scripted_router(script)).run(ctx(holding=held), W1, max_rounds=1)
    assert res.rounds[0][0].cards == ["BREAKOUT"]
    req = seat_prompt(SEATS["chart_trend"], ctx(), 1, res.rounds[0])
    assert "GUIDANCE_CUT" in req.user


def test_cards_survive_into_saved_opinion_json():
    res = engine(scripted_router({s: [body("BUY", cards=["UPTREND"])] for s in SEATS})).run(ctx(), W1)
    assert json.loads(res.rounds[0][0].model_dump_json())["cards"] == ["UPTREND"]
