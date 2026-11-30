from datetime import timedelta

from pipe_fakes import NOW, SESSION, make_deps, series

from stockbot.market_calendar import previous_trading_day
from stockbot.pipeline.context import build_context


def _deps():
    # volume spike only on SESSION (the last bar)
    frames = {"SPIKE": series(100, 100, n=80, vol=1_000, last_vol=5_000)}
    d = make_deps(frames=frames)
    d.prices.ensure(["SPIKE"], SESSION - timedelta(days=200), SESSION)
    return d


def test_regime_recorded_in_context():
    d = _deps()
    ctx = build_context(d, "SPIKE", SESSION, "regular", None, NOW)
    assert ctx.regime["volume"] == "VOLUME_SPIKE"
    assert set(ctx.regime) == {"trend", "volatility", "market", "event", "volume"}


def test_regime_uses_only_data_known_at_decision_time():
    d = _deps()
    earlier = previous_trading_day(SESSION)
    ctx = build_context(d, "SPIKE", earlier, "regular", None, NOW)
    assert ctx.regime["volume"] == "NORMAL"  # the spike happens after `earlier`: must not leak in


def test_missing_spy_is_unknown_not_error():
    ctx = build_context(_deps(), "SPIKE", SESSION, "regular", None, NOW)
    assert ctx.regime["market"] == "UNKNOWN"
