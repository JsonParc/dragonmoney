"""Final review I1 (+ Codex re-review §7.8): the drawdown circuit breaker follows the bot's own money.

Real mode: drawdown equity = budget + the bot's P&L from its OWN fill ledger (sell proceeds - buy costs + the
value of the bot's remaining shares at the KIS balance's CURRENT price, now_pric2, read at that moment; never the
price store's possibly old closes, never an average price, Codex §7.10). KIS cash and KIS averages are never used, so deposits, withdrawals,
dollar moves and the user's own buys (even of the same ticker) do not move it. The peak is stored as a P&L level,
so changing the budget does not trip the breaker. /resetpeak (PIN) fixes the peak at the level verified when the
command runs, and refuses when that level is not positive or cannot be read."""
import itertools
import math
from datetime import timedelta

from kis_fake import BALANCE_PATH, PRESENT_PATH, balance_body, present_balance_body
from sqlalchemy import select
from test_switching import NOW, OLD, build, kv, read_kv

from stockbot.broker.ops import reset_peak
from stockbot.config import RiskConfig
from stockbot.models import OrderRow
from stockbot.pipeline.context import portfolio_view
from stockbot.risk.portfolio import PortfolioView
from stockbot.risk.rules import circuit_breaker_tripped
from stockbot.telegram.commands import CommandService

_seq = itertools.count(1)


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


def fill(d, side, ticker="AAPL", qty=1, price=100.0, realized=None):
    """One filled live row of the bot's own (its ledger)."""
    n = next(_seq)
    at = (OLD + timedelta(days=1, minutes=n)).replace(tzinfo=None)
    with d.session_factory() as s:
        s.add(OrderRow(idempotency_key=f"ledger:{n}", ticker=ticker, side=side, qty=qty,
                       kind="new_buy" if side == "buy" else "sell", limit_price=price, status="filled",
                       fill_qty=qty, fill_price=price, realized_pnl=realized, created_at=at, filled_at=at,
                       message=f"ODNO={9000 + n};ODT=20200102", broker="kis_live"))
        s.commit()


def loss(d, amount, ticker="AAPL"):
    """A closed round trip of the bot losing `amount` dollars."""
    fill(d, "buy", ticker, 1, 1000.0)
    fill(d, "sell", ticker, 1, 1000.0 - amount)


# ------------------------------------------------------------------ the basis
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
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "150.00")])
    assert tripped(d)[0] is False
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "100.00")])
    hit, pf = tripped(d, {"AAPL": 150.0})                     # -$150 of $500 = -30% (KIS price, not the store)
    assert hit is True
    assert pf.drawdown_equity == 350.0 and pf.peak_equity == 500.0


def test_manual_buy_of_the_same_ticker_does_not_hide_the_bots_loss():
    """Codex §7.8 P1: the KIS average mixes the user's cheaper shares in; the bot's ledger does not."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "100.00")])
    assert tripped(d)[0] is True
    account(fake, d, "700.00", [("AAPL", 6, "125.00", "100.00")])   # user bought 3 @ $100 in the app
    hit, pf = tripped(d)
    assert hit is True and pf.drawdown_equity == 350.0          # still -$150 (-30%), not -$75


def test_realized_losses_count_from_the_ledger_not_the_stored_pnl():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", price=1000.0)
    fill(d, "sell", price=880.0, realized=-5.0)                # stored P&L used the mixed KIS average
    hit, pf = tripped(d)
    assert hit is True and pf.drawdown_equity == 380.0         # -$120 by the ledger: -24%


def test_gains_raise_the_peak_and_a_giveback_trips():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=10, price=50.0)
    account(fake, d, "1000.00", [("AAPL", 10, "50.00", "75.00")])
    assert tripped(d)[0] is False                             # +$250: peak 750
    assert read_kv(d, "kis_live_peak_pnl") == 250.0
    account(fake, d, "1000.00", [("AAPL", 10, "50.00", "59.00")])
    assert tripped(d)[0] is True                              # 590 / 750 = -21%


def test_bot_shares_missing_from_the_account_count_as_lost():
    """Shares the ledger says the bot holds but KIS does not (sold by hand): no value (fail closed)."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=40.0)
    account(fake, d, "1000.00", [("AAPL", 1, "40.00", "40.00")])
    hit, pf = tripped(d)
    assert pf.drawdown_equity == 420.0 and hit is False        # 2 shares unaccounted: -$80


