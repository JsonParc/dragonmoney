# KIS Live Broker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Korea Investment & Securities (KIS) US-stock broker that plugs into the existing `Broker` interface, guarded by a double lock and env-only hard limits, verified by a fake KIS server, then KIS mock, then one real 1-share round trip.

**Architecture:** `KisClient` (httpx, token in memory) → `KisBroker` (implements `broker/base.py:Broker`, persists its orders as `OrderRow(broker="kis_live"|"kis_mock")`) → `SwitchingBroker` placed at `deps.broker`, which delegates to the paper broker or the live KIS broker according to `runtime.mode.broker` and refuses live orders unless `LiveGate` passes. Every call site (`Executor`, pipeline, Telegram) keeps using `deps.broker` unchanged.

**Tech Stack:** Python 3.13, httpx (`MockTransport` for the fake KIS server), SQLAlchemy, pydantic-settings, pytest. No KIS SDK or community library.

**Spec:** `docs/superpowers/specs/2026-11-30-kis-live-broker-design.md`

## Global Constraints

- Base URLs: live `https://openapi.koreainvestment.com:9443`, mock `https://openapivts.koreainvestment.com:29443`. A client is bound to one environment at construction; mock keys can never reach the live URL and vice versa.
- Token: `POST /oauth2/tokenP` body `{"grant_type":"client_credentials","appkey","appsecret"}`; response `access_token`, `access_token_token_expired` (`%Y-%m-%d %H:%M:%S`, KST). Memory only, reused until 5 minutes before expiry, never issued more than once per 60 s.
- Every request headers: `authorization: Bearer <token>`, `appkey`, `appsecret`, `tr_id`, `custtype: P`, `content-type: application/json; charset=utf-8`. POST bodies use UPPERCASE keys. No hashkey.
- Mock tr_id = live tr_id with first letter `T`/`J`/`C` replaced by `V`.
- Orders: limit only, `ORD_DVSN="00"`. Buy `TTTT1002U`, sell `TTTT1006U`, cancel `TTTT1004U` (`RVSE_CNCL_DVSN_CD="02"`). Buy price = ceil(last × 1.005), sell price = floor(last × 0.995), to 2 decimals (4 decimals below $1). Integer shares only. No orders while the market is closed.
- Hard limits come only from env: `STOCKBOT_LIVE_MAX_ORDER_USD`, `STOCKBOT_LIVE_MAX_DAILY_BUY_USD`, `STOCKBOT_LIVE_MAX_DAILY_LOSS_USD`. Pre-enlistment values: 100 / 200 / 30. Missing value ⇒ every live order is refused.
- Live orders need all of: `STOCKBOT_LIVE_TRADING_ENABLED=true`, runtime mode `real`, a passed connection check within 24 h, account sync done since process start, not paused, hard limits passed.
- Keys, secrets, access tokens: never written to DB, files, logs, Telegram, or backups.
- Pacing between KIS calls: live ≥ 0.1 s, mock ≥ 0.5 s. `EGW00201` (rate limit) ⇒ wait and retry read calls up to 3 times; never retry an order POST.
- An order whose response was lost becomes `status="unknown"`; it is never re-sent; new orders on that ticker are blocked until it is resolved.
- Existing patterns: new files LF line endings; settings via `stockbot.config.Settings`; KV state via `settings_store.get_kv/set_kv`; alerts via `deps.notifier.send`; pause via `telegram.commands.set_paused`.

## Review Focus

1. A process restart while an order row is `sending` (died mid-request) — expected: on startup it becomes `unknown` and goes through reconciliation, never re-sent. Test in Task 5.
2. KIS answers HTTP 200 `rt_cd="0"` but with a missing/renamed output field (API spec change) — expected: `KisSchemaError`, new orders paused, alert. Test in Task 4.
3. A limit order partially fills, then expires — expected: cancel the remainder, keep `fill_qty` = filled part, fills/positions reflect only the filled part. Test in Task 5.
4. Share-class tickers (`BRK.B`, `BF-B`) or a ticker missing from the exchange map — expected: order refused with a clear reason and one alert, nothing sent. Test in Task 3.
5. Sub-dollar prices — expected: 4-decimal limit prices; ≥ $1 two decimals. Test in Task 5.

## Additional failure cases (user-requested, 2026-11-30)

Broker data is the final truth for holdings and open orders; no new trade before a successful sync.

