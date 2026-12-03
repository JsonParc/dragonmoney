"""C54: emergency triage — priority, candidates, grading against the real move, tag-weight learning."""
from datetime import date, datetime, timedelta, timezone

import pytest
from pipe_fakes import MARKET_OPEN_NOW, make_deps

from stockbot.data.verify import ClusterRow
from stockbot.market_calendar import NY, previous_trading_day
from stockbot.models import Bar, EmergencyCandidateRow
from stockbot.pipeline import urgency as U
from stockbot.settings_store import get_kv, set_kv

SESS = date(2024, 6, 4)  # MARKET_OPEN_NOW's session (Tuesday)


def cluster(cid=1, severity=4, tags=("geopolitical",), tickers=("NVDA",), verification="confirmed",
            at=MARKET_OPEN_NOW):
    at = at.astimezone(timezone.utc)
    return ClusterRow(id=cid, headline=f"story {cid}", tickers=list(tickers), tags=list(tags),
                      verification=verification, independent_sources=2, best_tier=1, severity=severity,
                      first_seen=at, last_seen=at)


def rows(d):
    with d.session_factory() as s:
        return s.query(EmergencyCandidateRow).order_by(EmergencyCandidateRow.id).all()


def weights(d):
    with d.session_factory() as s:
        return get_kv(s, U.WEIGHTS_KEY, {})


def put_bars(d, ticker, last_session, last_move, n_prior=21, daily=0.01):
    """n_prior sessions alternating +/-daily before last_session, then last_session moving by last_move."""
    days = [last_session]
    for _ in range(n_prior):
        days.append(previous_trading_day(days[-1]))
    days.reverse()
    price, out = 100.0, []
    for i, day in enumerate(days):
        if i == len(days) - 1:
            price *= 1 + last_move
        elif i:
            price *= 1 + (daily if i % 2 else -daily)
        out.append(Bar(ticker=ticker, date=day, open=price, high=price, low=price, close=price, volume=1e6))
    with d.session_factory() as s:
        s.add_all(out)
        s.commit()


def test_priority_named_sector_weights_untagged():
    assert U.priority(4, ["geopolitical"], True, {}) == pytest.approx(4.0)
    assert U.priority(4, ["geopolitical"], False, {}) == pytest.approx(3.2)
    assert U.priority(4, ["geopolitical"], True, {"geopolitical": 1.25}) == pytest.approx(5.0)
    assert U.priority(4, ["geopolitical", "oil_shock"], True, {"oil_shock": 0.8}) == pytest.approx(3.6)
    assert U.priority(2, [], True, {U.NO_TAG: 0.6}) == pytest.approx(1.2)


def test_eligible_threshold_and_severity5_named_override():
    assert U.is_eligible(3, True, 4.2, 4)
    assert not U.is_eligible(4, True, 3.9, 4)
    assert U.is_eligible(5, True, 2.0, 4)       # a named bankruptcy/fraud can never be learned away
    assert not U.is_eligible(5, False, 2.0, 4)


def test_record_dedupes_refreshes_and_filters():
    d = make_deps(frames={})
    held = ["NVDA", "XOM"]
    U.record_candidates(d, [cluster(severity=4)], held, MARKET_OPEN_NOW)
    ids = U.record_candidates(d, [cluster(severity=5),
                                  cluster(cid=2, verification="unconfirmed"),
                                  cluster(cid=3, severity=1, tags=()),
                                  cluster(cid=4, tags=("earnings_miss",), tickers=("AAPL",))], held, MARKET_OPEN_NOW)
    r = rows(d)
    assert [(x.cluster_id, x.ticker) for x in r] == [(1, "NVDA"), (1, "XOM")]  # war hits Energy: XOM by sector
    assert set(ids) == {x.id for x in r}
    nv, xom = r
    assert nv.named and nv.severity == 5 and nv.priority == pytest.approx(5.0)
    assert not xom.named and xom.priority == pytest.approx(4.0)


def test_contradicted_later_updates_row_but_is_not_live():
    d = make_deps(frames={})
    U.record_candidates(d, [cluster()], ["NVDA"], MARKET_OPEN_NOW)
    ids = U.record_candidates(d, [cluster(verification="contradicted")], ["NVDA"], MARKET_OPEN_NOW)
    assert ids == [] and rows(d)[0].verification == "contradicted"


def test_ranked_orders_by_priority_and_skips_debated_and_ineligible():
    d = make_deps(frames={})
    ids = U.record_candidates(d, [cluster(1, severity=4), cluster(2, severity=5, tags=("bankruptcy",)),
                                  cluster(3, severity=3)], ["NVDA"], MARKET_OPEN_NOW)
    order = [r.cluster_id for r in U.ranked(d, ids, 4)]
    assert order == [2, 1]
    U.mark_debated(d, U.ranked(d, ids, 4)[0].id, 77, "SELL", MARKET_OPEN_NOW)
    assert [r.cluster_id for r in U.ranked(d, ids, 4)] == [1]


