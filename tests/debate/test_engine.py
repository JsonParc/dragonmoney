from datetime import date

from engine_helpers import CHART, NEWS, SEAT_IDS, SEATS, W1, body, ctx, engine, scripted_router

from stockbot.debate.engine import save_result
from stockbot.debate.prompts import seat_prompt
from stockbot.debate.schema import Action, Direction, Team
from stockbot.llm.base import LLMError
from stockbot.models import DebateRow, OpinionRow
from stockbot.risk.portfolio import PositionView


def test_agreement_ends_after_round0():
    r = scripted_router({s: [body("BUY")] for s in SEAT_IDS}, referee=["요약"])
    res = engine(r).run(ctx(), W1)
    assert len(res.rounds) == 1 and res.direction == Direction.BUY_SIDE and r.calls_for("chart_trend") == 1
    assert res.resolved.action == Action.BUY and res.referee_summary == "요약" and not res.deadlock


def test_persuasion_in_rebuttal():
    script = {**{c: [body("BUY"), body("BUY")] for c in CHART}, "news_news": [body("SELL"), body("BUY")],
              "news_case": [body("SELL"), body("SELL")], "news_macro": [body("SELL"), body("SELL")]}
    held = PositionView(ticker="NVDA", qty=10, avg_price=90, last_price=100)
    res = engine(scripted_router(script)).run(ctx(holding=held), W1)
    assert res.direction == Direction.BUY_SIDE and res.persuasion.persuading_team == Team.CHART
    assert res.persuasion.switched_seats == ["news_news"] and len(res.rounds) == 2


def test_deadlock_after_max_rounds():
    script = {**{c: [body("BUY")] * 3 for c in CHART}, **{n: [body("SELL")] * 3 for n in NEWS}}
    held = PositionView(ticker="NVDA", qty=10, avg_price=90, last_price=100)
    res = engine(scripted_router(script)).run(ctx(holding=held), W1)
    assert res.deadlock and res.direction is None and len(res.rounds) == 3


def test_invalid_seat_abstains():
    held = PositionView(ticker="NVDA", qty=10, avg_price=90, last_price=100)
    script = {**{s: [body("SELL")] for s in SEAT_IDS}, "chart_trend": ["garbage", "still garbage"]}
    res = engine(scripted_router(script)).run(ctx(holding=held), W1)
    assert "chart_trend" in res.invalid_seats and res.direction == Direction.SELL_SIDE


def test_all_providers_down_yields_no_trade():
    res = engine(scripted_router({s: [LLMError("down")] for s in SEAT_IDS})).run(ctx(), W1)
    assert res.direction is None and set(res.invalid_seats) == set(SEAT_IDS) and not res.deadlock


def test_sell_without_holding_becomes_hold():
    res = engine(scripted_router({s: [body("SELL")] for s in SEAT_IDS})).run(ctx(), W1)
    assert res.direction == Direction.HOLD


def test_team_inputs_are_separated():
    req_c = seat_prompt(SEATS["chart_trend"], ctx(news_digest=["WAR NEWS"]), 0, [])
    req_n = seat_prompt(SEATS["news_news"], ctx(chart_png=b"png"), 0, [])
    assert "WAR NEWS" not in req_c.user and req_n.image_png is None
    assert seat_prompt(SEATS["chart_trend"], ctx(chart_png=b"png"), 0, []).image_png == b"png"


def test_rebuttal_prompt_shows_other_team():
    r0 = engine(scripted_router({**{c: [body("BUY")] for c in CHART}, **{n: [body("SELL", rationale="WAR RISK")] for n in NEWS}}))
    res = r0.run(ctx(holding=PositionView(ticker="NVDA", qty=1, avg_price=1, last_price=1)), W1, max_rounds=1)
    req = seat_prompt(SEATS["chart_trend"], ctx(), 1, res.rounds[0])
    assert "WAR RISK" in req.user


def test_anonymize():
    req = seat_prompt(SEATS["news_news"], ctx(ticker="NVDA", as_of=date(2024, 8, 5),
                                              news_digest=["NVDA falls on 2024-08-05"], anonymize=True), 0, [])
    assert "NVDA" not in req.user and "2024-08-05" not in req.user and "종목 A" in req.user


def test_save_result(session_factory):
    res = engine(scripted_router({s: [body("BUY")] for s in SEAT_IDS})).run(ctx(), W1)
    with session_factory() as s:
        did = save_result(s, res)
        s.commit()
        assert s.get(DebateRow, did).direction == "buy_side"
        assert s.query(OpinionRow).filter_by(debate_id=did).count() == len(SEAT_IDS) == 10


