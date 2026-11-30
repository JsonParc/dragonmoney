"""Market-regime tags on several independent axes, for later per-regime analysis.

Uses only what is known at decision time: the caller passes bars up to and including the debate's
as-of date (the decision is made after that close) and the news clusters visible at that moment.
Tags are recorded, not acted on: nothing here changes a trade.
"""
from __future__ import annotations

import pandas as pd

UNKNOWN = "UNKNOWN"
EARNINGS_TAGS = {"earnings_beat", "earnings_miss"}


def _trend(close: pd.Series) -> str:
    if len(close) < 60:
        return UNKNOWN
    ma20, ma50 = close.rolling(20).mean(), close.rolling(50).mean()
    gap = ma20.iloc[-1] / ma50.iloc[-1] - 1
    slope = ma20.iloc[-1] / ma20.iloc[-11] - 1
    last = close.iloc[-1]
    if gap > 0.01 and slope > 0 and last > ma50.iloc[-1]:
        return "UPTREND"
    if gap < -0.01 and slope < 0 and last < ma50.iloc[-1]:
        return "DOWNTREND"
    return "SIDEWAYS"


def _volatility(close: pd.Series) -> str:
    """Current 20-day volatility ranked against this ticker's own recent history (not an absolute level)."""
    if len(close) < 60:
        return UNKNOWN
    vol = close.pct_change().rolling(20).std().dropna()
    hist, cur = vol.iloc[:-1], vol.iloc[-1]
    if hist.empty:
        return UNKNOWN
    rank = float((hist < cur).mean() + 0.5 * (hist == cur).mean())
    return "HIGH" if rank >= 0.8 else "LOW" if rank <= 0.2 else "NORMAL"


def _market(spy_close: pd.Series) -> str:
    if len(spy_close) < 200:
        return UNKNOWN
    last = spy_close.iloc[-1]
    ma50, ma200 = spy_close.rolling(50).mean().iloc[-1], spy_close.rolling(200).mean().iloc[-1]
    if last > ma50 and last > ma200:
        return "BULLISH"
    if last < ma50 and last < ma200:
        return "BEARISH"
    return "NEUTRAL"


def _volume(volume: pd.Series) -> str:
    if len(volume) < 21:
        return UNKNOWN
    avg = volume.iloc[-21:-1].mean()
    return "VOLUME_SPIKE" if avg > 0 and volume.iloc[-1] / avg >= 2 else "NORMAL"


def regime_tags(bars: pd.DataFrame, spy: pd.DataFrame, news_tags: list[list[str]]) -> dict[str, str]:
    """bars / spy: daily OHLCV up to the as-of date. news_tags: tag lists of the news clusters visible then."""
    close = bars["close"] if len(bars) else pd.Series(dtype=float)
    return {
        "trend": _trend(close),
        "volatility": _volatility(close),
        "market": _market(spy["close"] if len(spy) else pd.Series(dtype=float)),
        "event": "EARNINGS_NEWS" if any(EARNINGS_TAGS & set(t or []) for t in news_tags) else "NO_EVENT",
        "volume": _volume(bars["volume"] if len(bars) else pd.Series(dtype=float)),
    }
