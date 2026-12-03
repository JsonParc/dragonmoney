# Card Bot Implementation Plan (C53)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A second paper bot that debates with cards only (no free text between seats) and trades automatically with its own virtual balance. It starts as a copy of the current bot's state and is compared with it in Telegram and on the web.

**Architecture:**
- The card bot is the same bot run a second time on its own SQLite file (`<data_dir>/card_bot.db`). It is a second `Deps`. Its session factory points at that file for:
  - its own `PaperBroker`, `Scoreboard`, `Executor`/`ApprovalQueue` and `Health`
  - a silent notifier
  - `CardEngine` as `engine`
- Prices, news/verifier, fundamentals, router and the cost ledger are the main bot's.
- `CardCycle(DailyCycle)` reuses post-close (screen → debate → risk → stage → snapshot) and at-open (paper fill). It only overrides:
  - no data/news refresh
  - no live broker
  - no cost alert
- `CardEngine.run` returns a normal `DebateResult`, so `run_debate`, `record_debate`, `decision_to_intents` and grading work unchanged. Card details and the graph ride in `result.meta`.

**Tech Stack:** Python 3.12, pydantic v2, SQLAlchemy, FastAPI, APScheduler, pytest; React/TypeScript (`npx tsc --noEmit`).

**Spec:** `docs/superpowers/specs/2026-12-03-card-shadow-debate-design.md`

## Global Constraints
- Card bot ledger isolation:
  - It never touches the main DB's paper_positions/paper_cash/orders/seat_scores/approvals.
  - It never uses the live/real broker.
  - It never calls `notifier.send` on the real notifier.
- Free calls only. A `card:<seat>` router id never reaches a paid provider, whatever `paid_seats` says.
- Card post-close runs only when all of these hold:
  - the main bot has `done:post_close:<session>`
  - the card bot has not
  - trading is not halted
  - `now < open_kst(next_trading_day(session)) − 1h`
- Reserve: when today's FREE_VERIFIED calls ≥ `free_daily_calls − 300`, a card debate makes no AI call. Every seat abstains with `fail="provider"` and error `"카드 봇 무료 예비분 보호"`.
- AI out: once a card debate's round 0 has ≥ half its seats failing with `fail == "provider"`, the rest of that session's card debates abstain the same way (error `"AI 한도: 오늘 카드 토론 중단"`). The marker is KV `card:ai_out:<session>` in the card DB.
- Card bot runtime is the main runtime with these overrides:
  - `mode.automation = "auto"`, broker mode paper
  - `mode.paused` comes from the card DB (its own guards)
  - halted, budget, risk, rules, debate and cost come from main
- Seat output has no free-text field. Limits:
  - plays 1~6, each with sign `+`/`-`, power 1~3, term `short`/`mid`
  - chains ≤3, each 2~4 play ids
  - replies ≤4; rel ∈ SUPPORT/REBUT/CUT_LINK/DENY_FACT/PRICED_IN, and REBUT requires `card`
- Start state: cash, positions (qty, avg) and peak copied from main. For real mode, copy the bot's share as `/positions` shows it. Seat scores (weight, ema, n) are copied too.
- Korean user-facing text. Telegram commands: `/card`, `/cardpos`, `/carddebates [N]`, `/cardgraph N`, `/explain N`, `/cardreset` (PIN).
- Commit attribution: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `docs/design-concept-summary.txt`.

## Review Focus
1. A model answers with prose or a `rationale` key. The extra key is ignored, prose is a format failure, and no free text reaches other seats' prompts. (Task 1, Task 3 tests.)
2. A restart in the middle of a card post-close. No duplicate card debate or order for the same ticker and session: `run_debate`'s existing regular-debate reuse plus the cycle's done marker. (Task 4 test.)
3. The main bot switches to real mode, or `/liquidate`. The card ledger is unchanged and the card bot keeps trading paper. (Task 4 test.)
4. Free providers parked for the day. One debate abstains, later ones make 0 calls, and nothing is retried that session. (Task 3/4 tests.)
5. `/cardreset` while card orders are staged. Staged card orders are cancelled, the ledger is re-copied, and the main bot is unchanged. (Task 4 test.)
6. `/explain` failure. A short message is shown, nothing is saved, and a later request retries. (Task 5 test.)