def test_slots_are_per_us_session_not_kst_day():
    d = make_deps(frames={})
    ids = U.record_candidates(d, [cluster(1), cluster(2)], ["NVDA"], MARKET_OPEN_NOW)
    U.mark_debated(d, ids[0], 1, "HOLD", MARKET_OPEN_NOW)          # 23:30 KST, session 2024-06-04
    assert U.slot_session(MARKET_OPEN_NOW) == SESS
    after_midnight = MARKET_OPEN_NOW + timedelta(hours=4)            # 03:30 KST next day, same US session
    assert U.slots_used(d, after_midnight) == 1
    after_close = MARKET_OPEN_NOW + timedelta(hours=6)               # 05:30 KST, after the close: next session
    assert U.slot_session(after_close) == date(2024, 6, 5) and U.slots_used(d, after_close) == 0
    with d.session_factory() as s:
        assert s.get(EmergencyCandidateRow, ids[0]).slot_session == SESS


def test_reaction_session():
    def ny(y, m, dd, h):
        return datetime(y, m, dd, h, tzinfo=NY)
    assert U.reaction_session(ny(2024, 6, 3, 10)) == date(2024, 6, 3)
    assert U.reaction_session(ny(2024, 6, 3, 17)) == date(2024, 6, 4)   # after the close: next session
    assert U.reaction_session(ny(2024, 6, 8, 12)) == date(2024, 6, 10)  # Saturday -> Monday


def _one(d, *, debated=False, action="SELL", tags=("geopolitical",), cid=1, ticker="NVDA"):
    ids = U.record_candidates(d, [cluster(cid, tags=tags, tickers=(ticker,))], [ticker], MARKET_OPEN_NOW)
    if debated:
        U.mark_debated(d, ids[0], 9, action, MARKET_OPEN_NOW)


def test_debated_and_urgent_raises_weight_and_records_effect():
    d = make_deps(frames={})
    _one(d, debated=True, action="SELL")
    put_bars(d, "NVDA", SESS, -0.05)
    assert U.grade_candidates(d, SESS) == 1
    r = rows(d)[0]
    assert r.graded and r.session == SESS and r.urgent is True
    assert r.move == pytest.approx(-0.05) and r.typical == pytest.approx(0.01)
    assert r.effect == pytest.approx(0.05)            # sold before a 5% drop
    assert weights(d)["geopolitical"] == pytest.approx(1.05)


def test_debated_not_urgent_lowers_weight():
    d = make_deps(frames={})
    _one(d, debated=True, action="ADD")
    put_bars(d, "NVDA", SESS, 0.012)
    U.grade_candidates(d, SESS)
    r = rows(d)[0]
    assert r.urgent is False and r.effect == pytest.approx(0.012)
    assert weights(d)["geopolitical"] == pytest.approx(0.95)


def test_missed_urgent_raises_and_quiet_skip_unchanged():
    d = make_deps(frames={})
    _one(d, tags=("tariff",), ticker="NVDA")
    _one(d, cid=2, tags=("lawsuit",), ticker="AAPL")
    put_bars(d, "NVDA", SESS, 0.04)
    put_bars(d, "AAPL", SESS, 0.005)
    assert U.grade_candidates(d, SESS) == 2
    w = weights(d)
    assert w["tariff"] == pytest.approx(1.05) and "lawsuit" not in w
    assert all(r.effect is None for r in rows(d))


def test_one_vote_per_cluster_and_clamp():
    d = make_deps(frames={})
    U.record_candidates(d, [cluster(tickers=("NVDA", "AMD"))], ["NVDA", "AMD"], MARKET_OPEN_NOW)
    put_bars(d, "NVDA", SESS, -0.05)
    put_bars(d, "AMD", SESS, -0.05)
    U.grade_candidates(d, SESS)
    assert weights(d)["geopolitical"] == pytest.approx(1.05)  # two rows of one story: 0.025 each
    with d.session_factory() as s:
        set_kv(s, U.WEIGHTS_KEY, {"geopolitical": 1.59})
        s.commit()
    U.record_candidates(d, [cluster(cid=5)], ["NVDA"], MARKET_OPEN_NOW)
    U.grade_candidates(d, SESS)
    assert weights(d)["geopolitical"] == pytest.approx(U.W_MAX)


def test_missing_bar_stays_ungraded_then_grades():
    d = make_deps(frames={})
    _one(d)
    put_bars(d, "NVDA", previous_trading_day(SESS), 0.0)
    assert U.grade_candidates(d, SESS) == 0 and not rows(d)[0].graded
    assert U.grade_candidates(d, previous_trading_day(SESS)) == 0  # reaction session not reached yet


def test_short_history_graded_not_learned():
    d = make_deps(frames={})
    _one(d, debated=True)
    put_bars(d, "NVDA", SESS, -0.05, n_prior=5)
    U.grade_candidates(d, SESS)
    r = rows(d)[0]
    assert r.graded and r.urgent is None and weights(d) == {}


def test_summary_text_shows_slots_and_verdict():
    d = make_deps(frames={})
    _one(d, debated=True)
    put_bars(d, "NVDA", SESS, -0.05)
    U.grade_candidates(d, SESS)
    text = U.summary_text(d, MARKET_OPEN_NOW)
    assert "이번 장(2024-06-04) 1/3" in text and "긴급" in text and "전쟁" in text