def test_leveraged_product_warning_in_prompt():
    req = seat_prompt(SEATS["chart_trend"], ctx(ticker="TQQQ", product_note="3배 레버리지 ETF"), 0, [])
    assert "3배 레버리지 ETF" in req.user and "감쇠" in req.user


def test_teams_are_balanced_with_fundamental_and_indicator_seats():
    from stockbot.debate.seats import DEFAULT_SEATS
    ids = {s.seat_id for s in DEFAULT_SEATS}
    assert {"news_fundamental", "chart_indicator"} <= ids
    assert sum(s.team == "chart" for s in DEFAULT_SEATS) == sum(s.team == "news" for s in DEFAULT_SEATS) == 5


def test_fundamentals_only_shown_to_fundamental_seat():
    c = ctx(fundamentals_digest=["PER 28.4배"])
    assert "PER 28.4배" in seat_prompt(SEATS["news_fundamental"], c, 0, []).user
    assert "PER 28.4배" not in seat_prompt(SEATS["news_news"], c, 0, []).user
    assert "PER 28.4배" not in seat_prompt(SEATS["chart_trend"], c, 0, []).user


def test_first_direction_is_round0_vote_before_rebuttal():
    script = {**{c: [body("BUY")] * 3 for c in CHART}, "news_news": [body("BUY")] + [body("SELL")] * 2,
              **{n: [body("SELL")] * 3 for n in NEWS if n != "news_news"}}
    held = PositionView(ticker="NVDA", qty=10, avg_price=90, last_price=100)
    res = engine(scripted_router(script)).run(ctx(holding=held), W1)
    # round 0: 5 of 8 buy (independent vote = buy_side), but teams disagree -> rebuttal -> deadlock
    assert res.first_direction == Direction.BUY_SIDE and res.direction is None


def test_first_direction_none_without_quorum():
    res = engine(scripted_router({s: [LLMError("down")] for s in SEAT_IDS})).run(ctx(), W1)
    assert res.first_direction is None


def test_opinions_record_which_model_answered():
    res = engine(scripted_router({s: [body("BUY")] for s in SEAT_IDS})).run(ctx(), W1)
    o = res.rounds[0][0]
    assert o.provider == "fake" and o.model == "fake-1"


def test_a_failed_seat_says_why(session_factory):
    # C49: the reason was thrown away, so nobody could tell a rate limit from a bad answer
    from stockbot.llm.base import RateLimited
    script = {**{s: [body("BUY")] for s in SEAT_IDS}, "chart_trend": [RateLimited("used up", daily=True)],
              "news_case": ["garbage", "still garbage"]}
    res = engine(scripted_router(script)).run(ctx(), W1)
    by = {o.seat_id: o for o in res.rounds[0]}
    assert by["chart_trend"].fail == "provider" and "한도" in by["chart_trend"].rationale
    assert by["chart_trend"].error and "한도 소진 (하루)" in by["chart_trend"].error
    assert by["news_case"].fail == "format" and "형식" in by["news_case"].rationale
    assert by["news_news"].fail is None and by["news_news"].valid


def test_failed_seat_has_no_model():
    res = engine(scripted_router({s: [LLMError("down")] for s in SEAT_IDS})).run(ctx(), W1)
    assert res.rounds[0][0].provider is None


def test_result_records_prompt_and_config_version():
    from stockbot.debate.prompts import prompt_version

    res = engine(scripted_router({s: [body("BUY")] for s in SEAT_IDS})).run(ctx(), W1)
    assert res.meta["prompt_version"] == prompt_version() and len(prompt_version()) == 12
    assert res.meta["debate_config"]["max_rebuttal_rounds"] == 2 and res.meta["weights"] == W1


def test_prompt_states_grading_horizon():
    assert "5거래일" in seat_prompt(SEATS["chart_trend"], ctx(), 0, [], horizon=5).system


def test_engine_passes_configured_horizon_to_every_seat():
    from stockbot.config import DebateConfig

    r = scripted_router({s: [body("BUY")] for s in SEAT_IDS})
    engine(r, DebateConfig(grading_horizon_days=7)).run(ctx(), W1)
    assert all("7거래일" in c.system for s in SEAT_IDS for c in r.chains[s][0].calls)


def test_regime_copied_into_result_meta():
    res = engine(scripted_router({s: [body("BUY")] for s in SEAT_IDS})).run(ctx(regime={"trend": "UPTREND"}), W1)
    assert res.meta["regime"] == {"trend": "UPTREND"}
