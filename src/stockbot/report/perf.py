"""Performance summary from the daily equity snapshots (Telegram /perf and the weekly message)."""
from __future__ import annotations

from sqlalchemy import select

from stockbot.models import EquitySnapshot


def _ret(a: float | None, b: float | None) -> float | None:
    return b / a - 1 if a and b else None


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1%}"


def perf_text(deps) -> str:
    with deps.session_factory() as s:
        snaps = s.execute(select(EquitySnapshot).order_by(EquitySnapshot.date)).scalars().all()
    if len(snaps) < 2:
        return "아직 수익률을 계산할 기록이 없습니다. 장이 며칠 지나면 채워집니다."
    first, last = snaps[0], snaps[-1]

    def window(n: int) -> tuple[float | None, float | None]:
        start = snaps[max(0, len(snaps) - 1 - n)]
        return _ret(start.equity, last.equity), _ret(start.spy_close, last.spy_close)

    total, spy_total = _ret(first.equity, last.equity), _ret(first.spy_close, last.spy_close)
    w, w_spy = window(5)
    m, m_spy = window(21)
    peak, mdd = 0.0, 0.0
    for x in snaps:
        peak = max(peak, x.equity)
        mdd = min(mdd, x.equity / peak - 1)
    lines = [f"📈 수익률 요약 ({first.date} ~ {last.date}, {len(snaps)}거래일)",
             f"총자산 ${last.equity:,.0f} — 시작 대비 {_pct(total)} (같은 기간 SPY {_pct(spy_total)})",
             f"최근 1주 {_pct(w)} (SPY {_pct(w_spy)}) · 최근 1개월 {_pct(m)} (SPY {_pct(m_spy)})",
             f"고점 대비 {_pct(last.equity / peak - 1)} · 최대 낙폭 {_pct(mdd)}"]
    pnls = getattr(deps.broker, "realized_pnls", lambda: [])()
    if pnls:
        wins = sum(1 for p in pnls if p > 0)
        lines.append(f"실현 손익 ${sum(pnls):+,.2f} · 매도 {len(pnls)}건 중 수익 {wins}건 ({wins / len(pnls):.0%})")
    v = deps.scoreboard.debate_value()
    if v["n"]:
        lines.append(f"토론 효과: 채점 {v['n']}건 · 1라운드 투표대로였다면 평균 {_pct(v['vote_avg_ret'])} "
                     f"→ 토론 후 {_pct(v['debate_avg_ret'])}")
    return "\n".join(lines)