---

### Task 1: Card grammar

**Files:**
- Create: `src/stockbot/debate/card_schema.py`
- Test: `tests/debate/test_card_schema.py`

**Interfaces:**
- Produces:
  - `Play(id, card, sign: Literal["+","-"], power: int 1..3, term: Literal["short","mid"])`
  - `Reply(to: "<seat>.<play>", rel: Literal["SUPPORT","REBUT","CUT_LINK","DENY_FACT","PRICED_IN"], card: str|None)`
  - `CardBody(action, confidence 0..1, plays, chains: list[list[str]], replies)`. Extra keys are ignored. Validators clean the input; 0 valid plays raises ValidationError.
  - `CardOpinion(CardBody)` adds: `seat_id`, `team`, `round`, `valid=True`, `provider`, `model`, `output_tokens=0`, `fail`, `error`; property `direction`.
  - `prune_replies(op, prior: list[CardOpinion]) -> CardOpinion`
  - `compact(op) -> str` (e.g. `news_macro BUY .62 | p1 OIL_SPIKE-2s p2 RATE_PRESSURE-1m | p1>p2 | ^chart_trend.p1:PRICED_IN`; invalid → `"<seat> 기권"`)

- [ ] **Step 1: Write failing tests**
  - `test_body_keeps_valid_parts_and_drops_the_rest`:
    - unknown card dropped; power 9 → 3; a chain through a dropped play goes too
    - REBUT without card dropped
    - a `rationale` key is not kept
  - `test_no_valid_play_is_a_format_failure`
  - `test_replies_to_unknown_or_own_targets_are_pruned`
  - `test_compact_has_no_free_text`
- [ ] **Step 2: Run** `.venv\Scripts\python.exe -m pytest tests/debate/test_card_schema.py -q`. Expected: FAIL (no module).
- [ ] **Step 3: Implement** with `norm_card` from `cards.py`. Missing ids become `p1..pn`. Unknown sign or term drops the play.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cards): card grammar - plays with sign/power/term, chains, replies (C53)`

### Task 2: Free-only `card:` router ids and today's free-call count

**Files:**
- Modify: `src/stockbot/llm/router.py`
- Modify: `src/stockbot/llm/budget.py`
- Test: `tests/llm/test_card_seats.py`

**Interfaces:**
- Produces:
  - `router.complete("card:<seat>", ...)` uses the `<seat>` chain, free providers only. The ledger seat_id is `"card:<seat>"`.
  - `BudgetTracker.free_calls_today(now) -> int`, the same count `reserve` uses; extract a shared helper.

- [ ] **Step 1: Write failing tests**
  - `test_card_seat_uses_the_base_chain_free_only`: a paid client in a `paid_seats` seat gets 0 calls, and the ledger row's seat_id is `card:news_case`.
  - `test_free_calls_today_counts_only_today_kst_free_rows`
- [ ] **Step 2: Run** `pytest tests/llm/test_card_seats.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - `_ordered`: `self.chains.get(seat_id) or self.chains.get(seat_id.removeprefix("card:"), [])`
  - `_paid_allowed`: return False for any `card:` id
- [ ] **Step 4: Run** `pytest tests/llm -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(llm): card:<seat> calls ride the seat's free chain only, free-call count helper (C53)`

### Task 3: CardEngine (prompts, rounds, guards, graph → DebateResult)

**Files:**
- Create: `src/stockbot/debate/card_prompts.py`
- Create: `src/stockbot/debate/card_engine.py`
- Modify: `src/stockbot/debate/prompts.py` (extract `evidence_lines(seat, ctx) -> list[str]`; the main prompt stays byte-identical)
- Test: `tests/debate/test_card_engine.py`