| Case | Expected | Owning task / test |
|---|---|---|
| Order accepted but response lost | never re-sent before ccnl/nccs reconciliation | Task 5 `test_timeout_marks_unknown_and_never_resends` |
| Two bot processes on the same DB | only the lease holder may send live orders | Task 7 `test_second_instance_cannot_trade_live` |
| Another process / the KIS app trades the account (orders today not in our DB) | pause new buys + one alert | Task 7 `test_foreign_order_pauses_buys` |
| Telegram update delivered twice | handled once | Task 8 `test_duplicate_telegram_update_handled_once` |
| Balance / cash query fails | raise, never `{}` / `0`; no trade; no stale cache served | Task 4 `test_balance_failure_raises_not_zero` |
| Price moves between the cash/limit check and the send | limits and cash re-checked with the final limit price right before the POST | Task 7 `test_limits_rechecked_at_send_price` |
| Restored from an old Drive backup (KIS holds shares the DB does not know) | unknown holdings ⇒ pause new buys + alert; old `kis_check_ok` (> 24 h) closes the gate | Task 7 `test_restored_old_backup_blocks_buys` |
| Runtime settings row missing/reset after restart | defaults to paper mode, gate closed | Task 7 `test_missing_runtime_defaults_to_paper` |
| Extra fill arrives while a cancel is pending | final filled qty taken from ccnl after the cancel resolves | Task 5 `test_fill_during_cancel_counts` |
| Live key used with the mock environment (or vice versa) | the client never leaves its bound URL; KIS auth error ⇒ pause + alert | Task 2 `test_env_bound_base_url`, Task 7 `test_auth_error_pauses_and_alerts` |
| 1-share round-trip command | goes through `SwitchingBroker` (gate + hard limits + risk); sells only the filled qty | Task 8 `test_roundtrip_respects_limits`, `test_roundtrip_sells_only_filled_qty` |

Tasks 5, 6 and 7 get an extra independent review focused on duplicate-order prevention, state recovery and the live lock.

---

### Task 1: Settings and secret hygiene

**Files:**
- Modify: `src/stockbot/config.py` (Settings)
- Create: `src/stockbot/secrets_filter.py`
- Modify: `src/stockbot/__main__.py` (install filter at startup)
- Test: `tests/broker/test_secrets.py`

**Interfaces:**
- Produces: `Settings` fields `kis_mock_app_key`, `kis_mock_app_secret`, `kis_mock_account`, `kis_live_app_key`, `kis_live_app_secret`, `kis_live_account` (all `str | None = None`), `live_trading_enabled: bool = False`, `live_max_order_usd: float | None = None`, `live_max_daily_buy_usd: float | None = None`, `live_max_daily_loss_usd: float | None = None`.
- Produces: `secret_values(settings) -> list[str]` (non-empty key/secret/telegram token/gdrive secret+refresh token values, length ≥ 8); `register_secret(value: str) -> None` (for runtime tokens); `redact(text: str) -> str` (replaces every registered value with `***`); `install_log_filter() -> None` (adds a `logging.Filter` to the root logger that redacts `record.msg` and string args).

