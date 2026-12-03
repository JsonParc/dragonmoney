"""C53 card grammar: event/state cards with a modifier (sign, power, term), chains between my own cards, and
replies to other seats' cards. No free-text field anywhere."""
import pytest
from pydantic import ValidationError

from stockbot.debate.card_schema import CardBody, CardOpinion, compact, prune_replies
from stockbot.debate.schema import Team


def _op(seat, team, rnd, plays, chains=(), replies=(), action="BUY", conf=0.62, valid=True):
    return CardOpinion(seat_id=seat, team=team, round=rnd, action=action, confidence=conf, valid=valid,
                       plays=plays, chains=list(chains), replies=list(replies))


def test_body_keeps_valid_parts_and_drops_the_rest():
    b = CardBody.model_validate({
        "action": "buy", "confidence": 0.6, "rationale": "ignored prose",
        "plays": [{"id": "p1", "card": "oil_spike", "sign": "-", "power": 2, "term": "short"},
                  {"id": "p2", "card": "NOT_A_CARD", "sign": "+", "power": 1, "term": "mid"},
                  {"id": "p3", "card": "UPTREND", "sign": "+", "power": 9, "term": "short"},
                  {"id": "p4", "card": "VOL_SPIKE", "sign": "?", "power": 1, "term": "short"}],
        "chains": [["p1", "p2"], ["p1", "p3"]],
        "replies": [{"to": "news_macro.p1", "rel": "REBUT"}, {"to": "news_macro.p1", "rel": "priced_in"},
                    {"to": "chart_trend.p2", "rel": "REBUT", "card": "false_breakout"}]})
    assert [p.card for p in b.plays] == ["OIL_SPIKE", "UPTREND"] and b.plays[1].power == 3
    assert b.chains == [["p1", "p3"]]                     # p2 was dropped, so its chain goes too
    assert [(r.rel, r.card) for r in b.replies] == [("PRICED_IN", None), ("REBUT", "FALSE_BREAKOUT")]
    assert "rationale" not in b.model_dump()


def test_missing_play_ids_are_numbered():
    b = CardBody.model_validate({"action": "HOLD", "confidence": 0.5,
                                 "plays": [{"card": "UPTREND", "sign": "+", "power": 1, "term": "mid"},
                                           {"card": "RSI_OVERBOUGHT", "sign": "-", "power": 2, "term": "short"}]})
    assert [p.id for p in b.plays] == ["p1", "p2"]


def test_no_valid_play_is_a_format_failure():
    with pytest.raises(ValidationError):
        CardBody.model_validate({"action": "HOLD", "confidence": 0.5, "plays": [{"card": "NOPE"}]})


def test_limits_on_plays_chains_and_replies():
    plays = [{"card": c, "sign": "+", "power": 1, "term": "short"} for c in
             ["UPTREND", "BREAKOUT", "VOL_SPIKE", "GOLDEN_CROSS", "SUPPORT_HOLD", "BULLISH_CANDLE", "RSI_OVERSOLD"]]
    b = CardBody.model_validate({"action": "BUY", "confidence": 0.5, "plays": plays,
                                 "chains": [["p1", "p2"], ["p2", "p3"], ["p3", "p4"], ["p4", "p5"],
                                            ["p1", "p2", "p3", "p4", "p5"]],
                                 "replies": [{"to": f"news_news.p{i}", "rel": "SUPPORT"} for i in range(1, 7)]})
    assert len(b.plays) == 6 and len(b.chains) == 3 and len(b.replies) == 4


def test_replies_to_unknown_or_own_targets_are_pruned():
    prior = [_op("news_macro", Team.NEWS, 0, [{"id": "p1", "card": "OIL_SPIKE", "sign": "-", "power": 2,
                                               "term": "short"}]),
             _op("news_news", Team.NEWS, 0, [{"id": "p1", "card": "UPTREND", "sign": "+", "power": 1,
                                              "term": "short"}], valid=False)]
    me = _op("chart_trend", Team.CHART, 1, [{"id": "p1", "card": "UPTREND", "sign": "+", "power": 2, "term": "short"}],
             replies=[{"to": "news_macro.p1", "rel": "PRICED_IN"}, {"to": "news_macro.p9", "rel": "SUPPORT"},
                      {"to": "ghost.p1", "rel": "SUPPORT"}, {"to": "chart_trend.p1", "rel": "SUPPORT"},
                      {"to": "news_news.p1", "rel": "SUPPORT"}])
    assert [r.to for r in prune_replies(me, prior).replies] == ["news_macro.p1"]


def test_compact_has_no_free_text():
    op = _op("news_macro", Team.NEWS, 1,
             [{"id": "p1", "card": "OIL_SPIKE", "sign": "-", "power": 2, "term": "short"},
              {"id": "p2", "card": "RATE_PRESSURE", "sign": "-", "power": 1, "term": "mid"}],
             chains=[["p1", "p2"]], replies=[{"to": "chart_trend.p1", "rel": "PRICED_IN"},
                                             {"to": "chart_trend.p2", "rel": "REBUT", "card": "FALSE_BREAKOUT"}])
    assert compact(op) == ("news_macro BUY .62 | p1 OIL_SPIKE-2s p2 RATE_PRESSURE-1m | p1>p2 | "
                           "^chart_trend.p1:PRICED_IN ^chart_trend.p2:REBUT/FALSE_BREAKOUT")
    assert compact(op.model_copy(update={"valid": False})) == "news_macro 기권"