**Interfaces:**
- Consumes: Task 1, Task 2, `tally.direction_vote` / `team_position` (duck-typed).
- Produces:
  - `card_prompt(seat, ctx, rnd, prior: list[CardOpinion], horizon) -> LLMRequest`
    - system: persona + card rules + schema + `vocabulary_text()`
    - user: `evidence_lines` + compact prior lines
  - `build_graph(rounds: list[list[CardOpinion]]) -> {"nodes": [...], "edges": [...]}`
    - node id `"<round>:<seat>:<play>"`
    - edge kinds `chain` / `reply` (rel, card) / `carry`
  - `CardEngine(seats, router, cfg: DebateConfig, now_fn, guard: Callable[[], str | None] = lambda: None, on_ai_out: Callable[[], None] = lambda: None)`
    - `.run(ctx, weights) -> DebateResult`
    - `guard()` returns an abstain reason or None. It is checked before each round; when it returns a reason, the round makes no calls and every seat abstains with that reason.
    - Seats are asked via `complete_json(router, f"card:{seat_id}", req, CardBody, now)`. An LLMError is `fail="provider"`; unparsable output is `fail="format"`.
    - Loop identical to `DebateEngine.run`.
    - After round 0, if ≥ half fail with "provider": `on_ai_out()`.
    - Returned `DebateResult.rounds` are plain `Opinion`s:
      - `rationale = compact(card_op)`
      - `cards` = play cards with sign `+` when the direction is buy-side, else `-`; capped at 5
      - `risks` = the opposite-sign play cards, capped at 3
      - `counters` = REBUT replies mapped to `CounterCard(target=seat, card=<target play card>, counter=card)`
    - `meta` = prompt_version (card prompt hash), weights, and:
      - `engine: "card"`
      - `card_rounds` (card opinions as dicts)
      - `graph`
      - `calls`, `output_tokens`
    - `referee_summary = ""`: no referee call; explanation is on demand.

- [ ] **Step 1: Write failing tests** (`ScriptedRouter` keyed by base seat ids)
  - `test_unanimous_round0_ends_without_rebuttal`: 10 calls, buy_side
  - `test_rebuttal_prompt_shows_only_compact_cards`: the round-1 user prompt has `"p1 UPTREND+"` and none of the scripted `"rationale"` text
  - `test_result_is_a_normal_debate_result_that_save_result_and_record_debate_accept`
  - `test_graph_has_chain_reply_and_carry_edges`
  - `test_guard_reason_makes_no_calls_and_everyone_abstains`
  - `test_half_provider_failures_call_on_ai_out`
  - `test_main_seat_prompt_unchanged`: sha256 of `seat_prompt(...)` for one chart and one news seat, equal before and after the refactor (take the hash from the current code first)
- [ ] **Step 2: Run** `pytest tests/debate/test_card_engine.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest tests/debate -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(debate): card-only engine - same seats, evidence and decision rule, graph recorded (C53)`

### Task 4: The card bot (own DB, clone, cycle, schedule, reset, backup)

**Files:**
- Create: `src/stockbot/cardbot.py`
- Modify:
  - `src/stockbot/pipeline/deps.py`: `card: Any = None`
  - `src/stockbot/pipeline/context.py`: `political_reactions` reads memos via `getattr(deps, "news_sf", None) or deps.session_factory`
  - `src/stockbot/app_factory.py`: `deps.card = build_card_bot(deps)`; never fatal, logs on failure
  - `src/stockbot/scheduler.py`: card job and at-open hook
  - `src/stockbot/backup/service.py`: `card_bot.db` in the weekly backup when it exists
- Test: `tests/test_cardbot.py`