- [ ] **Step 1: Write the failing tests**
  - `test_redact_masks_registered_values`: `register_secret("APPKEY-123456")`; `redact("err appkey=APPKEY-123456 x")` → `"err appkey=*** x"`.
  - `test_log_filter_redacts_messages_and_args(caplog)`: after `install_log_filter()` and registering `"SECRETSECRET"`, `logging.getLogger("x").warning("boom %s", "SECRETSECRET")` → `"SECRETSECRET" not in caplog.text` and `"***" in caplog.text`.
  - `test_secret_values_collects_kis_keys`: `Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k", kis_live_app_key="LIVEKEY1234")` → `"LIVEKEY1234" in secret_values(s)`; short values (< 8 chars) are not collected.
  - `test_live_trading_disabled_by_default`: `Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k").live_trading_enabled is False`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/broker/test_secrets.py -q` — Expected: FAIL (import errors).
- [ ] **Step 3: Implement** the fields and `secrets_filter.py` (module-level set of registered values). Call `register_secret` for every `secret_values(settings)` item and `install_log_filter()` in `__main__.main` before anything else runs, and in `app_factory.build_deps`.
- [ ] **Step 4: Run** the tests — Expected: PASS. Add `tests/broker` to `pythonpath` in `pyproject.toml`.
- [ ] **Step 5: Commit** `feat(kis): live/mock settings and secret redaction`

### Task 2: KisClient (transport, token, errors) + fake KIS server

**Files:**
- Create: `src/stockbot/broker/kis_client.py`
- Create: `tests/broker/kis_fake.py` (fake server: `FakeKis` with a `transport` property returning `httpx.MockTransport`, programmable responses per `(method, path, tr_id)`, call log, token issue counter, `fail_next(path, kind)` for `"timeout" | "auth" | "rate" | "http500"`)
- Test: `tests/broker/test_kis_client.py`

**Interfaces:**
- Consumes: `register_secret` (Task 1).
- Produces:
  - `LIVE_URL`, `MOCK_URL` constants.
  - Exceptions: `KisError(Exception)`; `KisAuthError(KisError)`; `KisRateLimited(KisError)`; `KisApiError(KisError)` with `.msg_cd`, `.msg`; `KisSchemaError(KisError)`; `KisTimeout(KisError)` (request sent, outcome unknown).
  - `class KisClient(env: Literal["live","mock"], app_key: str, app_secret: str, account: str, client: httpx.Client | None = None, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep)`; attributes `env`, `cano` (first 8 digits), `acnt_prdt_cd` (last 2).
  - `KisClient.tr(tr_id: str) -> str` (mock prefix rule).
  - `KisClient.get(path: str, tr_id: str, params: dict) -> tuple[dict, dict]` (body, response headers) — retries `KisRateLimited` up to 3 times with 1 s, 2 s, 4 s sleeps; refreshes token once on `KisAuthError` then retries once.
  - `KisClient.get_all(path: str, tr_id: str, params: dict, list_key: str = "output1", fk: str = "CTX_AREA_FK200", nk: str = "CTX_AREA_NK200", max_pages: int = 20) -> list[dict]` (follows `tr_cont` `M`/`F`).
  - `KisClient.post(path: str, tr_id: str, body: dict) -> dict` — no retry of any kind; `httpx.TimeoutException`/`httpx.TransportError` after the request was sent ⇒ `KisTimeout`.
  - `KisClient.token() -> str`.
- Error classification: HTTP 401/403, or `msg_cd` in `AUTH_CODES = {"EGW00121", "EGW00123"}` ⇒ `KisAuthError`; `msg_cd == "EGW00201"` ⇒ `KisRateLimited`; other `rt_cd != "0"` ⇒ `KisApiError`; non-JSON body ⇒ `KisSchemaError`.

- [ ] **Step 1: Write the failing tests** (all against `FakeKis`)
  - `test_token_issued_once_and_reused`: two `get` calls → `fake.token_issues == 1`.
  - `test_token_refreshed_before_expiry`: clock advanced to 4 min before `access_token_token_expired` → next call issues a new token.
  - `test_token_issue_never_more_than_once_per_minute`: token endpoint fails, two immediate calls → second raises `KisAuthError` without hitting the token endpoint again.
  - `test_token_registered_as_secret`: after a call, `redact(fake.issued_token) == "***"`.
  - `test_mock_tr_id_prefix`: `KisClient("mock", ...).tr("TTTT1002U") == "VTTT1002U"`; live returns unchanged.
  - `test_env_bound_base_url`: mock client's requests all go to `MOCK_URL`, live to `LIVE_URL`.
  - `test_required_headers_present`: every logged request has `appkey`, `appsecret`, `authorization`, `tr_id`, `custtype == "P"`.
  - `test_rate_limited_read_retries_then_succeeds`: `fail_next(..., "rate")` once → `get` returns body; `sleep` called with `1`.
  - `test_auth_error_refreshes_token_once`: `fail_next(..., "auth")` once → succeeds; `token_issues == 2`.
  - `test_post_timeout_raises_kis_timeout_and_is_not_retried`: `fail_next(order_path, "timeout")` → `KisTimeout`; fake saw exactly 1 order request.
  - `test_post_rate_limit_not_retried`: → `KisRateLimited`, 1 request.
  - `test_paging_follows_tr_cont`: 3 pages (`tr_cont` `M`, `M`, `D`) → `get_all` returns all rows; 2nd/3rd requests carry `tr_cont: N` and the previous page's `ctx_area_fk200/nk200`.
  - `test_non_json_body_is_schema_error`.
  - `test_pacing_between_calls`: mock env, two calls with clock unchanged → `sleep` called with ≥ 0.5.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/broker/test_kis_client.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** `kis_client.py`. Token expiry string is KST: parse with `market_calendar.KST`.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(kis): REST client with token reuse, pacing and error classes`

### Task 3: US exchange map

**Files:**
- Create: `scripts/build_us_exchanges.py` (PC-only: download KIS master files `https://new.real.download.dws.co.kr/common/master/{nas,nys,ams}mst.cod.zip`; if unreachable, print instructions and exit 1)
- Create: `data_static/us_exchanges.csv` (columns `ticker,exchange` with exchange in `NASD|NYSE|AMEX`; generated by the script, covers `sp500.csv` + `etfs.csv`)
- Create: `src/stockbot/broker/kis_symbols.py`
- Test: `tests/broker/test_kis_symbols.py`

