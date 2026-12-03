"""C51: what the bot remembers of the news. Important clusters (severity at or above the runtime threshold, not
denied) become a one-line memo; raw news and clusters are forgotten after KEEP_DAYS (debates and the web look back
72 hours at most). No LLM call: the headline is the summary.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from stockbot.models import NewsClusterRow, NewsMemoRow, NewsRow

KEEP_DAYS = 7
HEADLINE_MAX = 160
MEMO_LOOKBACK_HOURS = 48


def _naive(ts: datetime) -> datetime:
    return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo else ts


def update_memos(deps, now: datetime) -> int:
    """Write or refresh a memo for every important cluster seen in the last 48 hours. Returns rows written."""
    threshold = deps.runtime().severity_threshold
    keep = [c for c in deps.verifier.recent(now, MEMO_LOOKBACK_HOURS)
            if c.severity >= threshold and c.verification != "contradicted"]
    with deps.session_factory() as s:
        for c in keep:
            row = s.execute(select(NewsMemoRow).where(NewsMemoRow.cluster_id == c.id)).scalar_one_or_none()
            if row is None:
                row = NewsMemoRow(cluster_id=c.id)
                s.add(row)
            row.first_seen, row.last_seen = _naive(c.first_seen), _naive(c.last_seen)
            row.tickers, row.tags, row.severity = list(c.tickers), list(c.tags), c.severity
            row.verification, row.sources = c.verification, c.independent_sources
            row.headline = c.headline[:HEADLINE_MAX]
        s.commit()
    return len(keep)


def recent_memos(deps, limit: int = 50) -> list[dict]:
    with deps.session_factory() as s:
        rows = s.execute(select(NewsMemoRow).order_by(NewsMemoRow.last_seen.desc()).limit(limit)).scalars().all()
    return [{"id": r.id, "headline": r.headline, "tickers": r.tickers or [], "tags": r.tags or [],
             "severity": r.severity, "verification": r.verification, "sources": r.sources,
             "first_seen": r.first_seen.replace(tzinfo=timezone.utc).isoformat(),
             "last_seen": r.last_seen.replace(tzinfo=timezone.utc).isoformat()} for r in rows]


def forget_old_news(deps, now: datetime, keep_days: int = KEEP_DAYS) -> dict[str, int]:
    """Delete raw news published, and clusters last seen, more than keep_days ago. Memos are kept."""
    cutoff = _naive(now) - timedelta(days=keep_days)
    with deps.session_factory() as s:
        items = s.execute(delete(NewsRow).where(NewsRow.published_at < cutoff)).rowcount or 0
        clusters = s.execute(delete(NewsClusterRow).where(NewsClusterRow.last_seen < cutoff)).rowcount or 0
        s.commit()
    return {"items": items, "clusters": clusters}
