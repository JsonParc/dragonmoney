from datetime import date

import pytest
from engine_helpers import CHART, NEWS, SEAT_IDS

from stockbot.config import DebateConfig
from stockbot.debate.engine import DebateResult
from stockbot.debate.schema import Action, Direction, Opinion, PersuasionRecord, ResolvedAction, Team
from stockbot.market_calendar import add_trading_days, trading_days_between
from stockbot.models import DebateGradeRow, DecisionRow, ScoreEvent
from stockbot.scoring.scoreboard import Scoreboard, grade, points, update_weight

D = date(2024, 6, 3)  # Monday


def _ops(actions, rnd):
    out = []
    for seat, action in actions.items():
        team = Team.CHART if seat in CHART else Team.NEWS
        out.append(Opinion(seat_id=seat, team=team, round=rnd, action=Action(action), confidence=0.7, rationale="r"))
    return out


def persuaded_result(direction=Direction.BUY_SIDE, team=Team.CHART, first=None, ticker="T"):
    r0 = _ops({**{c: "BUY" for c in CHART}, **{n: "HOLD" for n in NEWS}}, 0)
    fin = _ops({**{c: "BUY" for c in CHART}, "news_news": "BUY", "news_case": "HOLD", "news_macro": "HOLD"}, 1)
    return DebateResult(ticker=ticker, as_of=D, kind="regular", rounds=[r0, fin], direction=direction,
                        shares={d: 0.0 for d in Direction}, resolved=ResolvedAction(action=Action.BUY),
                        deadlock=False, persuasion=PersuasionRecord(persuading_team=team, switched_seats=["news_news"]),
                        invalid_seats=[], referee_summary="", first_direction=first)


def deadlock_result(first=None, ticker="T"):
    fin = _ops({**{c: "BUY" for c in CHART}, **{n: "SELL" for n in NEWS}}, 2)
    return DebateResult(ticker=ticker, as_of=D, kind="regular", rounds=[fin], direction=None,
                        shares={d: 0.0 for d in Direction}, resolved=None, deadlock=True,
                        persuasion=PersuasionRecord(), invalid_seats=[], referee_summary="", first_direction=first)


@pytest.fixture
def board(session_factory):
    b = Scoreboard(session_factory, DebateConfig(), SEAT_IDS)
    b._sf_ = session_factory
    return b


def board_events(board, seat):
    with board._sf_() as s:
        return s.query(ScoreEvent).filter_by(seat_id=seat).all()


def test_grade():
    cfg = DebateConfig()
    assert grade(Direction.BUY_SIDE, 0.01, cfg) == "correct" and grade(Direction.BUY_SIDE, -0.01, cfg) == "wrong"
    assert grade(Direction.SELL_SIDE, 0.003, cfg) == "neutral" and grade(Direction.HOLD, 0.03, cfg) == "wrong"
    assert grade(Direction.HOLD, 0.01, cfg) == "correct"


def test_update_weight_and_clamp():
    ema, w = update_weight(0.0, 3.0, DebateConfig())
    assert ema == pytest.approx(0.6) and w == pytest.approx(1.3)
    for _ in range(20):
        ema, w = update_weight(ema, 3.0, DebateConfig())
    assert w == 1.5
    for _ in range(40):
        ema, w = update_weight(ema, -3.0, DebateConfig())
    assert w == 0.5


def test_weights_default_to_one(board):
    assert board.weights() == {s: 1.0 for s in SEAT_IDS}


def test_persuasion_bonus_only_when_correct(board):
    did = board.record_debate(1, persuaded_result(Direction.BUY_SIDE, Team.CHART), ref_price=100)
    graded = board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)  # 5 trading days later, +3%
    assert graded == [did]
    assert {e.delta for e in board_events(board, "chart_trend")} >= {1.0, 2.0}
    assert board.weights()["chart_trend"] > 1.0
    assert -1.0 in {e.delta for e in board_events(board, "news_case")}  # HOLD while price moved 3%


def test_a_seat_the_provider_could_not_serve_is_not_penalised(board):
    # C49: a rate limit or outage is not the seat's fault; a bad answer (format) still is
    res = persuaded_result()
    fin = res.rounds[-1]
    fin[0] = fin[0].model_copy(update={"valid": False, "fail": "provider"})
    fin[1] = fin[1].model_copy(update={"valid": False, "fail": "format"})
    res = res.model_copy(update={"invalid_seats": [fin[0].seat_id, fin[1].seat_id]})
    board.record_debate(1, res, 100)
    assert board_events(board, fin[0].seat_id) == []
    assert [e.reason for e in board_events(board, fin[1].seat_id)] == ["invalid"]