**Interfaces:**
- Produces:
  - `CardDeps(Deps)`: `main: Deps`, `news_sf`; `runtime()` per Global Constraints; `save_runtime(cfg)` stores only `mode.paused` (+ pause reasons) in the card DB.
  - `build_card_bot(main: Deps, session_factory=None) -> CardDeps`. Default DB is `sqlite:///<data_dir>/card_bot.db`; tests pass an in-memory factory. Wiring:
    - `PaperBroker(card_sf, main paper quote_fn, initial_cash=budget)`
    - `Scoreboard(card_sf, cfg.debate, seat ids)`
    - `Executor(card_sf, broker, ApprovalQueue(card_sf), SilentNotifier(), buy_block_fn=main budget block)`
    - `Health(card_sf)`
    - `CardEngine(DEFAULT_SEATS, main.engine.router, cfg.debate, guard, on_ai_out)`
    - shared from main: prices, news, verifier, fundamentals, budget, universe, router
    - `render_charts=False`
  - `SilentNotifier`: `send` / `send_document` do nothing.
  - `clone_from_main(card: CardDeps) -> None`:
    - wipe the card ledger tables (paper_positions, paper_cash, orders, approvals, seat_scores, score_events, decisions, debate_grades, debates, opinions, equity_snapshots, kv done/attempt markers)
    - copy cash, positions and peak from `main.broker` (real mode: the bot share, cash = `main.broker.cash()` as `/positions` shows), and seat_scores
    - set KV `card:started_at`
  - `ensure_started(card)`: clone if `card:started_at` is missing.
  - `CardCycle(DailyCycle)`: `_refresh` no-op, `_live` → None, `_reconcile_live` → [], `_budget_alert` no-op.
  - `card_tick(main: Deps, card: CardDeps, now) -> str`:
    - runs `ensure_started`
    - picks the latest session with the main post_close done and the card one not
    - checks halted and the open − 1h cutoff
    - calls `CardCycle(card).post_close(session, now)`
    - returns a short status
  - `card_open(card, session, now, final)`: `CardCycle(card).at_open(...)`, wrapped in try/except with log.
  - `reset_card_bot(card) -> str`: cancel staged card orders, then `clone_from_main`.
  - Scheduler:
    - interval 5 min `guarded("card_tick", ...)`, `max_instances=1`, `coalesce=True`
    - the `open` / `open_retry` handlers call `card_open` after the main `at_open`, inside their own try so the main never fails because of the card bot

- [ ] **Step 1: Write failing tests** (pipe_fakes `make_deps` for main; card on an in-memory sqlite)
  - `test_starts_as_a_copy_of_the_main_bot` (cash, positions, avg, peak, seat weights equal)
  - `test_card_post_close_waits_for_the_main_one_then_debates_with_cards_and_stages_auto_orders`:
    - card debates have `meta.engine == "card"`
    - a staged card order exists in the card DB only
    - the main DB order count is unchanged
  - `test_card_orders_fill_at_open_in_the_card_ledger_only`
  - `test_restart_does_not_duplicate` (Review Focus 2)
  - `test_main_real_mode_or_liquidate_does_not_touch_the_card_ledger` (Review Focus 3)
  - `test_reserve_reached_means_no_card_ai_calls`
  - `test_ai_out_stops_the_rest_of_the_session` (Review Focus 4)
  - `test_halted_or_too_close_to_open_does_nothing`
  - `test_card_bot_sends_nothing_to_telegram`
  - `test_reset_cancels_staged_orders_and_recopies` (Review Focus 5)
  - `test_card_weights_learn_separately` (grading moves card seat_scores, main unchanged)
- [ ] **Step 2: Run** `pytest tests/test_cardbot.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q` (full). Expected: PASS.
- [ ] **Step 5: Commit** `feat: card bot - own paper balance copied from the main bot, card debates, auto trades (C53)`

### Task 5: Comparison, explanation, Telegram commands

**Files:**
- Create: `src/stockbot/cardbot_view.py`
- Modify: `src/stockbot/telegram/commands.py` (commands, HELP, BOT_COMMANDS, callbacks `explain:<id>`, `cardgraph:<id>`)
- Test: `tests/telegram/test_cardbot_commands.py`

