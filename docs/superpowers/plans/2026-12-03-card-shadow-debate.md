# Card Shadow Debate Implementation Plan (C53)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After each post-close, run a card-only debate (no free text between seats) on the same tickers and the same evidence as the real debate. Record each one as a graph, and compare it with the real debate. No trading.

**Architecture:**
- A separate `CardEngine` reuses `build_context`, the 10 seats, the tally functions and the quorum rule. Seats return cards with modifiers, chains and replies. There is no rationale field.
- Card calls go through the existing router under seat ids `card:<seat>`. This keeps them free-only (no paid seat matches) and separable in the cost ledger.
- A 5-minute job advances one ticker at a time, behind the quota guards.
- Results go to a new `card_debates` table. A compare view and an on-demand Korean explanation sit on top.

**Tech Stack:** Python 3.12, pydantic, SQLAlchemy, FastAPI, APScheduler, pytest; React/TypeScript (`npx tsc --noEmit`).

**Spec:** `docs/superpowers/specs/2026-12-03-card-shadow-debate-design.md`

## Global Constraints
- Never place an order, never change `seat_scores` / scoreboard weights, never send an unsolicited Telegram message from the shadow run.
- Free calls only. A `card:` seat never reaches a paid provider, even if its base seat is in `paid_seats`.
- Start only when `done:post_close:<session>` is set, trading is not halted, and `now < next session open_kst − 1h`.
- Reserve: stop when today's FREE_VERIFIED calls ≥ `free_daily_calls − 300`.
- Seat output has no free-text field. Limits:
  - plays 1~6, each with sign `+`/`-`, power 1~3, term `short`/`mid`
  - chains ≤3, each 2~4 play ids
  - replies ≤4; `rel` ∈ SUPPORT/REBUT/CUT_LINK/DENY_FACT/PRICED_IN, and REBUT requires `card`
- Tickers per session: all universe tickers. Ones with a `regular` DebateRow come first. At most one card debate per ticker and session.
- Decision rule identical to `DebateEngine.run`: quorum `min_valid_seats` + both teams; round-0 agreement of both team positions ends it; else up to `max_rebuttal_rounds`, weighted share >0.5.
- Grading for comparison: `scoreboard.grade(direction, ret, cfg)` with `ret` = close at `add_trading_days(as_of, grading_horizon_days)` / close at `as_of` − 1.
- Korean user-facing text. Commit attribution line: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus
1. A model answers with a `rationale`/free text or prose instead of JSON. The extra field is ignored and prose is a format failure. Free text must never be shown to other seats. (Task 1 test.)
2. A reply points at a seat or play id that does not exist, or at the seat itself. It is dropped, and the opinion stays valid. (Task 1 test.)
3. The job runs again after a restart mid-session. No duplicate card debate for a ticker and session. (Task 4 test.)
4. All free providers are parked for the day. The card debate abstains, the run stops for that day with reason "AI 한도", and the next 5-minute tick does not retry. (Task 4 test.)
5. `/explain` on a debate whose explanation call fails. The user gets a short failure message, nothing is saved, and a later request retries. (Task 5 test.)

---

### Task 1: Card grammar (schema + compact text)

**Files:**
- Create: `src/stockbot/debate/card_schema.py`
- Test: `tests/debate/test_card_schema.py`

**Interfaces:**
- Produces:
  - `Play(id: str, card: str, sign: Literal["+","-"], power: int 1..3, term: Literal["short","mid"])`
  - `Reply(to: str "<seat_id>.<play_id>", rel: Literal[...5], card: str | None)`
  - `CardBody(action: Action, confidence: float 0..1, plays: list[Play], chains: list[list[str]], replies: list[Reply])`. Extra keys are ignored. Validators drop bad plays, chains and replies; a body with 0 valid plays raises ValidationError.
  - `CardOpinion(CardBody)`, adding: `seat_id`, `team: Team`, `round: int`, `valid=True`, `provider`, `model`, `output_tokens: int = 0`, `fail`, `error`, and property `direction` (via `DIRECTION_OF`).
  - `prune_replies(op: CardOpinion, prior: list[CardOpinion]) -> CardOpinion`: drops replies whose target seat/play is not in a valid prior opinion, or that target itself.
  - `compact(op: CardOpinion) -> str`, e.g. `news_macro BUY .62 | p1 OIL_SPIKE-2s p2 RATE_PRESSURE-1m | p1>p2 | ^chart_trend.p1:PRICED_IN`. Invalid → `"<seat> 기권"`.

- [ ] **Step 1: Write failing tests**

