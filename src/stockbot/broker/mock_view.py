"""C50: the 한국투자증권 모의투자 account (STOCKBOT_KIS_MOCK_*), READ ONLY, shown next to the bot's own holdings on
the web home page and in Telegram /positions. The bot never orders on this account (it trades its own paper
ledger, or the live account); only positions and USD cash are read.

The result (including a failure) is kept for TTL_S so a refreshing page does not hit KIS each time; a failure is
shown as text, never raised.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable

from stockbot.secrets_filter import redact

TTL_S = 60.0


def kis_mock_holdings(deps, clock: Callable[[], float] = time.monotonic) -> dict:
    broker = getattr(deps, "mock_broker", None)
    if broker is None:
        return {"configured": False}
    lock = deps.__dict__.setdefault("_kis_mock_lock", threading.Lock())
    with lock:
        cached = deps.__dict__.get("_kis_mock_cache")
        now = clock()
        if cached is not None and now - cached[0] < TTL_S:
            return cached[1]
        view: dict = {"configured": True, "error": None, "positions": [], "cash": None, "equity": None,
                      "at": datetime.now(timezone.utc).isoformat()}
        try:
            pos = broker.positions()
            cash = float(broker.cash())
            view["positions"] = [{**p.model_dump(), "value": p.value, "pnl_pct": p.pnl_pct}
                                 for p in sorted(pos.values(), key=lambda p: -p.value)]
            view["cash"] = cash
            view["equity"] = cash + sum(p.value for p in pos.values())
        except Exception as e:  # noqa: BLE001 - shown as text: the page and /positions keep working
            view["error"] = redact(f"{type(e).__name__}: {e}")[:200]
        deps.__dict__["_kis_mock_cache"] = (now, view)
        return view


def kis_mock_lines(deps) -> list[str]:
    """Telegram /positions section for the mock account."""
    v = kis_mock_holdings(deps)
    if not v["configured"]:
        return ["[한투 모의투자 계좌] 모의투자 계좌 미연결 (서버에 STOCKBOT_KIS_MOCK_APP_KEY·APP_SECRET·ACCOUNT 필요)"]
    if v["error"]:
        return [f"[한투 모의투자 계좌] 읽기 실패: {v['error']}"]
    lines = [f"[한투 모의투자 계좌] 총 ${v['equity']:,.2f} (달러 현금 ${v['cash']:,.2f}) · 읽기 전용"]
    if not v["positions"]:
        lines.append("보유 종목 없음")
    lines += [f"{p['ticker']}: {p['qty']}주 평단 ${p['avg_price']:,.2f} 현재 ${p['last_price']:,.2f} "
              f"({p['pnl_pct']:+.1%})" for p in v["positions"]]
    return lines
