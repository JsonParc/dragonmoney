"""C50: the 한국투자증권 모의투자 account's holdings, read only, next to the bot's own (paper) holdings:
web home (GET /api/kis-mock) and Telegram /positions. Nothing is ever ordered on that account."""
from datetime import timedelta

from fastapi.testclient import TestClient
from pipe_fakes import NOW, make_deps

from stockbot.broker.kis_client import KisError
from stockbot.broker.mock_view import kis_mock_holdings
from stockbot.risk.portfolio import PositionView
from stockbot.telegram.commands import CommandService

T = NOW + timedelta(hours=2)


class FakeMock:
    """Read side of KisBroker (positions / cash); counts calls, never places an order."""

    def __init__(self, positions=None, cash=1000.0, fail=None):
        self.pos = positions if positions is not None else {
            "AAPL": PositionView(ticker="AAPL", qty=3, avg_price=200.0, last_price=220.0)}
        self.cash_usd, self.fail, self.calls = cash, fail, 0

    def positions(self):
        self.calls += 1
        if self.fail:
            raise self.fail
        return dict(self.pos)

    def cash(self):
        return self.cash_usd

    def place(self, *a, **k):  # pragma: no cover - must never be reached
        raise AssertionError("no order on the mock account")


def test_not_configured_says_so():
    d = make_deps()
    assert kis_mock_holdings(d)["configured"] is False


def test_holdings_and_cash():
    d = make_deps()
    d.mock_broker = FakeMock()
    v = kis_mock_holdings(d)
    assert v["configured"] and v["error"] is None and v["cash"] == 1000.0
    (p,) = v["positions"]
    assert (p["ticker"], p["qty"], p["value"]) == ("AAPL", 3, 660.0) and abs(p["pnl_pct"] - 0.1) < 1e-9
    assert v["equity"] == 1660.0


def test_cached_for_a_minute_and_errors_are_shown_not_raised():
    d = make_deps()
    d.mock_broker = FakeMock(fail=KisError("token issuance failed"))
    clock = [1000.0]
    v = kis_mock_holdings(d, clock=lambda: clock[0])
    assert v["configured"] and "token" in v["error"] and v["positions"] == []
    kis_mock_holdings(d, clock=lambda: clock[0] + 30)
    assert d.mock_broker.calls == 1                      # the home page refreshing does not hit KIS every time
    kis_mock_holdings(d, clock=lambda: clock[0] + 61)
    assert d.mock_broker.calls == 2


def test_web_endpoint_needs_login_and_returns_the_account():
    from stockbot.web.app import create_app
    d = make_deps()
    d.mock_broker = FakeMock()
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: T))
    assert c.get("/api/kis-mock").status_code == 401
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    body = c.get("/api/kis-mock").json()
    assert body["configured"] and body["positions"][0]["ticker"] == "AAPL"


def test_telegram_positions_shows_both():
    d = make_deps()
    d.mock_broker = FakeMock()
    text = CommandService(d, d.settings).handle_text(111, "/positions", T).text
    assert "봇 모의 장부" in text and "한투 모의투자 계좌" in text and "AAPL: 3주" in text


def test_telegram_positions_without_a_mock_account():
    d = make_deps()
    text = CommandService(d, d.settings).handle_text(111, "/positions", T).text
    assert "봇 모의 장부" in text and "모의투자 계좌 미연결" in text
