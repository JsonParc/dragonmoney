"""Final review I1: the drawdown circuit breaker must follow the bot's own money, not the account's cash.

Real mode: drawdown equity = budget + the bot's realized P&L + unrealized P&L of the bot's own holdings. Deposits,
withdrawals, dollar moves and the user's own buys in the app change KIS cash but not this number. The peak is
stored as a P&L level, so changing the budget does not trip the breaker, and /resetpeak (PIN) re-bases it."""
from datetime import timedelta

from kis_fake import BALANCE_PATH, PRESENT_PATH, balance_body, present_balance_body
from sqlalchemy import select
from test_switching import NOW, OLD, add_bot_buy, build, read_kv

from stockbot.models import OrderRow
from stockbot.pipeline.context import portfolio_view
from stockbot.risk.rules import circuit_breaker_tripped
from stockbot.telegram.commands import CommandService


class Mkt:
    def __init__(self, prices=None):
        self.prices = prices or {}

    def last_price(self, t):
        return self.prices.get(t, 0.0)


def set_budget(d, amount):
    cfg = d.runtime()
    cfg.budget_usd = amount
    d.save_runtime(cfg)


def tripped(d, prices=None):
    pf = portfolio_view(d, Mkt(prices))
    return circuit_breaker_tripped(pf, d.runtime().risk), pf


def account(fake, d, cash, holdings=()):
    fake.set("GET", PRESENT_PATH, body=present_balance_body(cash))
    fake.set("GET", BALANCE_PATH, body=balance_body(list(holdings)))
    d.broker.live.invalidate()


def ask(svc, text):
    r = svc.handle_text(111, text, NOW)
    return r.text if r else ""


def add_bot_sell(d, ticker="AAPL", qty=1, price=100.0, pnl=-50.0):
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key=f"botsell:{ticker}:{qty}:{pnl}", ticker=ticker, side="sell", qty=qty,
                       kind="sell", limit_price=price, status="filled", fill_qty=qty, fill_price=price,
                       realized_pnl=pnl, created_at=(OLD + timedelta(days=2)).replace(tzinfo=None),
                       filled_at=(OLD + timedelta(days=2)).replace(tzinfo=None),
                       message="ODNO=777;ODT=20200103", broker="kis_live"))
        s.commit()


def test_withdrawal_does_not_trip_the_breaker():
    d, sw, fake = build(cash="5000.00")
    set_budget(d, 500)
    assert tripped(d)[0] is False
    account(fake, d, "100.00")                                 # the user moved $4,900 out of the account
    assert tripped(d)[0] is False


def test_users_own_buy_in_the_app_does_not_trip_the_breaker():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    assert tripped(d)[0] is False
    account(fake, d, "200.00", [("TSLA", 4, "200.00", "200.00")])   # bought by hand: not the bot's
    assert tripped(d)[0] is False


def test_bots_own_loss_trips_the_breaker():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    add_bot_buy(d, qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "150.00")])
    assert tripped(d, {"AAPL": 150.0})[0] is False
    hit, pf = tripped(d, {"AAPL": 100.0})                     # -$150 of a $500 budget = -30%
    assert hit is True
    assert pf.drawdown_equity == 350.0 and pf.peak_equity == 500.0


def test_realized_losses_count():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    add_bot_sell(d, pnl=-120.0)                                # -24% of the budget
    assert tripped(d)[0] is True


def test_gains_raise_the_peak_and_a_giveback_trips():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    add_bot_buy(d, qty=10, price=50.0)
    account(fake, d, "1000.00", [("AAPL", 10, "50.00", "50.00")])
    assert tripped(d, {"AAPL": 75.0})[0] is False             # +$250: peak 750
    assert read_kv(d, "kis_live_peak_pnl") == 250.0
    assert tripped(d, {"AAPL": 59.0})[0] is True              # 590 / 750 = -21%


def test_raising_the_budget_never_trips():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    assert tripped(d)[0] is False
    set_budget(d, 5000)
    assert tripped(d)[0] is False


def test_resetpeak_rebases_after_a_trip_and_needs_the_pin():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    add_bot_sell(d, pnl=-50.0)
    assert tripped(d)[0] is False                              # peak 0, pnl -50: -10%
    add_bot_sell(d, ticker="MSFT", pnl=-70.0)
    assert tripped(d)[0] is True                               # -120: -24%
    svc = CommandService(d, d.settings)
    assert "PIN" in ask(svc, "/resetpeak")
    ask(svc, "9999")                                           # wrong PIN: nothing changes
    assert tripped(d)[0] is True
    assert "PIN" in ask(svc, "/resetpeak")
    text = ask(svc, "1234")
    assert "고점" in text and "/resume" in text
    assert tripped(d)[0] is False                              # re-based at the current P&L (-120)
    assert read_kv(d, "kis_live_peak_pnl") == -120.0
    add_bot_sell(d, ticker="NVDA", pnl=-80.0)                  # 300 / 380 = -21%: a new loss still trips
    assert tripped(d)[0] is True


def test_paper_resetpeak_rebases_the_paper_peak():
    d, sw, fake = build(mode="paper")
    paper = sw.paper
    paper.update_peak(20_000.0)                                # an old high-water mark
    pf = portfolio_view(d, Mkt())
    assert circuit_breaker_tripped(pf, d.runtime().risk) is True
    svc = CommandService(d, d.settings)
    ask(svc, "/resetpeak")
    ask(svc, "1234")
    pf = portfolio_view(d, Mkt())
    assert circuit_breaker_tripped(pf, d.runtime().risk) is False
    assert pf.peak_equity == pf.equity


def test_resetpeak_does_not_unpause():
    d, sw, fake = build(cash="1000.00")
    cfg = d.runtime()
    cfg.mode.paused, cfg.mode.pause_reason = True, "서킷브레이커: 고점 대비 -24.0%"
    d.save_runtime(cfg)
    svc = CommandService(d, d.settings)
    ask(svc, "/resetpeak")
    ask(svc, "1234")
    assert d.runtime().mode.paused
    with d.session_factory() as s:                             # no order rows touched
        assert s.execute(select(OrderRow)).first() is None


def test_dashboard_reports_the_drawdown_basis():
    from stockbot.web.views import dashboard
    d, sw, fake = build(cash="100.00")
    set_budget(d, 500)
    data = dashboard(d, NOW)
    assert data["drawdown_equity"] == 500.0 and data["peak_equity"] == 500.0   # not the $100 of account cash
