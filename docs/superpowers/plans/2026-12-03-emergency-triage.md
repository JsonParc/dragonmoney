# C54 Emergency Triage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** At most 3 emergency debates a day, chosen by a learned priority, every candidate graded afterwards.
**Architecture:** New module `stockbot/pipeline/urgency.py` (table rows, priority, grading, learning); NewsWatcher
uses it to pick; post-close grades; Telegram `/urgent` and web section read it.
**Tech Stack:** Python 3.12, SQLAlchemy, pytest; React/TS.
**Spec:** `docs/superpowers/specs/2026-12-03-emergency-triage-design.md`

## Global Constraints
- `emergency_daily_max: int = 3` (RuntimeConfig, next to `severity_threshold`).
- URGENT_RATIO 2.0, TYPICAL_WINDOW 20, MIN_RETURNS 10, STEP 0.05, W_MIN 0.6, W_MAX 1.6, SECTOR_FACTOR 0.8,
  CANDIDATE_FLOOR 2, NO_TAG "_none", KV `emergency:tag_weights`.
- Never stage `docs/design-concept-summary.txt`.

## Review Focus
- A sector-wide story touching many holdings must not use all 3 slots on one cluster's weak matches before a
  named-ticker story (ranking by priority handles it; test).
- A debate with no valid answer must not consume a slot.
- Grading must not run before the reaction session's bar exists (retry next day).
- Grading failure must never break post-close.
- Existing `emergency_done` KV marks still prevent re-debating a cluster after deploy.

### Task 1: urgency module + table
**Files:** Create `src/stockbot/pipeline/urgency.py`; Modify `src/stockbot/models.py`, `src/stockbot/config.py`;
Test `tests/pipeline/test_urgency.py`.
**Produces:** `EmergencyCandidateRow`; `tag_weights(s) -> dict[str,float]`;
`priority(severity:int, tags:list[str], named:bool, weights) -> float`; `eligible(row_or_values, threshold) -> bool`;
`record_candidates(deps, clusters, held, now) -> None`; `pick(deps, now, cfg) -> list[EmergencyCandidateRow]` (ranked
eligible, not debated); `slots_used(deps, now) -> int`; `mark_debated(deps, row_id, debate_id, action)`;
`reaction_session(news_at) -> date`; `grade_candidates(deps, session_date) -> int`; `summary(deps, now) -> dict`.
- [ ] Tests: priority math (named vs sector, weights, untagged), severity-5 named override, record dedupe per
  (cluster, ticker) and priority refresh, reaction session (before/after close, weekend), grading (urgent, not
  urgent, bar missing → ungraded, short history → not learned), learning (4 cases, cluster vote scaling, clamp),
  B effect signs.

### Task 2: NewsWatcher uses triage
**Files:** Modify `src/stockbot/pipeline/news_watch.py`, `src/stockbot/pipeline/daily.py` (grading after
`grade_due`, wrapped); Test `tests/pipeline/test_news_watch.py`.
- [ ] Tests: 4th eligible candidate on the same day is not debated; higher priority debated first; invalid debate
  uses no slot; next KST day has fresh slots; 🚨 message shows "오늘 긴급 토론 1/3"; post-close grades and a grading
  exception does not break post-close. Existing tests stay green.

### Task 3: /urgent, web section, docs
**Files:** Modify `src/stockbot/telegram/commands.py`, `src/stockbot/web/routes.py`, `web-ui/src/api.ts`,
`web-ui/src/pages/News.tsx`, `docs/user-commands.md`; Tests `tests/telegram/test_urgent_command.py`,
`tests/web/test_urgency_api.py`.
- [ ] Tests: `/urgent` text shows slots and verdicts; API returns summary JSON. tsc + build. Full suite, push.