```python
def test_body_keeps_valid_parts_and_drops_the_rest():
    b = CardBody.model_validate({"action": "buy", "confidence": 0.6, "rationale": "ignored prose",
        "plays": [{"id": "p1", "card": "oil_spike", "sign": "-", "power": 2, "term": "short"},
                  {"id": "p2", "card": "NOT_A_CARD", "sign": "+", "power": 1, "term": "mid"},
                  {"id": "p3", "card": "UPTREND", "sign": "+", "power": 9, "term": "short"}],
        "chains": [["p1", "p2"], ["p1", "p3"]],
        "replies": [{"to": "news_macro.p1", "rel": "REBUT"}, {"to": "news_macro.p1", "rel": "PRICED_IN"}]})
    assert [p.card for p in b.plays] == ["OIL_SPIKE", "UPTREND"] and b.plays[1].power == 3   # clamped
    assert b.chains == [["p1", "p3"]]                       # p2 was dropped, so its chain goes too
    assert [r.rel for r in b.replies] == ["PRICED_IN"]     # REBUT without a card is dropped
    assert not hasattr(b, "rationale")

def test_no_valid_play_is_a_format_failure():
    with pytest.raises(ValidationError):
        CardBody.model_validate({"action": "HOLD", "confidence": 0.5, "plays": [{"card": "NOPE"}]})

def test_replies_to_unknown_or_own_targets_are_pruned():  # Review Focus 2
    ...  # prior has news_macro p1 only; replies to news_macro.p9, ghost.p1, and own seat are dropped

def test_compact_has_no_free_text():
    assert compact(op) == "news_macro BUY .62 | p1 OIL_SPIKE-2s p2 RATE_PRESSURE-1m | p1>p2"
```

- [ ] **Step 2: Run** `.venv\Scripts\python.exe -m pytest tests/debate/test_card_schema.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `card_schema.py`.
  - Reuse `norm_card` from `cards.py`; power is clamped to 1..3, and an unknown sign or term drops the play.
  - Missing play ids are assigned `p1..pn` in order.
  - Chains keep only lists of 2~4 existing play ids, at most 3.
  - Replies: at most 4; the `card` is normalised; REBUT without a valid card is dropped.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cards): card grammar - plays with sign/power/term, chains, replies (C53)`

### Task 2: Free-only `card:` seats and today's free count

**Files:**
- Modify: `src/stockbot/llm/router.py` (`_ordered`)
- Modify: `src/stockbot/llm/budget.py` (new method)
- Test: `tests/llm/test_card_seats.py`

**Interfaces:**
- Produces:
  - `router.complete("card:<seat>", ...)` uses the chain of `<seat>`, free providers only (`_paid_allowed` is False for any `card:` id).
  - `BudgetTracker.free_calls_today(now: datetime) -> int`: count of today's KST LLMSpend rows with FREE_VERIFIED. This is the same query `reserve` uses; extract it as a helper and use it in both places.

- [ ] **Step 1: Write failing tests**
  - `test_card_seat_uses_the_base_chain_free_only`: base seat `news_case` is in `paid_seats` with a paid client in its chain, and the free client fails. `complete("card:news_case")` raises AllProvidersFailed and the paid client got 0 calls. When the free client answers, the ledger row's `seat_id == "card:news_case"`.
  - `test_free_calls_today_counts_only_today_kst_free_rows`
- [ ] **Step 2: Run** `pytest tests/llm/test_card_seats.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - In `_ordered`: `chain = self.chains.get(seat_id) or self.chains.get(seat_id.removeprefix("card:"), [])`.
  - `_paid_allowed`: return False if `seat_id.startswith("card:")`.
- [ ] **Step 4: Run** the task test plus `tests/llm`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(llm): card:<seat> calls ride the seat's free chain only, free-call count helper (C53)`

### Task 3: Card prompts and CardEngine (rounds, tally twice, graph)

**Files:**
- Create: `src/stockbot/debate/card_prompts.py`
- Create: `src/stockbot/debate/card_engine.py`
- Test: `tests/debate/test_card_engine.py`

**Interfaces:**
- Consumes: Task 1 types; `DebateContext`; `tally.direction_vote`, `tally.team_position` (duck-typed on `.valid/.direction/.team/.seat_id`).
- Produces:
  - `card_prompt(seat, ctx, rnd, prior: list[CardOpinion], horizon) -> LLMRequest`. It reuses the evidence lines of `prompts.seat_prompt`: factor the evidence block out of `seat_prompt` into `evidence_lines(seat, ctx) -> list[str]` and call it from both. The main prompt text must stay byte-identical; the existing prompt tests prove that.
    - System prompt: role/persona, the card grammar rules, the JSON schema and `vocabulary_text()`.
    - Rebuttal rounds show `compact()` of every prior opinion, never prose.
    - `max_tokens=SEAT_MAX_TOKENS`.
  - `CardResult(ticker, as_of, rounds: list[list[CardOpinion]], direction_equal, direction_weighted, deadlock: bool, quorum: bool, graph: dict, calls: int, output_tokens: int)`.
  - `CardEngine(seats, router, cfg: DebateConfig, now_fn).run(ctx, weights) -> CardResult`.
    - Seats are asked via `complete_json(router, f"card:{seat_id}", req, CardBody, now)`.
    - Failures follow `DebateEngine._ask`: an LLMError is `fail="provider"`, unparsable JSON is `fail="format"`.
    - The round loop follows `DebateEngine.run`. The stopping decision uses equal weights (all 1.0). `direction_weighted` is the same final round tallied with `weights`.
  - `build_graph(rounds) -> {"nodes": [...], "edges": [...]}`:
    - node id `"<round>:<seat>:<play>"` with seat, team, round, card, sign, power, term
    - edges `{"kind": "chain"|"reply"|"carry", "src", "dst", "rel"?, "card"?}`
    - a reply goes from the replier's round-r node set to the target's round-(r−1) node
    - carry: same seat and same card in consecutive rounds