def test_persuasion_penalty_when_wrong(board):
    board.record_debate(1, persuaded_result(Direction.BUY_SIDE, Team.CHART), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 97.0)
    assert -2.0 in {e.delta for e in board_events(board, "chart_trend")}


def test_not_graded_before_horizon(board):
    board.record_debate(1, persuaded_result(Direction.BUY_SIDE, Team.CHART), 100)
    assert board.grade_due(date(2024, 6, 7), close_on=lambda t, d: 103.0) == []


def test_graded_only_once(board):
    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    assert board.grade_due(date(2024, 6, 11), close_on=lambda t, d: 103.0) == []


def test_points_scale_with_move_size():
    cfg = DebateConfig()  # magnitude_ref 3% = 1 point, capped at 3
    assert points(Direction.BUY_SIDE, 0.06, cfg) == pytest.approx(2.0)
    assert points(Direction.BUY_SIDE, 0.015, cfg) == pytest.approx(0.5)
    assert points(Direction.BUY_SIDE, 0.30, cfg) == pytest.approx(3.0)
    assert points(Direction.SELL_SIDE, 0.03, cfg) == pytest.approx(-1.0)
    assert points(Direction.BUY_SIDE, 0.003, cfg) == 0.0  # inside the neutral band
    assert points(Direction.HOLD, 0.01, cfg) == pytest.approx(cfg.hold_band / cfg.magnitude_ref, abs=1e-4)
    assert points(Direction.HOLD, 0.06, cfg) == pytest.approx(-2.0)


def test_big_correct_call_earns_more_than_small_one(board):
    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 109.0)  # +9% -> 3 points
    assert 3.0 in {e.delta for e in board_events(board, "chart_trend") if e.reason == "individual"}


def test_individual_points_not_double_counted(board):
    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    assert len([e for e in board_events(board, "chart_trend") if e.reason == "individual"]) == 1


def test_deadlock_not_penalized_at_record_time(board):
    assert board.record_debate(2, deadlock_result(), 100) is None
    assert board.weights() == {s: 1.0 for s in SEAT_IDS}


def test_deadlock_seats_graded_individually(board):
    board.record_debate(2, deadlock_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 106.0)  # +6%
    assert 2.0 in {e.delta for e in board_events(board, "chart_trend") if e.reason == "individual"}
    assert -2.0 in {e.delta for e in board_events(board, "news_case") if e.reason == "individual"}


def test_deadlock_penalized_when_price_moved(board):
    board.record_debate(2, deadlock_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 106.0)
    assert all(any(e.reason == "deadlock" for e in board_events(board, s)) for s in SEAT_IDS)


def test_deadlock_not_penalized_when_no_trade_was_right(board):
    board.record_debate(2, deadlock_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 100.3)  # flat: not trading was right
    assert not any(e.reason == "deadlock" for s in SEAT_IDS for e in board_events(board, s))


def test_legacy_decision_without_grade_row_still_grades_individuals(board, session_factory):
    with session_factory() as s:
        s.add(DecisionRow(debate_id=9, ticker="T", as_of=D, direction="buy_side", ref_price=100, graded=False,
                          seat_directions={"chart_trend": "buy_side"}, seat_teams={"chart_trend": "chart"}))
        s.commit()
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    assert 1.0 in {e.delta for e in board_events(board, "chart_trend") if e.reason == "individual"}


def test_debate_value_compares_first_vote_with_final(board):
    # debate 1: independent vote said HOLD, debate moved to BUY, price +3% -> debate helped
    board.record_debate(1, persuaded_result(first=Direction.HOLD, ticker="A"), 100)
    # debate 2: independent vote said BUY, debate deadlocked (no trade), price -3% -> debate helped
    board.record_debate(2, deadlock_result(first=Direction.BUY_SIDE, ticker="B"), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: {"A": 103.0, "B": 97.0}[t])
    v = board.debate_value()
    assert v["n"] == 2 and v["changed"] == 2 and v["debate_better"] == 2
    assert v["vote_avg_ret"] == pytest.approx(-0.015) and v["debate_avg_ret"] == pytest.approx(0.015)


def test_debate_value_empty(board):
    assert board.debate_value() == {"n": 0, "changed": 0, "debate_better": 0, "vote_better": 0,
                                    "vote_avg_ret": None, "debate_avg_ret": None, "equal_avg_ret": None,
                                    "equal_differs": 0}


def test_summary_text(board):
    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    text = board.summary_text()
    assert "chart_trend" in text and "가중치" in text


