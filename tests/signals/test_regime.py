import numpy as np
from helpers import make_df

from stockbot.signals.regime import UNKNOWN, regime_tags


def _trend(start, step, n=120, noise=0.0, seed=1):
    rng = np.random.default_rng(seed)
    return [start + step * k + (rng.normal(0, noise) if noise else 0.0) for k in range(n)]


FLAT_SPY = make_df([400.0] * 260)


def test_uptrend_and_downtrend():
    assert regime_tags(make_df(_trend(100, 0.5)), FLAT_SPY, [])["trend"] == "UPTREND"
    assert regime_tags(make_df(_trend(200, -0.5)), FLAT_SPY, [])["trend"] == "DOWNTREND"


def test_sideways():
    assert regime_tags(make_df(_trend(100, 0.0, noise=0.3)), FLAT_SPY, [])["trend"] == "SIDEWAYS"


def test_volatility_relative_to_own_history():
    calm_then_wild = [100 + (0.1 if k % 2 else -0.1) for k in range(200)] + \
                     [100 + (6 if k % 2 else -6) for k in range(20)]
    wild_then_calm = [100 + (6 if k % 2 else -6) for k in range(200)] + \
                     [100 + (0.1 if k % 2 else -0.1) for k in range(20)]
    assert regime_tags(make_df(calm_then_wild), FLAT_SPY, [])["volatility"] == "HIGH"
    assert regime_tags(make_df(wild_then_calm), FLAT_SPY, [])["volatility"] == "LOW"


def test_market_from_spy_moving_averages():
    up = make_df(_trend(300, 1.0, n=260))
    down = make_df(_trend(600, -1.0, n=260))
    stock = make_df(_trend(100, 0.0, n=120, noise=0.3))
    assert regime_tags(stock, up, [])["market"] == "BULLISH"
    assert regime_tags(stock, down, [])["market"] == "BEARISH"


def test_volume_spike():
    closes = _trend(100, 0.0, n=60, noise=0.3)
    vols = [1_000] * 59 + [3_000]
    assert regime_tags(make_df(closes, vols), FLAT_SPY, [])["volume"] == "VOLUME_SPIKE"
    assert regime_tags(make_df(closes), FLAT_SPY, [])["volume"] == "NORMAL"


def test_earnings_news_event():
    stock = make_df(_trend(100, 0.0, n=60, noise=0.3))
    assert regime_tags(stock, FLAT_SPY, [["earnings_beat"], ["lawsuit"]])["event"] == "EARNINGS_NEWS"
    assert regime_tags(stock, FLAT_SPY, [["lawsuit"]])["event"] == "NO_EVENT"


def test_short_history_is_unknown_not_crash():
    tags = regime_tags(make_df([100.0, 101.0, 99.0]), make_df([400.0, 401.0]), [])
    assert tags["trend"] == UNKNOWN and tags["volatility"] == UNKNOWN and tags["market"] == UNKNOWN
    assert set(tags) == {"trend", "volatility", "market", "event", "volume"}