**Interfaces:**
- Consumes: `deps.card` (None → `"카드 봇이 꺼져 있습니다."`).
- Produces:
  - `summary(main, card) -> dict`:
    - `card`: cash, equity, return since start, positions
    - `main`: the same over the same period, from EquitySnapshot at or after `card:started_at`
    - n_debates, agree_rate (same ticker and as_of, main vs card direction)
    - graded hit rate for both from debate_grades
    - avg output tokens per seat call (LLMSpend `card:%` vs main seat ids, same kst_dates)
    - `emergency_note = "카드 봇은 긴급 토론을 하지 않음"`
  - `card_debates(card, limit=20) -> list[dict]` and `card_debate(card, id) -> dict | None` (rounds as compact lines, graph, the main debate on the same ticker and as_of, grade)
  - `graph_text(card, id) -> str`: node count, counts per edge kind and per rel, then edge lines
  - `explain(card, id, now) -> str`:
    - one `router.complete("card:reporter", ...)` call, `want_json=False`, `max_tokens=1200`, Korean 5~8 sentences
    - the result is saved in the debate row's `referee_summary`; a saved text is returned without a call
    - LLMError → `"설명을 만들지 못했습니다 (AI 한도·장애). 잠시 뒤 다시 요청하세요."`, nothing saved
  - Telegram text for: `/card`, `/cardpos`, `/carddebates`, `/carddebates N` (with buttons "🕸 그래프" and "🗣 자연어로 설명"), `/cardgraph N`, `/explain N`, `/cardreset` (PIN, same PIN flow as `/liquidate`).
- [ ] **Step 1: Write failing tests**
  - `test_card_summary_compares_both_bots`
  - `test_carddebates_list_and_detail_with_buttons`
  - `test_cardgraph_counts_edges`
  - `test_explain_calls_once_then_reuses`
  - `test_explain_failure_saves_nothing` (Review Focus 6)
  - `test_cardreset_needs_pin`
  - `test_commands_when_card_bot_off`
- [ ] **Step 2: Run** `pytest tests/telegram/test_cardbot_commands.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest tests/telegram -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(telegram): /card /cardpos /carddebates /cardgraph /explain /cardreset (C53)`

### Task 6: Web "카드 봇" tab

**Files:**
- Modify: `src/stockbot/web/routes.py`
- Modify: `web-ui/src/api.ts`, `web-ui/src/App.tsx` (or wherever the bottom tabs live)
- Create: `web-ui/src/pages/CardBot.tsx`, `web-ui/src/pages/CardDebateDetail.tsx`
- Test: `tests/web/test_cardbot_api.py`

**Interfaces:**
- Produces, all behind login:
  - `GET /api/card` → `summary` plus both equity curves (EquitySnapshot rows from each DB since start) and the card seat weights
  - `GET /api/card/debates` → `card_debates`
  - `GET /api/card/debates/{id}` → `card_debate` + `card_names`
  - `POST /api/card/debates/{id}/explain` → `{"text"}`
- UI:
  - CardBot page:
    - balance / equity / return cards, side by side with the main bot
    - an SVG line chart with two equity curves
    - holdings
    - a debates list (date, ticker, card result, main result, agreement, 5-day outcome)
    - seat weights
  - Detail page:
    - rounds as compact card chips per seat (`SEAT_KO` names)
    - an SVG graph: seats as columns, rounds as rows; nodes are cards colored by sign; edges colored by kind and rel
    - an edge list underneath
    - an "자연어로 설명" button
- [ ] **Step 1: Write failing tests**
  - `test_card_routes_need_login`
  - `test_card_summary_and_debate_detail_shapes`
  - `test_explain_route`
- [ ] **Step 2: Run** `pytest tests/web/test_cardbot_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the routes, then the UI.
- [ ] **Step 4: Run** `pytest -q` and `cd web-ui; npx tsc --noEmit; npm run build`. Expected: all pass, tsc exit 0, build ok.
- [ ] **Step 5: Commit** `feat(web): card bot tab - balance, equity vs main, card debates, graph, explain (C53)`

### Task 7: Record and ship

- [ ] **Step 1:** Add the `docs/user-commands.md` C53 row.
- [ ] **Step 2:** Full `pytest -q` + `npx tsc --noEmit`. Expected: green.
- [ ] **Step 3:** Commit `docs: C53 command log`. Push `origin fix/kis-live-gates` and verify with `git ls-remote`.