**Interfaces:**
- Produces: `order_exchange(ticker: str) -> str | None` (`"NASD"|"NYSE"|"AMEX"`); `quote_exchange(order_ex: str) -> str` (`NASD→NAS`, `NYSE→NYS`, `AMEX→AMS`); `kis_symbol(ticker: str) -> str | None` — returns the ticker unchanged when it has no `.`/`-`; share-class tickers return `None` unless the CSV lists them explicitly.

- [ ] **Step 1: Write the failing tests**
  - `test_known_tickers`: `order_exchange("AAPL") == "NASD"`, `order_exchange("JPM") == "NYSE"`, `quote_exchange("NASD") == "NAS"`.
  - `test_unknown_ticker_is_none`: `order_exchange("ZZZZ") is None`.
  - `test_share_class_ticker_refused_without_mapping`: `kis_symbol("BRK.B") is None` (unless the CSV contains it).
  - `test_csv_covers_universe`: ≥ 95 % of `sp500.csv` tickers have an exchange.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Run the script on the PC** to produce the CSV; implement `kis_symbols.py` (CSV loaded once, `functools.lru_cache`).
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(kis): ticker to exchange map from KIS master files`

### Task 4: KisBroker read side (quote, positions, cash, connection check)

**Files:**
- Create: `src/stockbot/broker/kis_parse.py` (every KIS field name lives here, nowhere else)
- Create: `src/stockbot/broker/kis.py`
- Test: `tests/broker/test_kis_broker_read.py` (fixtures in `kis_fake.py` mirror the sample's field names)

**Interfaces:**
- Consumes: `KisClient` (Task 2), `kis_symbols` (Task 3), `broker.base.Quote`, `risk.portfolio.PositionView`.
- Produces:
  - `parse_quote(body: dict, ticker: str, now: datetime) -> Quote` — from `GET /uapi/overseas-price/v1/quotations/price`, tr_id `HHDFS00000300`, params `AUTH=""`, `EXCD`, `SYMB`; fields `output.last`, `output.base` (prev close). Missing/empty ⇒ `KisSchemaError`.
  - `parse_positions(rows: list[dict]) -> dict[str, PositionView]` — from `inquire-balance` (`TTTS3012R`, params `OVRS_EXCG_CD="NASD"`, `TR_CRCY_CD="USD"`); fields `ovrs_pdno`, `ovrs_cblc_qty`, `pchs_avg_pric`, `now_pric2`; rows with qty 0 skipped.
  - `parse_usd_cash(body: dict) -> float` — from `inquire-present-balance` (`CTRP6504R`, `WCRC_FRCR_DVSN_CD="02"`, `NATN_CD="840"`, `TR_MKET_CD="00"`, `INQR_DVSN_CD="00"`); USD row of `output2`, field `frcr_dncl_amt_2`.
  - `class KisBroker(client: KisClient, session_factory, notifier, name: str)`; `name` is `"kis_live"` or `"kis_mock"`.
  - `KisBroker.get_quote(ticker) -> Quote`, `.positions() -> dict[str, PositionView]` (cached 30 s), `.cash() -> float` (cached 30 s), `.equity() -> float`.
  - `KisBroker.check(now: datetime) -> CheckReport` where `CheckReport(ok: bool, lines: list[str], at: datetime)`; runs token → positions → cash → quote("AAPL"); on success stores `set_kv("kis_check_ok", {"env": name, "at": iso})`.
- [ ] **Step 1: Write the failing tests**
  - `test_quote_parsed`: fake returns `last="187.25"`, `base="185.00"` → `Quote(price=187.25, prev_close=185.0)`.
  - `test_positions_and_cash`: two holdings (one with qty 0) → one `PositionView`; cash = 512.3.
  - `test_positions_cached`: two calls within 30 s → one balance request.
  - `test_missing_field_is_schema_error`: quote body without `last` → `KisSchemaError` (Review Focus 2).
  - `test_check_success_records_kv`: `check(now).ok` and `get_kv(s, "kis_check_ok")["env"] == "kis_mock"`.
  - `test_check_failure_reports_without_secrets`: fake auth failure → `ok is False`, the app key string not in any `lines`.
  - `test_balance_failure_raises_not_zero`: warm cache, advance clock past 30 s, balance endpoint fails → `positions()` and `cash()` raise `KisError` (no `{}`, no `0`, no stale cached value).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** `kis_parse.py` and the read half of `kis.py`.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(kis): quotes, balance and connection check`

