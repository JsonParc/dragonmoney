# News: Quiet Telegram + Memos + Forgetting Implementation Plan (C51)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop the "확인 중" news Telegram alerts, keep a one-line memo per important news cluster, and delete raw news after 7 days.

**Architecture:** A new `news_memos` table filled from clusters right after each `verifier.update`; a `forget_old_news(deps, now)` function called from the daily maintenance job; the unconfirmed-news `notifier.send` in `news_watch.poll` removed. Web News tab lists recent memos.

**Tech Stack:** Python 3.12, SQLAlchemy, FastAPI, pytest; React + TypeScript (web-ui).

**Spec:** `docs/superpowers/specs/2026-12-03-news-quiet-memo-design.md`

## Global Constraints

- Memo only for clusters with `severity >= runtime().severity_threshold` (default 4) and `verification != "contradicted"`.
- Memo headline at most 160 characters. No LLM call anywhere in this feature.
- Raw news (`news_items`) and clusters (`news_clusters`) older than 7 days are deleted; memos are never deleted.
- 🚨 emergency-debate Telegram messages unchanged.

## Review Focus

- A cluster whose severity rises above the threshold after its first memo pass → memo created then (upsert by cluster id).
- A cluster deleted by forgetting while its memo stays → memo keeps its own copy of every field (no foreign key).
- Clusters still inside the 72 h window used by debates/web are never deleted (7-day cutoff by `last_seen`).
- `forget_old_news` failing must not stop LLM-cache pruning in maintenance (own try/except, logged).
- State export/import carries `news_memos` (bot memory survives a restore).

---

### Task 1: Memo table and memo update

**Files:**
- Modify: `src/stockbot/models.py` (add `NewsMemoRow`)
- Create: `src/stockbot/data/news_memory.py`
- Modify: `src/stockbot/pipeline/news_watch.py` (`ingest_news` calls `update_memos`; remove the "확인 중" send)
- Modify: `src/stockbot/state_file.py` (`TABLES["news_memos"]`)
- Test: `tests/pipeline/test_news_memory.py`

**Interfaces:**
- Produces: `NewsMemoRow` (`__tablename__ = "news_memos"`: id, cluster_id unique int, first_seen, last_seen, tickers JSON, tags JSON, severity int, verification str, sources int, headline str ≤160).
- Produces: `update_memos(deps, now: datetime) -> int` (upserts from `deps.verifier.recent(now, 48)`, returns rows written), `recent_memos(deps, limit: int = 50) -> list[dict]`, `forget_old_news(deps, now: datetime, keep_days: int = 7) -> dict[str, int]` (keys `items`, `clusters`).

- [ ] Tests: `test_important_cluster_becomes_one_memo`, `test_minor_and_contradicted_are_not_memoed`, `test_memo_is_updated_not_duplicated`, `test_long_headline_is_cut_to_160`, `test_unconfirmed_news_is_not_sent_to_telegram` (poll with a held ticker + unconfirmed severe cluster → `notifier.messages == []`), `test_state_export_includes_memos`.
- [ ] Run, see them fail; implement; run, pass.

### Task 2: Forgetting in daily maintenance

**Files:**
- Modify: `src/stockbot/backup/service.py` (`maintenance` calls `forget_old_news`, result in `out["news_forgotten"]`, VACUUM when anything deleted)
- Test: `tests/pipeline/test_news_memory.py`

- [ ] Tests: `test_old_news_and_clusters_are_forgotten_memos_stay` (8-day-old item+cluster deleted, 2-day-old kept, memo kept), `test_maintenance_reports_forgotten_news`.
- [ ] Run, fail; implement; run, pass.

### Task 3: Web memo list

**Files:**
- Modify: `src/stockbot/web/routes.py` (`GET /api/news/memos`, login)
- Modify: `web-ui/src/api.ts`, `web-ui/src/pages/News.tsx` ("기억한 중요 뉴스" list under clusters)
- Test: `tests/pipeline/test_news_memory.py::test_web_memos_need_login`

- [ ] Test, implement, `npx tsc --noEmit`, full `pytest`, command log row C51, commit, push.