- [ ] **Step 1: Write failing tests** (ScriptedRouter scripts keyed by base seat id; the router fallback maps `card:` onto them)
  - `test_unanimous_round0_ends_without_rebuttal`: 10 seats BUY → 1 round, `direction_equal == buy_side`, `calls == 10`.
  - `test_split_goes_to_rebuttal_and_shows_only_compact_cards`: round-1 user prompt contains `"p1 UPTREND+"` and does not contain any `"rationale"` text from the script.
  - `test_weighted_and_equal_tallies_can_differ`
  - `test_graph_has_chain_reply_and_carry_edges`
  - `test_quorum_missing_gives_no_direction`: 6 seats abstain → `quorum False`, `direction_equal None`.
  - `test_main_seat_prompt_unchanged`: snapshot `seat_prompt` of one chart and one news seat before the refactor (hash compared).
- [ ] **Step 2: Run** `pytest tests/debate/test_card_engine.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** both files, plus the `evidence_lines` extraction in `prompts.py`.
- [ ] **Step 4: Run** `pytest tests/debate -q`. Expected: PASS (all existing debate tests included).
- [ ] **Step 5: Commit** `feat(debate): card-only engine - same seats, evidence and decision rule, graph recorded (C53)`

### Task 4: Storage, guarded shadow run, scheduler job

**Files:**
- Modify: `src/stockbot/models.py` (`CardDebateRow`)
- Modify: `src/stockbot/state_file.py` (`TABLES["card_debates"]`)
- Create: `src/stockbot/pipeline/card_shadow.py`
- Modify: `src/stockbot/scheduler.py` (job `card_shadow`, interval 5 min, `max_instances=1`, `coalesce=True`)
- Test: `tests/pipeline/test_card_shadow.py`

**Interfaces:**
- Produces:
  - `CardDebateRow` (`card_debates`) columns:
    - id, ticker, as_of (Date, index), main_debate_id (int, nullable)
    - direction_equal, direction_weighted (str|None), deadlock, quorum (bool)
    - result_json (JSON: rounds), graph_json (JSON)
    - calls, output_tokens (int)
    - explain_text (Text, nullable), created_at
    - unique (ticker, as_of)
  - KV `card_shadow:stop:<session>` = reason string. Once set, that session is skipped.
  - `run_card_shadow(deps, now) -> str`: returns what happened (`"done NVDA"`, `"idle"`, `"stopped: <reason>"`). Rules:
    1. `session = latest trading day ≤ today KST` whose `done:post_close` is set. If none, return `"idle"`.
    2. Skip the session if the stop KV is set, `trading_halted(runtime)`, or `now ≥ open_kst(next_trading_day(session)) − 1h`.
    3. If `budget.free_calls_today(now) ≥ cfg.cost.free_daily_calls − 300`, set stop "무료 호출 예비분 보호".
    4. Target, in this order, with no CardDebateRow for (ticker, as_of): first the tickers of the session's `regular` DebateRows (by id), then the remaining `deps.universe` tickers (spec: all 5 tickers; `main_debate_id` None, compared on outcome only).
    5. Run `CardEngine(DEFAULT_SEATS, deps.engine.router, cfg.debate, now_fn).run(build_context(deps, ticker, session, "regular", holding, None), deps.scoreboard.weights())` and save the row.
    6. If ≥ half the seats in round 0 have `fail == "provider"`, still save the row, then set stop "AI 한도".
    7. One ticker per call.
  - Constant `CARD_RESERVE_CALLS = 300`.

- [ ] **Step 1: Write failing tests** (pipe_fakes `make_deps`, post_close run first)
  - `test_runs_one_ticker_per_tick_on_the_sessions_debated_tickers_and_saves_a_graph`
  - `test_never_twice_for_the_same_ticker_and_session` (Review Focus 3)
  - `test_waits_for_post_close`
  - `test_stops_when_free_reserve_is_reached` (seed LLMSpend rows so `free_calls_today` ≥ 1500−300)
  - `test_stops_for_the_day_when_ai_is_out` (Review Focus 4: scripted router raising RateLimited daily → row saved with quorum False, stop KV set, next tick returns `"stopped: AI 한도"` with 0 new calls)
  - `test_halted_or_too_close_to_open_does_nothing`
  - `test_no_order_no_score_no_telegram`: orders, seat_scores and `notifier.sent` are unchanged across a run.
  - `test_state_file_round_trips_card_debates`
- [ ] **Step 2: Run** `pytest tests/pipeline/test_card_shadow.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** In the scheduler, register `guarded("card_shadow", lambda: run_card_shadow(deps, datetime.now(timezone.utc)))`.
- [ ] **Step 4: Run** `pytest tests/pipeline tests/test_scheduler*.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(pipeline): card shadow debate runs after post-close, free reserve and AI-out guards (C53)`