### Task 5: KisBroker order side (place, sync, cancel, unknown reconciliation)

**Files:**
- Modify: `src/stockbot/broker/kis.py`, `src/stockbot/broker/kis_parse.py`
- Test: `tests/broker/test_kis_broker_orders.py`

**Interfaces:**
- Consumes: `orders_store.row_from_intent`, `OrderRow`, `risk.guards.FillRecord`, `risk.rules.OrderIntent`, `market_calendar.is_market_open`.
- Produces:
  - `limit_price(side: str, last: float) -> float` (rounding per Global Constraints).
  - `KisBroker.place(intent: OrderIntent, now: datetime, pre_send_check: Callable[[OrderIntent, float], str | None] | None = None) -> OrderResult`: fetches a fresh quote, computes `limit_price`, calls `pre_send_check(intent, price)` right before the POST (a returned string ⇒ `rejected` with that reason, nothing sent); idempotency claim on `OrderRow.idempotency_key` (existing row ⇒ return its result, send nothing); refuses when market closed (`deferred`), when the ticker has an `unknown` row (`rejected`, guard `KIS_UNKNOWN_PENDING`), or when `kis_symbol`/`order_exchange` is None (`rejected`, guard `KIS_NO_SYMBOL`, one alert). Commits `status="sending"` with `limit_price` **before** the POST; on success stores `OrderRow.message = "ODNO=<odno>"` and `status="open"`; `KisTimeout` ⇒ `status="unknown"`; `KisApiError` ⇒ `rejected` with KIS `msg1` (redacted).
  - `KisBroker.process_open_orders(now: datetime, allow_buys: bool = True) -> list[OrderResult]`: one `inquire-ccnl` (`TTTS3035R`, all-inclusive params, today's US session date range) → match `odno` to `open` rows, record fills (`fill_qty`, `fill_price`, `filled_at`, `status="filled"` when `nccs_qty == 0`); `open` rows past `expires_at` ⇒ cancel POST (`TTTT1004U`, `ORGN_ODNO`, `RVSE_CNCL_DVSN_CD="02"`, `OVRS_ORD_UNPR="0"`), status `cancelling` → `expired` once ccnl shows no remainder; `unknown` rows ⇒ matched by (ticker, side, qty, `ord_tmd` ≥ sent time) → adopt odno; still unmatched after the session closed ⇒ `rejected`, message `미접수 확인`, one alert.
  - `KisBroker.mark_interrupted() -> int`: at startup, every `sending` row of this broker ⇒ `unknown`.
  - `KisBroker.fills_since(since) -> list[FillRecord]`, `KisBroker.realized_pnls() -> list[float]` (sell fill price − position avg price captured at send time, stored on the row) — both read `OrderRow` where `broker == self.name`.
  - ccnl fields in `kis_parse.parse_fills(rows) -> list[KisFill]` where `KisFill(odno, ticker, side, ord_qty, filled_qty, avg_price, remaining_qty, ord_time)` from `odno`, `pdno`, `sll_buy_dvsn_cd` (`01` sell, `02` buy), `ft_ord_qty`, `ft_ccld_qty`, `ft_ccld_unpr3`, `nccs_qty`, `ord_tmd`.
- [ ] **Step 1: Write the failing tests**
  - `test_limit_price_rounding`: `limit_price("buy", 187.2) == 188.14`, `limit_price("sell", 187.2) == 186.26`, `limit_price("buy", 0.5123) == 0.5149` (Review Focus 5).
  - `test_place_sends_one_limit_order_with_exchange`: body has `ORD_DVSN == "00"`, `OVRS_EXCG_CD == "NASD"`, `PDNO == "AAPL"`, `ORD_QTY == "1"`; row `open`, message `ODNO=0000123`.
  - `test_place_is_idempotent`: same intent twice → fake saw 1 order POST.
  - `test_timeout_marks_unknown_and_never_resends`: `fail_next(order, "timeout")` → `unknown`; calling `place` again with the same key and with a new key on the same ticker → no further POST, second result guard `KIS_UNKNOWN_PENDING`.
  - `test_unknown_reconciled_from_ccnl`: ccnl later contains a matching row → row becomes `open`/`filled` with that odno.
  - `test_unknown_unmatched_after_close_is_rejected_with_alert`.
  - `test_interrupted_sending_becomes_unknown_on_startup`: row `sending` in DB → `mark_interrupted() == 1`, row `unknown` (Review Focus 1).
  - `test_partial_fill_then_expiry_cancels_remainder`: ccnl shows 1 of 3 filled; `now > expires_at` → cancel POST with that odno; after ccnl shows remaining 0 → `expired`, `fill_qty == 1`; `fills_since` lists qty 1 (Review Focus 3).
  - `test_fill_during_cancel_counts`: cancel sent with 1 of 3 filled; next ccnl shows 2 filled, 0 remaining → `expired` with `fill_qty == 2`.
  - `test_pre_send_check_can_refuse`: `place(intent, now, pre_send_check=lambda i, price: "too big")` → `rejected`, 0 POSTs.
  - `test_market_closed_defers_without_sending`.
  - `test_no_symbol_rejected_and_alerted_once`: `BRK.B` twice → 0 POSTs, 1 alert (Review Focus 4).
  - `test_api_error_message_is_redacted`: fake error `msg1` containing the app key → row message contains `***`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.** No schema change: the odno and, for sells, the position avg price at send time live in `OrderRow.message` as `ODNO=<odno>;AVG=<avg>`; `realized_pnls` parses them back.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(kis): orders, fills sync, cancel on expiry, lost-response reconciliation`

### Task 6: Hard limits and live gate

**Files:**
- Create: `src/stockbot/risk/hard_limits.py`
- Create: `src/stockbot/broker/live_gate.py`
- Test: `tests/broker/test_live_gate.py`

**Interfaces:**
- Consumes: `Settings` (Task 1), `get_kv`/`set_kv`, `OrderRow`, `KisBroker.equity()` (Task 4).
- Produces:
  - `HardLimits(max_order_usd: float | None, max_daily_buy_usd: float | None, max_daily_loss_usd: float | None)` with `HardLimits.from_settings(settings)`, `.complete -> bool`.
  - `check_hard_limits(limits: HardLimits, intent: OrderIntent, price: float, today_buy_usd: float) -> str | None` — returns a reason string (refuse) or None. Sells are never refused by the buy caps.
  - `today_buy_usd(session_factory, broker_name: str, session_date: date) -> float` — sums `qty × limit_price` of this broker's buy rows created in that US session with status in `sending, open, filled, unknown, cancelling`.
  - `class LiveGate(settings, session_factory, runtime_fn, clock)`: `.reasons(now: datetime) -> list[str]` (empty = open); checks env flag, mode `real`, `kis_check_ok` within 24 h for `kis_live`, `synced` flag set this process, not paused, `HardLimits.complete`. `.mark_synced()`.
  - `daily_loss_guard(deps, broker: KisBroker, now: datetime) -> bool` — stores `set_kv("kis_day_start", {"date", "equity"})` on the first call of a US session; if `start − equity > max_daily_loss_usd` ⇒ `set_paused(deps, True, "실전 하루 손실 한도 초과")`, one alert, returns True.
- [ ] **Step 1: Write the failing tests**
  - `test_gate_closed_by_default` → reasons include the env flag.
  - `test_gate_requires_every_condition`: parametrize removing each condition in turn → exactly that reason appears.
  - `test_gate_open_when_all_met`.
  - `test_check_older_than_24h_closes_gate`.
  - `test_order_over_max_refused`: limits 100/200/30, buy 1 × $150 → reason mentions `$100`.
  - `test_daily_buy_total_refused`: existing buys $150 today + new $80 → refused.
  - `test_sells_not_capped`.
  - `test_missing_limit_refuses_everything`: `HardLimits(None, 200, 30).complete is False`.
  - `test_daily_loss_pauses_and_alerts_once`: start 1000, equity 960 with cap 30 → paused, one alert; second call no new alert.
  - `test_limits_not_changeable_from_runtime`: patching runtime settings via the web API (`PATCH /api/settings`) with any `live_max_*` key leaves `HardLimits.from_settings` unchanged.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(kis): env-only hard limits and live double lock`

### Task 7: SwitchingBroker and wiring

**Files:**
- Create: `src/stockbot/broker/switching.py`
- Modify: `src/stockbot/app_factory.py`, `src/stockbot/pipeline/deps.py` (`real_broker: Any = None`, `live_gate: Any = None`), `src/stockbot/telegram/commands.py` (`set_broker_mode`), `src/stockbot/pipeline/daily.py` (`pre_open`), `src/stockbot/scheduler.py` (`catch_up` startup sync)
- Test: `tests/broker/test_switching.py`, additions to `tests/telegram/test_commands.py`

**Interfaces:**
- Consumes: `PaperBroker`, `KisBroker`, `LiveGate`, `check_hard_limits`, `today_buy_usd`, `daily_loss_guard`.
- Produces:
  - `class SwitchingBroker(paper, live: KisBroker | None, gate: LiveGate, runtime_fn, settings, session_factory)` implementing `Broker`; `name` property = active broker name; `active()` returns `live` when `runtime_fn().mode.broker == "real"` else `paper`. In real mode `place()` returns `OrderResult(status="rejected", guard="LIVE_LOCKED", message=", ".join(gate.reasons(now)))` when the gate is closed, and `guard="HARD_LIMIT"` when `check_hard_limits` refuses; reads (`positions`, `cash`, `get_quote`, `fills_since`, `realized_pnls`, `process_open_orders`) delegate to `active()`.
  - `build_deps`: `deps.real_broker = KisBroker(KisClient("live", ...), ...)` only when all three live env values exist; `deps.broker = SwitchingBroker(...)`; `Executor` receives the same `SwitchingBroker`.
  - `set_broker_mode(deps, "real")` refuses unless `deps.real_broker` exists, `settings.live_trading_enabled`, and `kis_check_ok` for `kis_live` within 24 h; message lists what is missing.
  - Startup (`catch_up`) and `pre_open` in real mode: `live.mark_interrupted()`, sync positions/cash/ccnl, `live.check(now)`, `gate.mark_synced()`; any `KisError` ⇒ `set_paused(deps, True, "실전 연결 오류")` + alert. `pre_open` also runs `daily_loss_guard`.
  - Any `KisAuthError`/`KisSchemaError` raised inside `SwitchingBroker` ⇒ pause + alert (redacted), result `rejected`. Three consecutive `KisError`s ⇒ pause + alert.
  - Real mode, buys: refused with `guard="KIS_CASH"` when `qty × limit price > live.cash()` (spendable = min(KIS USD cash, runtime `budget_usd`, hard limits); the budget part is already enforced by the existing risk rules).
  - Real mode, `positions()` returns only tickers the bot itself bought (a `filled` buy row with `broker == "kis_live"`); other holdings are never traded.
  - Foreign state ⇒ pause new buys (`set_paused`, reason `실계좌에 봇이 모르는 보유/주문`) + one alert listing them: KIS holdings not owned by the bot and not acknowledged, or KIS orders today whose odno is not in our DB. `/resume` (PIN) stores the current unknown tickers in `set_kv("kis_ack_unknown", [...])`; acknowledged tickers stay untouched and no longer pause.
  - Hard limits and KIS cash are checked inside `pre_send_check` with the final limit price (not before the quote).
  - Instance lease: `set_kv("live_lease", {"id": <uuid per process>, "at": iso})` refreshed every sync; a process whose id is not the holder of a lease fresher than 10 minutes gets `LIVE_LOCKED` (reason `다른 인스턴스가 실전 주문 중`). The lease is taken at startup sync only if absent or stale.
- [ ] **Step 1: Write the failing tests**
  - `test_paper_mode_uses_paper_broker`.
  - `test_real_mode_closed_gate_rejects_without_sending`: fake KIS saw 0 order POSTs.
  - `test_real_mode_open_gate_sends_to_kis`.
  - `test_hard_limit_rejects_in_real_mode`.
  - `test_auth_error_pauses_and_alerts`.
  - `test_three_consecutive_errors_pause`.
  - `test_restart_with_real_mode_does_not_trade_before_sync`: new `SwitchingBroker` with mode real → `place` rejected `LIVE_LOCKED` (reason "동기화"); after startup sync → allowed.
  - `test_pause_survives_restart`: paused set, rebuild deps on the same DB → still paused.
  - `test_buy_above_kis_cash_refused`: KIS cash $50, buy 1 × $80 → guard `KIS_CASH`, 0 POSTs.
  - `test_manual_holdings_hidden_and_alerted`: KIS holds `AAPL` (bot bought) and `TSLA` (user bought in the app) → `positions()` has only `AAPL`; buys paused; alert mentions `TSLA` once; after `/resume` + PIN no pause on the next sync.
  - `test_foreign_order_pauses_buys`: today's ccnl contains an odno not in our DB → paused, alert.
  - `test_restored_old_backup_blocks_buys`: DB lacks the bot's last filled buy (restored backup) and `kis_check_ok` is 3 days old → gate closed; after sync the holding is unknown → buys paused.
  - `test_second_instance_cannot_trade_live`: two `SwitchingBroker`s on one DB, first syncs → second's `place` gets `LIVE_LOCKED`.
  - `test_limits_rechecked_at_send_price`: gate open, quote $90 when staged, $120 at send with max order $100 → `HARD_LIMIT`, 0 POSTs.
  - `test_missing_runtime_defaults_to_paper`: delete the runtime settings row → `active()` is paper, `place` goes to paper.
  - Telegram: `test_mode_real_refused_without_env_flag`, `test_mode_real_refused_without_fresh_check`, `test_mode_real_allowed_with_pin_when_all_met`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite** `.venv/Scripts/python -m pytest -q` — Expected: all PASS (existing 281 + new).
- [ ] **Step 5: Commit** `feat(kis): switching broker, startup sync, live mode gating`

### Task 8: Operator commands, secret-leak sweep, docs

**Files:**
- Modify: `src/stockbot/telegram/commands.py` (`/kischeck`, status lines), `src/stockbot/__main__.py` (`--kis-check`, `--kis-roundtrip TICKER`, `--kis-env mock|live`), `render.yaml` (live/mock env keys `sync: false`, `STOCKBOT_LIVE_TRADING_ENABLED` value `"false"`, the three limits), `.env.example`, `README.md` (KIS section: account, API application, 2FA, env vars, alimtalk-per-token note, roundtrip procedure, switching to live from the phone, raising limits later, disabling auto-deploy before live)
- Test: `tests/broker/test_ops.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `kis_status_lines(deps, now) -> list[str]` (env flag, mode, last check age, gate reasons, hard limits) appended to `/status`; `roundtrip(deps, ticker: str, env: Literal["mock","live"], now_fn, wait_fn, timeout_s: int = 600) -> list[str]` — sends through the same `SwitchingBroker` path (gate, hard limits, `pre_send_check`, idempotency) with intents of kind `new_buy` qty 1 then `sell` of **the filled qty only**; aborts and cancels on timeout; for `live` it requires the live gate exactly like the bot.
- Produces: `TelegramPoller` drops an `update_id` it has already handled (in-memory set of the last 1000 ids plus the persisted offset).
- [ ] **Step 1: Write the failing tests**
  - `test_kischeck_command_reports_ok` (fake mock broker) and `test_kischeck_without_kis_configured`.
  - `test_status_shows_gate_reasons`.
  - `test_roundtrip_buys_then_sells_one_share` (fake fills immediately) and `test_roundtrip_timeout_cancels`.
  - `test_roundtrip_respects_limits`: 1 share at $150 with max order $100 → refused, 0 POSTs.
  - `test_roundtrip_sells_only_filled_qty`: buy times out with 0 filled → cancel, no sell sent.
  - `test_duplicate_telegram_update_handled_once`: the same update (`/pause`, `update_id` 7) delivered in two polls → `handle_text` called once.
  - `test_no_secret_anywhere_after_full_flow`: run place/sync/cancel/auth-failure/check/backup snapshot with the fake; then assert none of the key, secret, issued token strings appear in: a full SQL dump of the DB, `caplog.text`, every `deps.notifier` message, and the decompressed snapshot bytes.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite** — Expected: all PASS.
- [ ] **Step 5: Commit** `feat(kis): kischeck, roundtrip CLI, docs and render env`

### Task 9: Verification against KIS (needs the user's keys)

**Files:**
- Modify (only if KIS differs from the samples): `src/stockbot/broker/kis_parse.py`, `tr_id` constants, `tests/broker/kis_fake.py` fixtures
- Modify: `docs/superpowers/plans/2026-11-26-plan1-rulings.md` (append observed facts)

- [ ] **Step 1: Mock check** — `start.bat --kis-check --kis-env mock` → Expected: all lines OK. Record actual field names for quote, balance, present-balance.
- [ ] **Step 2: Mock round trip during US hours** — `start.bat --kis-roundtrip AAPL --kis-env mock` → Expected: buy filled, sell filled. Record which mock sell tr_id the server accepted (`VTTT1006U` vs `VTTT1001U`) and the order response fields.
- [ ] **Step 3: Fix any mismatch** in `kis_parse.py`/constants and the fake fixtures; re-run the full suite — Expected: all PASS.
- [ ] **Step 4: Live check** with `STOCKBOT_LIVE_TRADING_ENABLED=true`, limits 100/200/30, small USD deposited — `start.bat --kis-check --kis-env live` → Expected: OK, USD cash shown.
- [ ] **Step 5: Live round trip** of one low-priced share during US hours — `start.bat --kis-roundtrip <TICKER> --kis-env live` → Expected: both fills; KIS app shows the two executions.
- [ ] **Step 6: Re-lock** — set `STOCKBOT_LIVE_TRADING_ENABLED=false`, mode paper; ask the user for the app-key validity period shown by KIS and record it in the rulings file.
- [ ] **Step 7: Commit** `chore(kis): verified against KIS mock and live`