def test_unreadable_ledger_trips_but_does_not_raise():
    """A bot fill without a price: the breaker blocks buys; the view still works (stop-losses must run)."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", price=100.0)
    with d.session_factory() as s:
        s.execute(OrderRow.__table__.update().values(fill_price=None))
        s.commit()
    hit, pf = tripped(d)
    assert hit is True and math.isnan(pf.drawdown_equity)
    assert read_kv(d, "kis_live_peak_pnl") is None             # nothing unreadable is stored


def test_raising_the_budget_never_trips():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    assert tripped(d)[0] is False
    set_budget(d, 5000)
    assert tripped(d)[0] is False


def test_non_positive_bot_capital_always_trips():
    """Codex §7.8 P2: budget $500, P&L -$600 (and a stored peak at the same level) still trips."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 600.0)
    kv(d, "kis_live_peak_pnl", -600.0)                         # as if the peak had been re-based there
    hit, pf = tripped(d)
    assert hit is True and pf.drawdown_equity == -100.0


def test_paper_rule_unchanged_for_a_zero_peak():
    assert circuit_breaker_tripped(PortfolioView(cash=0, positions={}, peak_equity=0), RiskConfig()) is False


# ------------------------------------------------------------------ /resetpeak
def test_resetpeak_rebases_after_a_trip_and_needs_the_pin():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 50.0)
    assert tripped(d)[0] is False                              # peak 0, P&L -50: -10%
    loss(d, 70.0, ticker="MSFT")
    assert tripped(d)[0] is True                               # -120: -24%
    svc = CommandService(d, d.settings)
    assert "PIN" in ask(svc, "/resetpeak")
    ask(svc, "9999")                                           # wrong PIN: nothing changes
    assert tripped(d)[0] is True
    assert "PIN" in ask(svc, "/resetpeak")
    text = ask(svc, "1234")
    assert "고점" in text and "$380" in text
    assert read_kv(d, "kis_live_peak_pnl") == -120.0           # fixed when the command ran
    assert tripped(d)[0] is False
    loss(d, 80.0, ticker="NVDA")                               # 300 / 380 = -21%: a new loss still trips
    assert tripped(d)[0] is True


def test_resetpeak_fixes_the_level_at_command_time():
    """Codex §7.8 P2(3): a loss after the command but before the next check must not be absorbed."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 120.0)
    assert tripped(d)[0] is True
    reset_peak(d, NOW)                                         # bot capital now $380
    loss(d, 80.0, ticker="MSFT")                               # before any portfolio view
    hit, pf = tripped(d)
    assert hit is True and pf.peak_equity == 380.0             # 300 / 380 - 1 = -21%


def test_resetpeak_refuses_non_positive_capital():
    """Codex §7.8 P2: re-basing at -$100 would switch the breaker off."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 600.0)
    assert tripped(d)[0] is True
    before = read_kv(d, "kis_live_peak_pnl")
    text = reset_peak(d, NOW)
    assert "초기화하지 않았습니다" in text
    assert read_kv(d, "kis_live_peak_pnl") == before
    assert tripped(d)[0] is True


def test_resetpeak_refuses_an_unreadable_ledger():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", price=100.0)
    with d.session_factory() as s:
        s.execute(OrderRow.__table__.update().values(fill_price=None))
        s.commit()
    assert "초기화하지 않았습니다" in reset_peak(d, NOW)
    assert read_kv(d, "kis_live_peak_pnl") is None


def test_paper_resetpeak_rebases_the_paper_peak():
    d, sw, fake = build(mode="paper")
    sw.paper.update_peak(20_000.0)                             # an old high-water mark
    pf = portfolio_view(d, Mkt())
    assert circuit_breaker_tripped(pf, d.runtime().risk) is True
    svc = CommandService(d, d.settings)
    ask(svc, "/resetpeak")
    ask(svc, "1234")
    assert sw.paper.peak_equity() == pf.equity                 # fixed at command time
    pf = portfolio_view(d, Mkt())
    assert circuit_breaker_tripped(pf, d.runtime().risk) is False


def test_resetpeak_touches_no_order_and_keeps_a_user_pause():
    d, sw, fake = build(cash="1000.00")
    cfg = d.runtime()
    cfg.mode.paused, cfg.mode.pause_reason = True, "사용자 일시정지"
    d.save_runtime(cfg)
    svc = CommandService(d, d.settings)
    ask(svc, "/resetpeak")
    assert "/resume" in ask(svc, "1234")
    assert d.runtime().mode.paused
    with d.session_factory() as s:                             # no order rows touched
        assert s.execute(select(OrderRow)).first() is None