### Task 5: Compare view, on-demand explanation, Telegram and web

**Files:**
- Create: `src/stockbot/pipeline/card_compare.py`
- Modify: `src/stockbot/telegram/commands.py` (`/shadow`, `/explain N`, HELP, BOT_COMMANDS, button `("🗣 자연어로 설명", f"explain:{id}")`)
- Modify: `src/stockbot/web/routes.py`
- Modify: `web-ui/src/api.ts`, `web-ui/src/pages/Debates.tsx` (a "카드 토론 비교" section), `web-ui/src/pages/DebateDetail.tsx` (a card-graph panel when one exists)
- Test: `tests/pipeline/test_card_compare.py`

**Interfaces:**
- Produces:
  - `compare_rows(deps, limit=20) -> list[dict]`. Each dict holds:
    - id, ticker, as_of, main_debate_id
    - main_direction, card_equal, card_weighted
    - agree (main vs card_equal)
    - ret (None until the horizon passes)
    - main_grade, card_grade (`grade()` outcome or None)
  - `compare_summary(deps, limit=20) -> dict`: n, agree_rate, graded, main_correct, card_correct, avg_out_tokens_main, avg_out_tokens_card.
    - Token averages come from settled LLMSpend rows over the same kst_dates.
    - Main = seat_id in DEFAULT_SEATS ids; card = seat_id LIKE `card:%`.
  - `shadow_text(deps) -> str` (Telegram, Korean).
  - `explain(deps, card_id, now) -> str`:
    - A saved `explain_text` is returned as is.
    - Otherwise one `router.complete("card:reporter", ...)` call with `want_json=False`, max_tokens 1200. The prompt is the compact rounds, the chains/replies and the result, asking for 5~8 Korean sentences (who argued which way and why, which links were cut, the conclusion). The result is saved.
    - On LLMError it returns `"설명을 만들지 못했습니다 (AI 한도·장애). 잠시 뒤 다시 요청하세요."` and saves nothing.
  - Web routes, all requiring auth:
    - `GET /api/card-debates` → `{"summary", "rows"}`
    - `GET /api/card-debates/{id}` → row with rounds and graph, plus `card_names`
    - `POST /api/card-debates/{id}/explain` → `{"text"}`

- [ ] **Step 1: Write failing tests**
  - `test_compare_marks_agreement_and_grades_after_the_horizon`
  - `test_summary_counts_tokens_separately_for_card_and_main_calls`
  - `test_explain_calls_once_then_reuses_the_saved_text`
  - `test_explain_failure_saves_nothing_and_can_retry` (Review Focus 5)
  - `test_telegram_shadow_and_explain_commands` (`/explain 999` → "없습니다"; the callback `explain:<id>` answers)
  - `test_web_card_debate_routes_need_login`
- [ ] **Step 2: Run** `pytest tests/pipeline/test_card_compare.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the backend, then the web UI:
  - Debates page section: table with date, ticker, real result, card result (equal/weighted), agreement, 5-day outcome; summary line on top.
  - Detail: per-round compact card lines, edge list, "자연어로 설명" button that POSTs and shows the text.
  - Seat names come from `SEAT_KO`.
- [ ] **Step 4: Run** `pytest -q` (full) and `cd web-ui; npx tsc --noEmit`. Expected: all pass, tsc exit 0.
- [ ] **Step 5: Commit** `feat: card debate comparison (web + /shadow) and on-demand Korean explanation (/explain) (C53)`

### Task 6: Record and ship

**Files:** `docs/user-commands.md` (C53 row)

- [ ] **Step 1:** Add the C53 row: user words, status, what was built, guards, spec path, test count.
- [ ] **Step 2:** Run the full `pytest -q` and `npx tsc --noEmit`. Expected: green.
- [ ] **Step 3:** Commit `docs: C53 command log`. Push `origin fix/kis-live-gates`, then verify with `git ls-remote`. Never stage `docs/design-concept-summary.txt`.
