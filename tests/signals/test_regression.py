import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from stockbot.signals.regression import regression_evidence


def bars(values):
    return pd.DataFrame({"close": values}, index=pd.bdate_range("2024-01-01", periods=len(values)))


def test_exact_log_trend_and_point_in_time_excludes_future_rows():
    stock = bars(100 * np.exp(np.arange(80) * .01))
    as_of = stock.index[60].date()
    pack = regression_evidence(stock, stock, as_of)
    trend = pack["trend"]
    assert trend["n"] == 60 and trend["end"] == as_of.isoformat()
    assert trend["log_slope_per_observation"] == pytest.approx(.01)
    assert trend["r2"] == pytest.approx(1)
    assert trend["last_vs_fitted_pct"] == pytest.approx(0, abs=1e-9)
    stock.loc[stock.index[61]:, "close"] = 999999
    assert regression_evidence(stock, stock, as_of) == pack


def test_market_beta_and_intercept_from_known_daily_returns():
    x = np.sin(np.arange(60)) * .01
    market = bars(np.r_[100, 100 * np.cumprod(1 + x)])
    stock = bars(np.r_[50, 50 * np.cumprod(1 + .001 + 1.5 * x)])
    pack = regression_evidence(stock, market, stock.index[-1].date())
    assert pack["market"]["beta"] == pytest.approx(1.5)
    assert pack["market"]["daily_intercept_pct"] == pytest.approx(.1)
    assert pack["market"]["r2"] == pytest.approx(1)
    json.dumps(pack, allow_nan=False)


def test_flat_series_has_no_misleading_fit_or_beta():
    stock = bars([100.] * 61)
    pack = regression_evidence(stock, stock, stock.index[-1].date())
    assert pack["trend"]["r2"] is None
    assert pack["trend"]["log_slope_per_observation"] == 0
    assert pack["market"]["status"] == "unavailable"


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_invalid_close_disables_affected_analysis(bad):
    stock = bars(np.arange(61) + 100.)
    stock.iloc[-1, 0] = bad
    pack = regression_evidence(stock, stock, stock.index[-1].date())
    assert pack["trend"]["status"] == pack["market"]["status"] == "unavailable"
    json.dumps(pack, allow_nan=False)


def test_short_history_missing_day_and_missing_spy_are_explicit():
    short = bars([100.] * 10)
    assert regression_evidence(short, short, date(2025, 1, 1))["trend"]["status"] == "unavailable"
    stock = bars(np.arange(61) + 100.)
    for market in (stock.drop(stock.index[30]), pd.DataFrame()):
        pack = regression_evidence(stock, market, stock.index[-1].date())
        assert pack["trend"]["status"] == "ok"
        assert pack["market"]["status"] == "unavailable"


def test_context_prompt_routing_and_persisted_evidence():
    from pipe_fakes import make_deps, SESSION, NOW, series
    from engine_helpers import ctx, body, engine, scripted_router, SEAT_IDS, W1
    from stockbot.pipeline.context import build_context
    from stockbot.debate.prompts import seat_prompt
    from stockbot.debate.seats import DEFAULT_SEATS
    d = make_deps(frames={"AAPL": series(100, 120, n=80), "SPY": series(400, 410, n=80)})
    d.prices.ensure(["AAPL", "SPY"], SESSION - timedelta(days=200), SESSION)
    evidence = build_context(d, "AAPL", SESSION, "regular", None, NOW).regression
    assert evidence["version"] == "ols-evidence-v1"
    assert evidence["trend"]["status"] == evidence["market"]["status"] == "ok"
    context = ctx(regression=evidence)
    for seat in DEFAULT_SEATS:
        request = seat_prompt(seat, context, 0, [])
        expected = seat.team == "chart" or seat.seat_id == "news_macro"
        assert ("[회귀분석: Python 계산]" in request.user) == expected
        if expected:
            assert "상승 확률·예측 정확도가 아니다" in request.user
    result = engine(scripted_router({s: [body("HOLD")] for s in SEAT_IDS})).run(context, W1)
    assert result.meta["regression"] == evidence
