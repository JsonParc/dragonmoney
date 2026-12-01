"""Descriptive OLS evidence, computed locally from closes available at the decision date."""
from __future__ import annotations

from datetime import date
import math

import pandas as pd

VERSION = "ols-evidence-v1"
WINDOW = 60
GUIDANCE = ("회귀분석은 과거 설명용 보조 근거다. 추세는 로그종가~관측순서, 시장 회귀는 "
            "종목 일수익률~SPY 일수익률(절편 포함)이다. beta는 시장 민감도이며 일 절편은 "
            "무위험수익률을 뺀 알파가 아니다. r2는 표본 내 설명력이며 상승 확률·예측 정확도가 아니다. "
            "추세선 이격은 저평가·평균회귀 보장이 아니다. unavailable 항목은 근거로 쓰지 말고 "
            "결측·오래된 자료와 다른 지표를 함께 고려하라. 이 수치로 목표가를 외삽하지 마라.")


def _closes(bars: pd.DataFrame, as_of: date) -> pd.Series:
    if bars.empty or "close" not in bars:
        return pd.Series(dtype=float)
    s = bars["close"].copy()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
    s = s.loc[s.index <= pd.Timestamp(as_of)].sort_index()
    if s.index.has_duplicates:
        raise ValueError("duplicate dates")
    s = pd.to_numeric(s, errors="coerce")
    return s.where(s.map(lambda v: math.isfinite(v) and v > 0))


def _fit(x, y):
    n = len(x)
    mx, my = math.fsum(x) / n, math.fsum(y) / n
    xx = math.fsum((v - mx) ** 2 for v in x)
    if xx <= 1e-20:
        return None
    slope = math.fsum((a - mx) * (b - my) for a, b in zip(x, y)) / xx
    intercept = my - slope * mx
    residuals = [b - (intercept + slope * a) for a, b in zip(x, y)]
    total = math.fsum((v - my) ** 2 for v in y)
    r2 = max(0.0, min(1.0, 1 - math.fsum(v * v for v in residuals) / total)) if total > 1e-20 else None
    return slope, intercept, r2, residuals


def _period(s):
    return {"n": len(s), "start": s.index[0].date().isoformat(), "end": s.index[-1].date().isoformat()}


def regression_evidence(bars: pd.DataFrame, spy: pd.DataFrame, as_of: date) -> dict:
    missing = {"status": "unavailable", "reason": "insufficient_or_invalid_data"}
    out = {"version": VERSION, "as_of": as_of.isoformat(),
           "trend": dict(missing), "market": dict(missing)}
    try:
        stock = _closes(bars, as_of)
    except (ValueError, TypeError):
        return out
    tail = stock.tail(WINDOW)
    if len(tail) == WINDOW and tail.notna().all():
        y = [math.log(v) for v in tail]
        slope, _, r2, residuals = _fit(list(range(WINDOW)), y)
        out["trend"] = {"status": "ok", **_period(tail), "log_slope_per_observation": slope,
                        "r2": r2, "last_vs_fitted_pct": math.expm1(residuals[-1]) * 100}
    try:
        market = _closes(spy, as_of)
    except (ValueError, TypeError):
        return out
    # Keep the union calendar and never fill gaps: both returns must span the same two dates.
    prices = pd.concat([stock.rename("stock"), market.rename("spy")], axis=1).sort_index()
    returns = prices.pct_change(fill_method=None).tail(WINDOW)
    if len(returns) == WINDOW and returns.notna().all().all():
        x, y = returns["spy"].tolist(), returns["stock"].tolist()
        if all(math.isfinite(v) for v in x + y):
            fit = _fit(x, y)
            if fit is not None:
                beta, intercept, r2, _ = fit
                out["market"] = {"status": "ok", **_period(returns), "benchmark": "SPY",
                                 "beta": beta, "daily_intercept_pct": intercept * 100, "r2": r2}
            else:
                out["market"] = {"status": "unavailable", "reason": "constant_benchmark_returns"}
    return out