def test_dashboard_reports_the_drawdown_basis():
    from stockbot.web.views import dashboard
    d, sw, fake = build(cash="100.00")
    set_budget(d, 500)
    data = dashboard(d, NOW)
    assert data["drawdown_equity"] == 500.0 and data["peak_equity"] == 500.0   # not the $100 of account cash


def test_dashboard_survives_an_unreadable_ledger():
    import json
    from stockbot.web.views import dashboard
    d, sw, fake = build(cash="100.00")
    fill(d, "buy", price=100.0)
    with d.session_factory() as s:
        s.execute(OrderRow.__table__.update().values(fill_price=None))
        s.commit()
    data = dashboard(d, NOW)
    json.dumps(data, allow_nan=False, default=str)             # strict JSON: no NaN
    assert data["drawdown_equity"] is None and data["peak_equity"] is None


# ------------------------------------------------------------------ Codex §7.10: valuation price
def test_missing_price_store_close_never_falls_back_to_the_account_average():
    """Codex §7.10 repro: empty price store, mixed KIS average $125, current $100. /resetpeak must fix the real
    bot capital ($350), never $425 (the average used as a price)."""
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "700.00", [("AAPL", 6, "125.00", "100.00")])
    hit, pf = tripped(d)                                       # Mkt() has no AAPL price at all
    assert hit is True and pf.drawdown_equity == 350.0
    text = reset_peak(d, NOW)                                  # the store has no AAPL bars either
    assert "$350" in text and "$425" not in text
    assert read_kv(d, "kis_live_peak_pnl") == -150.0


def test_stale_store_close_is_not_used():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "100.00")])
    hit, pf = tripped(d, {"AAPL": 150.0})                      # an old close says no loss; KIS says -$150
    assert hit is True and pf.drawdown_equity == 350.0


def test_no_current_kis_price_blocks_buys_and_refuses_reset():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "0")])
    hit, pf = tripped(d, {"AAPL": 150.0})
    assert hit is True and math.isnan(pf.drawdown_equity)
    assert "초기화하지 않았습니다" in reset_peak(d, NOW)
    assert read_kv(d, "kis_live_peak_pnl") is None


def test_unknown_basis_blocks_buys_without_a_pin_pause():
    """An unreadable basis stops buys every cycle until it is readable again; it is not persisted as a pause
    (that would need /resume for what may be a one-off data gap)."""
    from stockbot.pipeline.daily import DailyCycle
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    fill(d, "buy", qty=3, price=150.0)
    account(fake, d, "1000.00", [("AAPL", 3, "150.00", "0")])
    pf = portfolio_view(d, Mkt())
    trips = DailyCycle(d)._guards(NOW.date(), NOW, pf, d.runtime())
    assert not any("서킷브레이커" in t for t in trips)
    assert circuit_breaker_tripped(pf, d.runtime().risk) is True   # still no new buys this cycle


# ------------------------------------------------------------------ /resetpeak: easy to manage
def test_resetpeak_also_lifts_a_pause_caused_only_by_the_breaker():
    from stockbot.pause import BREAKER
    from stockbot.pipeline.daily import DailyCycle
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 120.0)
    DailyCycle(d)._pause([(BREAKER, "서킷브레이커: 고점 대비 -24.0% (해제: /resetpeak, PIN)")])  # the real path
    text = reset_peak(d, NOW)
    assert not d.runtime().mode.paused and "다시 허용" in text


def test_resetpeak_keeps_a_pause_with_other_reasons():
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 120.0)
    for reason in ("서킷브레이커: 고점 대비 -24.0%; 연속 손실 5회", "실계좌에 봇이 모르는 보유/주문", "사용자 일시정지"):
        cfg = d.runtime()
        cfg.mode.paused, cfg.mode.pause_reason = True, reason
        d.save_runtime(cfg)
        text = reset_peak(d, NOW)
        assert d.runtime().mode.paused and "/resume" in text, reason


def test_resetpeak_never_lifts_an_emergency_stop():
    from stockbot.telegram.commands import set_halted
    d, sw, fake = build(cash="1000.00")
    set_budget(d, 500)
    loss(d, 120.0)
    cfg = d.runtime()
    cfg.mode.paused, cfg.mode.pause_reason = True, "서킷브레이커: 고점 대비 -24.0%"
    d.save_runtime(cfg)
    set_halted(d)
    reset_peak(d, NOW)
    m = d.runtime().mode
    assert m.halted and m.paused
