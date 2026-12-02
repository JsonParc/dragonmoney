"""Performance summary from the daily equity snapshots (Telegram /perf and the weekly message).

C48: period returns - 1 / 3 / 6 / 12 months, everything, or a date range the user picks - as text, as a chart
image for Telegram, and as data for the web (GET /api/perf)."""
from __future__ import annotations

import calendar
import re
from datetime import date

from sqlalchemy import select

from stockbot.models import EquitySnapshot

PERIOD_MONTHS = {"1m": 1, "3m": 3, "6m": 6, "12m": 12}
PERIOD_USAGE = ("사용법: /perf (요약) · /perf 1m|3m|6m|12m|전체 · /perf 2026-12-01~2027-03-31 (직접 지정) · "
                "/perf 2026-12-01 (그날부터 지금까지)")


def months_back(d: date, n: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def parse_period(arg: str, today: date) -> tuple[date | None, date | None, str]:
    """(start, end, label). Raises ValueError with the usage text on bad input."""
    a = (arg or "").strip().lower().replace(" ", "")
    if a in ("", "all", "전체"):
        return None, None, "전체"
    a = {"1개월": "1m", "3개월": "3m", "6개월": "6m", "12개월": "12m", "1년": "12m", "1y": "12m"}.get(a, a)
    if a in PERIOD_MONTHS:
        n = PERIOD_MONTHS[a]
        return months_back(today, n), None, f"최근 {n}개월"
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:~(\d{4}-\d{2}-\d{2})?)?", a)
    if m:
        try:
            start = date.fromisoformat(m.group(1))
            end = date.fromisoformat(m.group(2)) if m.group(2) else None
        except ValueError:
            raise ValueError(PERIOD_USAGE)
        if end is not None and end < start:
            raise ValueError("끝 날짜가 시작 날짜보다 앞입니다. " + PERIOD_USAGE)
        return start, end, f"{start} ~ {end or '지금'}"
    raise ValueError(PERIOD_USAGE)


def period_stats(deps, start: date | None, end: date | None) -> dict | None:
    """Return over [start, end] measured from the last snapshot on or before `start` (the value at the start of
    the period); None when fewer than two snapshots cover it. `partial` = the records begin after `start`."""
    with deps.session_factory() as s:
        snaps = s.execute(select(EquitySnapshot).order_by(EquitySnapshot.date)).scalars().all()
    if end is not None:
        snaps = [x for x in snaps if x.date <= end]
    partial = False
    if start is not None:
        before = [x for x in snaps if x.date <= start]
        if before:
            snaps = [before[-1]] + [x for x in snaps if x.date > start]
        else:
            partial = bool(snaps)
    if len(snaps) < 2:
        return None
    base = snaps[0]
    peak, mdd, curve = 0.0, 0.0, []
    for x in snaps:
        peak = max(peak, x.equity)
        mdd = min(mdd, x.equity / peak - 1)
        curve.append({"date": x.date.isoformat(), "equity": x.equity, "spy": x.spy_close,
                      "equity_pct": x.equity / base.equity - 1 if base.equity else None,
                      "spy_pct": (x.spy_close / base.spy_close - 1) if base.spy_close and x.spy_close else None})
    last = snaps[-1]
    return {"start": base.date.isoformat(), "end": last.date.isoformat(), "partial": partial,
            "equity_start": base.equity, "equity_end": last.equity, "ret": _ret(base.equity, last.equity),
            "spy_ret": _ret(base.spy_close, last.spy_close), "mdd": mdd, "curve": curve}


def period_text(st: dict | None, label: str) -> str:
    if st is None:
        return f"📈 {label}: 이 기간에는 수익률을 계산할 기록이 없습니다 (하루치 이상 쌓여야 합니다)."
    note = " (기록 시작일부터)" if st["partial"] else ""
    return "\n".join([
        f"📈 {label} 수익률 ({st['start']} ~ {st['end']}{note})",
        f"${st['equity_start']:,.0f} → ${st['equity_end']:,.0f}: {_pct(st['ret'])} (같은 기간 SPY {_pct(st['spy_ret'])})",
        f"기간 중 최대 낙폭 {_pct(st['mdd'])}"])


def perf_chart_png(st: dict, label: str) -> bytes:
    """Bot vs SPY, % from the period start. ASCII labels only (the server image has no Korean font)."""
    import io

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    xs = [date.fromisoformat(p["date"]) for p in st["curve"]]
    fig, ax = plt.subplots(figsize=(7, 3.4), dpi=110)
    try:
        ax.plot(xs, [100 * (p["equity_pct"] or 0) for p in st["curve"]], color="#2c6e8f", lw=2, label="Bot")
        spy = [(x, 100 * p["spy_pct"]) for x, p in zip(xs, st["curve"]) if p["spy_pct"] is not None]
        if spy:
            ax.plot([a for a, _ in spy], [b for _, b in spy], color="#999999", lw=1.4, ls="--", label="SPY")
        ax.axhline(0, color="#cccccc", lw=0.8)
        ax.set_ylabel("% since start")
        ax.set_title(f"{st['start']} ~ {st['end']}  Bot {100 * (st['ret'] or 0):+.1f}%"
                     + (f" / SPY {100 * st['spy_ret']:+.1f}%" if st["spy_ret"] is not None else ""), fontsize=10)
        ax.legend(loc="upper left", fontsize=8)
        ax.grid(alpha=0.25)
        fig.autofmt_xdate()
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()
    finally:
        plt.close(fig)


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
             f"최근 1주 {_pct(w)} (SPY {_pct(w_spy)}) · 최근 1개월 {_pct(m)} (SPY {_pct(m_spy)})"]
    longer = []   # C48: 3 / 6 / 12 months, once the records reach back that far
    for n in (3, 6, 12):
        st = period_stats(deps, months_back(last.date, n), None)
        if st is not None and not st["partial"]:
            longer.append(f"{n}개월 {_pct(st['ret'])} (SPY {_pct(st['spy_ret'])})")
    if longer:
        lines.append("최근 " + " · ".join(longer))
    lines.append(f"고점 대비 {_pct(last.equity / peak - 1)} · 최대 낙폭 {_pct(mdd)}")
    pnls = getattr(deps.broker, "realized_pnls", lambda: [])()
    if pnls:
        wins = sum(1 for p in pnls if p > 0)
        lines.append(f"실현 손익 ${sum(pnls):+,.2f} · 매도 {len(pnls)}건 중 수익 {wins}건 ({wins / len(pnls):.0%})")
    v = deps.scoreboard.debate_value()
    if v["n"]:
        lines.append(f"토론 효과: 채점 {v['n']}건 · 1라운드 투표대로였다면 평균 {_pct(v['vote_avg_ret'])} "
                     f"→ 토론 후 {_pct(v['debate_avg_ret'])}")
    lines.append("기간별: /perf 1m · 3m · 6m · 12m · 전체 · 2026-12-01~2027-03-31")
    return "\n".join(lines)


def perf_reply(deps, arg: str, today: date) -> tuple[str, bytes | None]:
    """Telegram /perf [기간]: (text, chart png or None)."""
    if not (arg or "").strip():
        text = perf_text(deps)
        st = period_stats(deps, None, None)
        return text, (perf_chart_png(st, "전체") if st else None)
    try:
        start, end, label = parse_period(arg, today)
    except ValueError as e:
        return str(e), None
    st = period_stats(deps, start, end)
    return period_text(st, label), (perf_chart_png(st, label) if st else None)
