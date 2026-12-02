"""C48: period returns (1 / 3 / 6 / 12 months, everything, a date range) on Telegram (text + chart) and the web."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from pipe_fakes import NOW, make_deps

from stockbot.models import EquitySnapshot
from stockbot.report.perf import months_back, parse_period, period_stats, perf_reply
from stockbot.telegram.commands import CommandService

T = NOW + timedelta(hours=2)
TODAY = date(2025, 6, 30)


def _seed(deps, days=400, start=date(2024, 6, 1)):
    """Equity +$10 a day from $10,000, SPY +0.5 a day from 500."""
    with deps.session_factory() as s:
        for k in range(days):
            s.add(EquitySnapshot(date=start + timedelta(days=k), equity=10_000 + 10 * k, cash=0, spy_close=500 + 0.5 * k))
        s.commit()


def test_months_back_clamps_the_day():
    assert months_back(date(2025, 3, 31), 1) == date(2025, 2, 28)
    assert months_back(date(2025, 1, 15), 12) == date(2024, 1, 15)
    assert months_back(date(2025, 1, 15), 3) == date(2024, 10, 15)


@pytest.mark.parametrize("arg,expect", [
    ("", (None, None, "전체")), ("전체", (None, None, "전체")), ("1m", (date(2025, 5, 30), None, "최근 1개월")),
    ("3개월", (date(2025, 3, 30), None, "최근 3개월")), ("6m", (date(2024, 12, 30), None, "최근 6개월")),
    ("12m", (date(2024, 6, 30), None, "최근 12개월")),
    ("2025-01-01~2025-03-31", (date(2025, 1, 1), date(2025, 3, 31), "2025-01-01 ~ 2025-03-31")),
    ("2025-01-01", (date(2025, 1, 1), None, "2025-01-01 ~ 지금")),
])
def test_parse_period(arg, expect):
    assert parse_period(arg, TODAY) == expect


@pytest.mark.parametrize("bad", ["2m", "2025-13-01", "2025-03-01~2025-01-01", "어제"])
def test_parse_period_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_period(bad, TODAY)


def test_period_return_starts_from_the_value_at_the_period_start():
    deps = make_deps()
    _seed(deps)
    st = period_stats(deps, date(2025, 1, 1), date(2025, 3, 31))
    k0, k1 = (date(2025, 1, 1) - date(2024, 6, 1)).days, (date(2025, 3, 31) - date(2024, 6, 1)).days
    assert st["start"] == "2025-01-01" and st["end"] == "2025-03-31" and not st["partial"]
    assert st["ret"] == pytest.approx((10_000 + 10 * k1) / (10_000 + 10 * k0) - 1)
    assert st["spy_ret"] == pytest.approx((500 + 0.5 * k1) / (500 + 0.5 * k0) - 1)
    assert st["curve"][0]["equity_pct"] == 0 and len(st["curve"]) == k1 - k0 + 1


def test_a_period_before_the_records_is_marked_partial_and_empty_is_none():
    deps = make_deps()
    assert period_stats(deps, None, None) is None
    _seed(deps, days=10, start=date(2025, 6, 20))
    st = period_stats(deps, date(2025, 1, 1), None)
    assert st["partial"] and st["start"] == "2025-06-20"
    assert period_stats(deps, date(2024, 1, 1), date(2024, 2, 1)) is None


def test_telegram_perf_periods_send_text_and_a_chart():
    deps = make_deps()
    _seed(deps)
    svc = CommandService(deps, deps.settings)
    r = svc.handle_text(111, "/perf 3m", T)
    assert "최근 3개월 수익률" in r.text and "SPY" in r.text and r.photo[:8] == b"\x89PNG\r\n\x1a\n"
    r = svc.handle_text(111, "/perf 2024-07-01~2024-12-31", T)
    assert "2024-07-01 ~ 2024-12-31" in r.text and r.photo
    r = svc.handle_text(111, "/perf", T)
    assert "최근 3개월" in r.text and "6개월" in r.text and "12개월" in r.text and r.photo
    r = svc.handle_text(111, "/perf 2m", T)
    assert "사용법" in r.text and r.photo is None


def test_perf_reply_without_records_has_no_chart():
    deps = make_deps()
    text, png = perf_reply(deps, "1m", TODAY)
    assert "기록이 없습니다" in text and png is None


def test_web_perf_api():
    from stockbot.web.app import create_app
    deps = make_deps()
    _seed(deps)
    c = TestClient(create_app(deps, deps.settings, static_dir=None, now_fn=lambda: T))
    assert c.get("/api/perf").status_code == 401
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    j = c.get("/api/perf?period=6m").json()
    assert j["label"] == "최근 6개월" and j["stats"]["ret"] > 0 and j["stats"]["curve"]
    j = c.get("/api/perf?start=2024-07-01&end=2024-08-01").json()
    assert j["stats"]["start"] == "2024-07-01" and j["stats"]["end"] == "2024-08-01"
    assert c.get("/api/perf?period=9m").status_code == 422


def test_telegram_poller_sends_the_chart_before_the_text():
    from stockbot.telegram.bot import TelegramPoller
    from stockbot.telegram.commands import Reply

    calls = []

    class Svc:
        def handle_text(self, chat, text, now):
            return Reply("본문", photo=b"\x89PNGx")

    p = TelegramPoller("TOKEN", Svc())
    p.notifier._call = lambda m, payload: ({"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 111}, "text": "/perf"}}]} if m == "getUpdates" else {"ok": True})
    p.notifier.send_photo_to = lambda chat, png, caption="": calls.append(("photo", chat)) or True
    p.notifier.send_to = lambda chat, text, buttons=None: calls.append(("text", chat, text)) or True
    p.poll_once()
    assert calls == [("photo", 111), ("text", 111, "본문")]
