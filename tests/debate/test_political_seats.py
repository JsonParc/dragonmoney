"""C52: one political analyst per team (5:5). The chart-team one sees only the dates and kinds of past political
events and how this stock moved after them; the news-team one reads political / policy news."""
from datetime import date, datetime, timedelta, timezone

from engine_helpers import SEATS, ctx

from stockbot.debate.cards import CARDS, vocabulary_text
from stockbot.debate.prompts import seat_prompt
from stockbot.debate.seats import DEFAULT_SEATS
from stockbot.llm.router import DEFAULT_CHAINS, SEAT_IDS
from stockbot.sentiment.impact import POLITICAL_TAGS, tags_for


def test_one_political_seat_per_team_five_each():
    by = {s.seat_id: s for s in DEFAULT_SEATS}
    assert by["chart_political"].team == "chart" and by["news_political"].team == "news"
    assert sum(s.team == "chart" for s in DEFAULT_SEATS) == sum(s.team == "news" for s in DEFAULT_SEATS) == 5


def test_political_news_gets_tagged():
    assert "fiscal" in tags_for("Government shutdown looms as debt ceiling talks stall")
    assert "legislation" in tags_for("Senate passes bill on chip subsidies")
    assert "legislation" in tags_for("President signs executive order on drug prices")
    assert "election" in tags_for("Polls tighten ahead of the midterm election")
    assert {"election", "fiscal", "legislation", "tariff", "geopolitical", "regulation"} == POLITICAL_TAGS


def test_news_political_reads_political_news_only_it():
    c = ctx(political_digest=["[확인됨·출처 3곳] New tariffs on chips announced"],
            political_reactions=["2026-11-20 tariff (심각도 4) → 1일 -2.0%, 5일 -4.1%"])
    news_pol = seat_prompt(SEATS["news_political"], c, 0, []).user
    assert "New tariffs on chips" in news_pol and "1일 -2.0%" not in news_pol
    assert "New tariffs on chips" not in seat_prompt(SEATS["news_news"], c, 0, []).user


def test_chart_political_sees_reactions_not_news_text():
    c = ctx(political_digest=["[확인됨·출처 3곳] New tariffs on chips announced"], news_digest=["WAR NEWS"],
            political_reactions=["2026-11-20 tariff (심각도 4) → 1일 -2.0%, 5일 -4.1%"])
    user = seat_prompt(SEATS["chart_political"], c, 0, []).user
    assert "1일 -2.0%" in user and "New tariffs on chips" not in user and "WAR NEWS" not in user
    assert "1일 -2.0%" not in seat_prompt(SEATS["chart_trend"], c, 0, []).user


def test_chart_political_without_history_is_told_so():
    user = seat_prompt(SEATS["chart_political"], ctx(), 0, []).user
    assert "정치 사건 기록 없음" in user


def test_political_seats_have_free_chains_without_gemini_flash():
    for seat in ("chart_political", "news_political"):
        assert seat in SEAT_IDS and DEFAULT_CHAINS[seat] and "gemini" not in DEFAULT_CHAINS[seat]


def test_political_cards_exist():
    for c in ("TARIFF_HIKE", "TARIFF_RELIEF", "SANCTIONS", "ELECTION_RISK", "POLICY_SUPPORT", "FISCAL_RISK",
              "POLITICAL_EVENT_DROP", "POLITICAL_EVENT_RECOVERY"):
        assert c in CARDS and c in vocabulary_text()


def test_context_builds_political_inputs():
    """build_context: political news from the last 72 h (any ticker), and reactions after memoed political events."""
    from pipe_fakes import MARKET_OPEN_NOW, make_deps, series

    from stockbot.models import NewsClusterRow, NewsMemoRow
    from stockbot.pipeline.context import build_context

    frames = {"NVDA": series(100, 110, n=60)}
    d = make_deps(frames=frames)
    as_of = frames["NVDA"].index[-1].date()
    event_day = frames["NVDA"].index[-10].date()
    d.prices.ensure(["NVDA"], frames["NVDA"].index[0].date(), as_of)
    at = datetime.combine(as_of, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=20)
    with d.session_factory() as s:
        s.add(NewsClusterRow(first_seen=(at - timedelta(hours=5)).replace(tzinfo=None),
                             last_seen=(at - timedelta(hours=5)).replace(tzinfo=None),
                             headline="New tariffs on chips announced", tickers=[], tags=["tariff"],
                             verification="confirmed", independent_sources=3, best_tier=1, severity=4))
        s.add(NewsMemoRow(cluster_id=999, first_seen=datetime.combine(event_day, datetime.min.time()) + timedelta(hours=15),
                          last_seen=datetime.combine(event_day, datetime.min.time()) + timedelta(hours=15),
                          tickers=[], tags=["tariff"], severity=4, verification="confirmed", sources=2,
                          headline="Old tariff headline"))
        s.commit()
    c = build_context(d, "NVDA", as_of, "regular", None, news_as_of=at)
    assert any("New tariffs on chips" in x for x in c.political_digest)
    (line,) = c.political_reactions
    assert line.startswith(event_day.isoformat()) and "tariff" in line and "1일" in line and "5일" in line
    assert "Old tariff headline" not in line                      # the chart team sees dates and kinds, not text
