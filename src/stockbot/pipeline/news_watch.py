"""Continuous news watch for held positions; emergency debates only on cross-verified news (spec §7.1a)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from stockbot.config import trading_halted
from stockbot.data.news import map_tickers
from stockbot.data.universe import sector_of
from stockbot.market_calendar import KST, is_market_open
from stockbot.pipeline import urgency
from stockbot.sentiment.impact import TAG_SECTOR_IMPACT, assess
from stockbot.settings_store import get_kv, set_kv

EMERGENCY_COOLDOWN = timedelta(hours=2)
log = logging.getLogger(__name__)


def ingest_news(deps, now: datetime, held: list[str]) -> int:
    """Fetch from every source, score, tag, store and re-verify. Returns number of new items."""
    since = now - timedelta(hours=24)
    items, ok = [], True
    for src in deps.news_sources:
        try:
            items += src.fetch(since, held)
        except Exception as e:
            ok = False
            deps.health.record("news", False, f"{type(src).__name__}: {e}", now)
    for it in items:
        if not it.tickers:
            it.tickers = map_tickers(f"{it.title} {it.summary}")
    if items:
        scores = deps.scorer.score([f"{i.title}. {i.summary}" for i in items])
        items = [assess(i, s) for i, s in zip(items, scores)]
    added = deps.news.add(items)
    deps.verifier.update(now)
    from stockbot.data import news_memory
    try:  # C51: important news is remembered as a one-line memo; a failed write never stops the news watch
        news_memory.update_memos(deps, now)
    except Exception as e:  # noqa: BLE001 - retried on the next poll (the cluster stays in the 48 h window)
        log.error(f"news memo update failed: {type(e).__name__}: {e}")
    if ok:
        deps.health.record("news", True, f"{added} new", now)
    return added


class NewsWatcher:
    def __init__(self, deps):
        self.d = deps

    def _kv(self, key, default=None):
        with self.d.session_factory() as s:
            return get_kv(s, key, default)

    def _set(self, key, value):
        with self.d.session_factory() as s:
            set_kv(s, key, value)
            s.commit()

    def _relevant(self, cluster, ticker: str) -> bool:
        sector = sector_of(ticker)
        return ticker in cluster.tickers or any(TAG_SECTOR_IMPACT.get(t, {}).get(sector, 0) for t in cluster.tags)

    def poll(self, now: datetime) -> list[int]:
        from stockbot.pipeline.context import PriceMarket, next_open_after, portfolio_view
        from stockbot.pipeline.daily import run_debate
        from stockbot.risk.rules import apply_risk, circuit_breaker_tripped

        d = self.d
        cfg = d.runtime()
        held = list(d.broker.positions())
        ingest_news(d, now, held)  # no LLM: kept while halted so the record has no gap
        if not held or trading_halted(cfg):  # /stop: no emergency debates (no LLM, no orders)
            return []
        clusters = d.verifier.recent(now, 48)
        as_of = now.astimezone(KST).date()
        mkt = PriceMarket(d.prices, as_of)
        debates: list[int] = []
        # C54: every confirmed story x related holding is a candidate (unconfirmed news still waits quietly);
        # at most emergency_daily_max debates per US session, highest learned priority first
        live = urgency.record_candidates(d, clusters, held, now)
        for cand in urgency.ranked(d, live, cfg.severity_threshold):
            if urgency.slots_used(d, now) >= cfg.emergency_daily_max:
                break
            t = cand.ticker
            if self._kv(f"emergency_done:{cand.cluster_id}:{t}"):
                continue
            last = self._kv(f"last_emergency:{t}")
            if last and now - datetime.fromisoformat(last) < EMERGENCY_COOLDOWN:
                continue
            if trading_halted(d.runtime()):  # /stop arrived during this poll: no further debate
                return debates
            pf = portfolio_view(d, mkt)
            try:
                did, result, intents = run_debate(d, t, as_of, "emergency", pf, mkt, cfg, news_as_of=now)
            except Exception as e:
                d.health.record("debate", False, f"emergency {t}: {e}", now)
                continue
            if not any(o.valid for o in result.rounds[-1]):
                continue  # nobody answered: uses no slot, retried on the next poll
            action = result.resolved.action.value if result.resolved else None
            self._set(f"emergency_done:{cand.cluster_id}:{t}", True)
            self._set(f"last_emergency:{t}", now.isoformat())
            urgency.mark_debated(d, cand.id, did, action, now)
            debates.append(did)
            cfg = d.runtime()  # fresh: a /stop or pause during the debate applies to its orders
            out = apply_risk(intents, pf, mkt, cfg.budget_usd, cfg.risk, cfg.mode,
                             circuit_breaker_tripped(pf, cfg.risk), cfg.active_rules())
            sells = [i for i in out.accepted if i.side == "sell"]
            buys = [i for i in out.accepted if i.side == "buy"]
            head = (f"🚨 긴급 토론 #{did} ({t}): {action or '결정 없음'}\n뉴스: {cand.headline}\n"
                    f"이번 장 긴급 토론 {urgency.slots_used(d, now)}/{cfg.emergency_daily_max} · 우선도 {cand.priority:.1f}")
            if is_market_open(now) and sells:
                res = d.executor.execute_now(sells, now)
                done = ", ".join(f"{r.ticker} {r.fill_qty}주 {r.status}" for r in res)
                d.executor.stage(buys, cfg.mode, cfg.rebuy_auto, next_open_after(now))
                d.notifier.send(f"{head}\n방어 실행: {done}")
            else:
                d.executor.stage(sells + buys, cfg.mode, cfg.rebuy_auto, next_open_after(now))
                d.notifier.send(f"{head}\n다음 장 시작 때 실행합니다.")
        return debates
