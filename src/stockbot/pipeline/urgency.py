"""C54 emergency triage: rank news x holding candidates, at most N emergency debates per US session, and grade every
candidate afterwards against the stock's real move so the per-tag weights tune the next ranking.

"Really urgent" = in the first session that closes after the news, |daily return| >= URGENT_RATIO x the usual
|daily return| (mean of the previous TYPICAL_WINDOW sessions). Up or down both count. Rule-based, no LLM."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from stockbot.data.universe import sector_of
from stockbot.market_calendar import NY, is_trading_day, next_trading_day, trading_days_between, trading_session
from stockbot.models import EmergencyCandidateRow
from stockbot.sentiment.impact import TAG_SECTOR_IMPACT
from stockbot.settings_store import get_kv, set_kv

log = logging.getLogger(__name__)

WEIGHTS_KEY = "emergency:tag_weights"
NO_TAG = "_none"
CANDIDATE_FLOOR = 2        # severity below this is never a candidate
SECTOR_FACTOR = 0.8        # the holding is hit through its sector, not named in the news
URGENT_RATIO = 2.0
TYPICAL_WINDOW = 20
MIN_RETURNS = 10           # fewer prior returns: graded for display, not learned from
STEP = 0.05
W_MIN, W_MAX = 0.6, 1.6
GIVE_UP_SESSIONS = 5       # no bar this many sessions after the reaction session: stop retrying
SELL_SIDE = {"SELL", "TRIM", "SELL_REBUY", "SWITCH"}
BUY_SIDE = {"BUY", "ADD"}

TAG_KO = {
    "geopolitical": "전쟁·지정학", "oil_shock": "유가 급변", "rate_hike": "금리 인상", "rate_cut": "금리 인하",
    "inflation": "물가", "pandemic": "전염병", "bank_crisis": "은행 위기", "tariff": "관세", "regulation": "규제",
    "supply_chain": "공급망", "earnings_miss": "실적 부진", "earnings_beat": "실적 호조", "lawsuit": "소송",
    "bankruptcy": "파산", "fraud": "회계 부정", "regulatory_rejection": "승인 거절", "election": "선거",
    "fiscal": "재정·셧다운", "legislation": "법안", NO_TAG: "종류 없음",
}


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt




def tag_weights(s) -> dict[str, float]:
    return dict(get_kv(s, WEIGHTS_KEY, {}) or {})


def priority(severity: int, tags: list[str], named: bool, weights: dict[str, float]) -> float:
    keys = list(tags) or [NO_TAG]
    w = sum(weights.get(k, 1.0) for k in keys) / len(keys)
    return severity * w * (1.0 if named else SECTOR_FACTOR)


def is_eligible(severity: int, named: bool, prio: float, threshold: float) -> bool:
    return prio >= threshold or (severity >= 5 and named)


def _touches(c, ticker: str) -> bool | None:
    """True = named in the news, False = hit through its sector, None = unrelated (same test as before C54)."""
    if ticker in c.tickers:
        return True
    sector = sector_of(ticker)
    return False if any(TAG_SECTOR_IMPACT.get(t, {}).get(sector, 0) for t in c.tags) else None


def record_candidates(deps, clusters, held: list[str], now: datetime) -> list[int]:
    """Insert / refresh one row per (confirmed cluster, related holding). Returns the ids that are live this poll
    (confirmed now). A cluster that turned contradicted keeps its rows (marked) but is not live."""
    threshold = deps.runtime().severity_threshold
    live: list[int] = []
    with deps.session_factory() as s:
        weights = tag_weights(s)
        for c in clusters:
            for t in held:
                named = _touches(c, t)
                if named is None:
                    continue
                row = s.execute(select(EmergencyCandidateRow).where(
                    EmergencyCandidateRow.cluster_id == c.id, EmergencyCandidateRow.ticker == t)).scalar_one_or_none()
                if c.verification != "confirmed" or c.severity < CANDIDATE_FLOOR:
                    if row is not None:
                        row.verification = c.verification
                    continue
                if row is None:
                    row = EmergencyCandidateRow(cluster_id=c.id, ticker=t, first_at=_naive(now))
                    s.add(row)
                if row.debate_id is None:  # frozen once debated: the record shows what was decided on
                    row.news_at = _naive(c.first_seen)
                    row.headline, row.tags, row.severity, row.named = c.headline, list(c.tags), c.severity, named
                    row.priority = priority(c.severity, c.tags, named, weights)
                    row.eligible = is_eligible(c.severity, named, row.priority, threshold)
                row.verification = c.verification
                s.flush()
                live.append(row.id)
        s.commit()
    return live


def ranked(deps, ids: list[int], threshold: float) -> list[EmergencyCandidateRow]:
    """Live, eligible, not-yet-debated candidates, highest priority first (older news first on a tie)."""
    if not ids:
        return []
    with deps.session_factory() as s:
        rows = s.execute(select(EmergencyCandidateRow).where(
            EmergencyCandidateRow.id.in_(ids), EmergencyCandidateRow.debate_id.is_(None))).scalars().all()
    rows = [r for r in rows if is_eligible(r.severity, r.named, r.priority, threshold)]
    return sorted(rows, key=lambda r: (-r.priority, r.news_at, r.id))


def slot_session(now: datetime) -> date:
    """The US session a debate at `now` counts against: the first session whose close comes after it (overnight
    and weekend news count against the coming session; one session spans KST midnight)."""
    return reaction_session(now)


def slots_used(deps, now: datetime) -> int:
    with deps.session_factory() as s:
        return len(s.execute(select(EmergencyCandidateRow.id).where(
            EmergencyCandidateRow.slot_session == slot_session(now))).all())


def mark_debated(deps, row_id: int, debate_id: int, action: str | None, now: datetime) -> None:
    with deps.session_factory() as s:
        r = s.get(EmergencyCandidateRow, row_id)
        r.debate_id, r.action, r.debated_at, r.slot_session = debate_id, action, _naive(now), slot_session(now)
        s.commit()


def reaction_session(news_at: datetime) -> date:
    """The first NYSE session whose close comes after the news."""
    at = news_at if news_at.tzinfo else news_at.replace(tzinfo=timezone.utc)
    d = at.astimezone(NY).date()
    if is_trading_day(d) and trading_session(d).close_kst > at:
        return d
    return next_trading_day(d)


def _effect(action: str | None, move: float) -> float:
    if action in SELL_SIDE:
        return -move
    if action in BUY_SIDE:
        return move
    return 0.0


def grade_candidates(deps, session_date: date) -> int:
    """Grade every candidate whose reaction session has a bar on or before session_date, then learn. Returns
    the number graded."""
    graded: list[EmergencyCandidateRow] = []
    with deps.session_factory() as s:
        for r in s.execute(select(EmergencyCandidateRow).where(EmergencyCandidateRow.graded.is_(False))).scalars():
            sess = reaction_session(r.news_at)
            if sess > session_date:
                continue
            bars = deps.prices.get_bars(r.ticker, sess, TYPICAL_WINDOW + 2)
            if bars.empty or bars.index[-1].date() != sess:
                if trading_days_between(sess, session_date) > GIVE_UP_SESSIONS:
                    r.graded, r.session = True, sess  # no data for the ticker: stop retrying, nothing learned
                continue
            rets = bars["close"].pct_change().dropna()
            r.graded, r.session = True, sess
            if rets.empty:
                continue
            r.move = float(rets.iloc[-1])
            prior = rets.iloc[:-1].tail(TYPICAL_WINDOW)
            if len(prior) >= MIN_RETURNS:
                r.typical = float(prior.abs().mean())
                r.urgent = abs(r.move) >= URGENT_RATIO * r.typical
            if r.debate_id is not None:
                r.effect = _effect(r.action, r.move)
            graded.append(r)
        _learn(s, graded)
        s.commit()
        return len(graded)


def _learn(s, graded: list[EmergencyCandidateRow]) -> None:
    usable = [r for r in graded if r.urgent is not None and r.verification != "contradicted"]
    if not usable:
        return
    per_cluster = Counter(r.cluster_id for r in usable)
    weights = tag_weights(s)
    for r in usable:
        debated = r.debate_id is not None
        sign = 1 if r.urgent else (-1 if debated else 0)  # quiet skip of a quiet story: nothing to learn
        if not sign:
            continue
        step = sign * STEP / per_cluster[r.cluster_id]
        for k in (r.tags or [NO_TAG]):
            weights[k] = round(min(W_MAX, max(W_MIN, weights.get(k, 1.0) + step)), 4)
    set_kv(s, WEIGHTS_KEY, weights)


def _row(r: EmergencyCandidateRow) -> dict:
    return {"id": r.id, "ticker": r.ticker, "headline": r.headline, "tags": r.tags, "severity": r.severity,
            "named": r.named, "priority": round(r.priority, 2), "eligible": r.eligible, "debate_id": r.debate_id,
            "action": r.action, "news_at": r.news_at.isoformat(), "session": r.session.isoformat() if r.session else None,
            "move": r.move, "typical": r.typical, "urgent": r.urgent, "effect": r.effect,
            "verification": r.verification}


def summary(deps, now: datetime) -> dict:
    cfg = deps.runtime()
    sess = slot_session(now)
    since = _naive(now - timedelta(hours=24))
    month = (now - timedelta(days=30)).astimezone(NY).date()
    with deps.session_factory() as s:
        today = s.execute(select(EmergencyCandidateRow).where(
            (EmergencyCandidateRow.news_at >= since) | (EmergencyCandidateRow.slot_session == sess))).scalars().all()
        recent = s.execute(select(EmergencyCandidateRow).where(EmergencyCandidateRow.graded.is_(True))
                           .order_by(EmergencyCandidateRow.session.desc(), EmergencyCandidateRow.id.desc())
                           .limit(10)).scalars().all()
        window = s.execute(select(EmergencyCandidateRow).where(
            EmergencyCandidateRow.graded.is_(True), EmergencyCandidateRow.session >= month,
            EmergencyCandidateRow.urgent.is_not(None))).scalars().all()
        weights = tag_weights(s)
        used = sum(1 for r in today if r.slot_session == sess)
        stats = {
            "debated": sum(1 for r in window if r.debate_id is not None),
            "hits": sum(1 for r in window if r.debate_id is not None and r.urgent),
            "false_alarms": sum(1 for r in window if r.debate_id is not None and not r.urgent),
            "missed": sum(1 for r in window if r.debate_id is None and r.urgent),
            "quiet": sum(1 for r in window if r.debate_id is None and not r.urgent),
        }
        return {
            "session": sess.isoformat(), "used": used, "max": cfg.emergency_daily_max, "threshold": cfg.severity_threshold,
            "today": [_row(r) for r in sorted(today, key=lambda r: -r.priority)[:8]],
            "recent": [_row(r) for r in recent], "stats": stats,
            "weights": {k: v for k, v in sorted(weights.items()) if abs(v - 1.0) > 1e-9},
        }


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:+.1f}%"


def summary_text(deps, now: datetime) -> str:
    u = summary(deps, now)
    lines = [f"🚨 긴급 토론 후보 (이번 장({u['session']}) {u['used']}/{u['max']} 사용 · 기준 우선도 {u['threshold']})"]
    if u["today"]:
        lines.append("최근 24시간 후보 (우선도 순):")
        for r in u["today"]:
            state = (f"토론 #{r['debate_id']}" if r["debate_id"] else "기준 미달" if not r["eligible"]
                     else "대기 (이번 장 칸 없음·2시간 간격)")
            lines.append(f" {r['ticker']} {r['priority']:.1f} {state} — {r['headline'][:60]}")
    else:
        lines.append("최근 24시간 후보 없음")
    if u["recent"]:
        lines.append("최근 채점 (뉴스 뒤 첫 장 움직임 / 평소 하루):")
        for r in u["recent"]:
            verdict = "판정 불가" if r["urgent"] is None else "긴급" if r["urgent"] else "아님"
            did = f"토론함 (결정 효과 {_pct(r['effect'])})" if r["debate_id"] else "토론 안 함"
            lines.append(f" {r['session']} {r['ticker']} {_pct(r['move'])} / {_pct(r['typical'])} → {verdict} · {did}")
    st = u["stats"]
    lines.append(f"30일: 토론 {st['debated']}건 중 진짜 긴급 {st['hits']} · 헛경보 {st['false_alarms']} · "
                 f"놓친 긴급 {st['missed']} · 조용히 넘긴 것 {st['quiet']}")
    if u["weights"]:
        lines.append("가중치 바뀐 뉴스 종류: " + " · ".join(f"{TAG_KO.get(k, k)} {v:.2f}" for k, v in u["weights"].items()))
    else:
        lines.append("뉴스 종류 가중치: 아직 모두 1.00")
    return "\n".join(lines)