def _path_prices(t, d):
    k = trading_days_between(D, d)
    if t == "SPY":
        return 400.0 * (1 + 0.005 * k)
    return 100.0 * (1 + 0.01 * k) if k != 2 else 99.0  # dips to -1% on day 2


def _grade_row(session_factory):
    with session_factory() as s:
        return s.query(DebateGradeRow).one()


def test_horizon_returns_filled_as_time_passes(board, session_factory):
    board.record_debate(1, persuaded_result(), 100)
    board.fill_horizons(add_trading_days(D, 3), _path_prices)
    g = _grade_row(session_factory)
    assert set(g.horizons) == {"1", "3"} and g.horizons["3"] == pytest.approx(0.03)
    assert g.bench_horizons["3"] == pytest.approx(0.015) and not g.horizons_done
    board.fill_horizons(add_trading_days(D, 20), _path_prices)
    g = _grade_row(session_factory)
    assert set(g.horizons) == {"1", "3", "5", "10", "20"} and g.horizons["20"] == pytest.approx(0.20)
    assert g.max_up == pytest.approx(0.20) and g.max_down == pytest.approx(-0.01) and g.horizons_done


def test_horizon_fill_tolerates_missing_prices(board, session_factory):
    board.record_debate(1, persuaded_result(), 100)

    def missing(t, d):
        raise KeyError("no bars")

    board.fill_horizons(add_trading_days(D, 20), missing)  # must not raise
    assert not _grade_row(session_factory).horizons_done


def test_grading_skips_rows_with_missing_prices(board):
    board.record_debate(1, persuaded_result(ticker="GONE"), 100)
    did = board.record_debate(2, persuaded_result(ticker="OK"), 100)

    def close(t, d):
        if t == "GONE":
            raise KeyError("no bars")
        return 103.0

    assert board.grade_due(date(2024, 6, 10), close) == [did]  # GONE retried later, OK still graded


def test_equal_weight_control_recorded(board, session_factory):
    board.record_debate(1, persuaded_result(), 100)
    with session_factory() as s:
        assert s.query(DebateGradeRow).one().equal_direction == "buy_side"


def test_debate_value_includes_equal_weight_control(board):
    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    v = board.debate_value()
    assert v["equal_avg_ret"] == pytest.approx(0.03) and v["equal_differs"] == 0


def test_net_edge_depends_on_action_and_holding():
    from stockbot.scoring.scoreboard import net_edge

    cfg = DebateConfig()  # cost_one_way 0.3% (commission 0.25% + slippage 0.05%)
    assert net_edge(Direction.BUY_SIDE, False, 0.0055, cfg) == pytest.approx(-0.0005)  # right direction, loses after costs
    assert net_edge(Direction.HOLD, False, 0.05, cfg) == 0.0      # not held, no trade: no cost, no gain
    assert net_edge(Direction.HOLD, True, -0.05, cfg) == 0.0      # baseline is "keep what you have"
    assert net_edge(Direction.SELL_SIDE, True, -0.03, cfg) == pytest.approx(0.027)   # avoided 3%, paid one sale
    assert net_edge(Direction.BUY_SIDE, True, 0.01, cfg) == pytest.approx(0.004)     # add: round trip on the add
    assert net_edge(Direction.SELL_SIDE, False, -0.03, cfg) == 0.0  # nothing to sell: no trade


def test_grade_row_records_net_scores_without_changing_directional_points(board, session_factory):
    from stockbot.scoring.scoreboard import SCORING_VERSION

    board.record_debate(1, persuaded_result(), 100)
    board.grade_due(date(2024, 6, 10), close_on=lambda t, d: 103.0)
    with session_factory() as s:
        g = s.query(DebateGradeRow).one()
    assert g.scoring_version == SCORING_VERSION and g.held is False
    assert g.net["seats"]["chart_trend"] == pytest.approx(0.024) and g.net["seats"]["news_case"] == 0.0
    assert g.net["final"] == pytest.approx(0.024) and g.net["cost_one_way"] == pytest.approx(0.003)
    assert 1.0 in {e.delta for e in board_events(board, "chart_trend") if e.reason == "individual"}


def test_regime_tags_stored_on_grade_row(board, session_factory):
    res = persuaded_result().model_copy(update={"meta": {"regime": {"trend": "UPTREND", "volume": "NORMAL"}}})
    board.record_debate(1, res, 100)
    with session_factory() as s:
        assert s.query(DebateGradeRow).one().regime == {"trend": "UPTREND", "volume": "NORMAL"}
