"""C51: news is not sent to Telegram (only emergency debates are); important news is kept as a one-line memo; raw
news is forgotten after 7 days (memos stay)."""
from datetime import datetime, timedelta, timezone

from engine_helpers import SEAT_IDS, body
from pipe_fakes import MARKET_OPEN_NOW, hold, make_deps, news, series

from stockbot.data.news_memory import forget_old_news, recent_memos, update_memos
from stockbot.models import NewsClusterRow, NewsMemoRow, NewsRow
from stockbot.pipeline.news_watch import NewsWatcher, ingest_news

WAR = ("War breaks out, oil prices surge 12%", "War breaks out as oil prices surge 12 percent")


def _deps():
    d = make_deps(script={s: [body("SELL")] for s in SEAT_IDS}, frames={"NVDA": series(100, 100)})
    hold(d, "NVDA")
    d.clock.now = MARKET_OPEN_NOW
    return d


def _memos(d):
    with d.session_factory() as s:
        return s.query(NewsMemoRow).all()


def test_important_cluster_becomes_one_memo():
    d = _deps()
    d.news_sources[0].queue(news(WAR[0], "cnbc.com"), news(WAR[1], "marketwatch.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    (m,) = _memos(d)
    assert m.headline.startswith("War breaks out") and m.severity >= 4 and m.verification == "confirmed"
    assert m.sources == 2 and m.cluster_id is not None


def test_minor_and_contradicted_are_not_memoed():
    d = _deps()
    d.news_sources[0].queue(news("NVIDIA opens new office", "cnbc.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    assert _memos(d) == []
    with d.session_factory() as s:
        s.add(NewsClusterRow(first_seen=MARKET_OPEN_NOW.replace(tzinfo=None), last_seen=MARKET_OPEN_NOW.replace(tzinfo=None),
                             headline="Company denies war rumor", tickers=["NVDA"], tags=[], verification="contradicted",
                             independent_sources=1, best_tier=1, severity=5))
        s.commit()
    update_memos(d, MARKET_OPEN_NOW)
    assert _memos(d) == []


def test_memo_is_updated_not_duplicated():
    d = _deps()
    d.news_sources[0].queue(news(WAR[0], "cnbc.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    later = MARKET_OPEN_NOW + timedelta(minutes=10)
    d.clock.now = later
    d.news_sources[0].queue(news(WAR[1], "marketwatch.com", clock=d.clock))
    ingest_news(d, later, ["NVDA"])
    (m,) = _memos(d)
    assert m.sources == 2 and m.verification == "confirmed"


def test_long_headline_is_cut_to_160():
    d = _deps()
    d.news_sources[0].queue(news("War breaks out, oil prices surge 12% " + "x" * 300, "cnbc.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    (m,) = _memos(d)
    assert len(m.headline) <= 160


def test_unconfirmed_news_is_not_sent_to_telegram():
    d = _deps()
    d.news_sources[0].queue(news("Nvidia factory destroyed in war strike", "smallblog.net"))
    assert NewsWatcher(d).poll(MARKET_OPEN_NOW) == []
    assert d.notifier.messages == []
    assert len(_memos(d)) == 1                       # remembered, just not sent


def test_a_failing_memo_write_never_stops_the_news_watch(monkeypatch):
    # the memo is a record; an emergency debate on confirmed news must still happen if writing it fails
    import stockbot.data.news_memory as nm

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(nm, "update_memos", boom)
    d = _deps()
    d.news_sources[0].queue(news(WAR[0], "cnbc.com"), news(WAR[1], "marketwatch.com"))
    assert len(NewsWatcher(d).poll(MARKET_OPEN_NOW)) == 1


def test_state_export_includes_memos():
    from stockbot.state_file import TABLES
    assert TABLES["news_memos"] is NewsMemoRow


def test_old_news_and_clusters_are_forgotten_memos_stay():
    d = _deps()
    old = MARKET_OPEN_NOW - timedelta(days=8)
    d.clock.now = old
    d.news_sources[0].queue(news(WAR[0], "cnbc.com", clock=d.clock), news(WAR[1], "marketwatch.com", clock=d.clock))
    ingest_news(d, old, ["NVDA"])
    d.clock.now = MARKET_OPEN_NOW
    d.news_sources[0].queue(news("Bank collapse sparks contagion fears", "cnbc.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    out = forget_old_news(d, MARKET_OPEN_NOW)
    assert out == {"items": 2, "clusters": 1}
    with d.session_factory() as s:
        assert s.query(NewsRow).count() == 1 and s.query(NewsClusterRow).count() == 1
    assert any(m.headline.startswith("War breaks out") for m in _memos(d))   # the memo of the forgotten news stays


def test_maintenance_reports_forgotten_news(tmp_path):
    from stockbot.backup.service import BackupService
    d = _deps()
    old = MARKET_OPEN_NOW - timedelta(days=8)
    d.clock.now = old
    d.news_sources[0].queue(news("NVIDIA opens new office", "cnbc.com", clock=d.clock))
    ingest_news(d, old, ["NVDA"])
    out = BackupService(d, work_dir=tmp_path).maintenance(MARKET_OPEN_NOW)
    assert out["news_forgotten"] == 1


def test_recent_memos_newest_first():
    d = _deps()
    d.news_sources[0].queue(news(WAR[0], "cnbc.com"), news(WAR[1], "marketwatch.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    (m,) = recent_memos(d)
    assert m["headline"].startswith("War") and isinstance(m["tickers"], list) and m["severity"] >= 4
    assert datetime.fromisoformat(m["last_seen"]).tzinfo == timezone.utc


def test_web_memos_need_login():
    from fastapi.testclient import TestClient

    from stockbot.web.app import create_app
    d = _deps()
    d.news_sources[0].queue(news(WAR[0], "cnbc.com"), news(WAR[1], "marketwatch.com"))
    ingest_news(d, MARKET_OPEN_NOW, ["NVDA"])
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: MARKET_OPEN_NOW))
    assert c.get("/api/news/memos").status_code == 401
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    assert c.get("/api/news/memos").json()[0]["headline"].startswith("War")
