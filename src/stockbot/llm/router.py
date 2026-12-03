"""Per-seat provider chains with free-first fallback, budget enforcement and JSON helpers."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from stockbot.config import RuntimeConfig, Settings
from stockbot.llm.base import (AllProvidersFailed, CostBlocked, LLMBilledFailure, LLMClient, LLMError, LLMHalted,
                               LLMRequest, LLMResponse, LLMUncertain, RateLimited)
from stockbot.llm.budget import BudgetTracker
from stockbot.llm.cache import CachedClient
from stockbot.llm.pricing import DEFAULT_MODELS, FREE_PROVIDERS, VISION_PROVIDERS
from stockbot.secrets_filter import redact

T = TypeVar("T", bound=BaseModel)
log = logging.getLogger(__name__)

SEAT_IDS = ["chart_trend", "chart_volume", "chart_candle", "chart_indicator", "chart_political", "news_news",
            "news_case", "news_macro", "news_fundamental", "news_political", "referee", "reporter"]

# Free-first chains per seat; providers within a team are mixed (spec §7.5). Paid providers (PAID_TAIL) are built
# into every chain when their keys exist but used only for seats the user selected (CostConfig.paid_seats), and
# only after every free provider failed (cost control, plan §9). Images go to Gemini only: groq_vision is out of the
# default chains (C41, its only remaining Groq model is a preview); a text provider gets the chart seats' request
# without the image and keeps their text / number analysis.
DEFAULT_CHAINS: dict[str, list[str]] = {
    "chart_trend": ["gemini", "groq"],
    "chart_volume": ["groq", "gemini_lite", "groq_alt"],
    "chart_candle": ["gemini", "groq"],
    "chart_indicator": ["gemini_lite", "groq", "groq_alt"],
    "news_news": ["groq", "gemini_lite", "groq_alt"],
    "news_fundamental": ["gemini", "groq", "gemini_lite"],
    "news_case": ["gemini", "groq_alt", "groq"],
    "news_macro": ["groq_alt", "gemini_lite", "groq"],
    # C52: political seats; no Gemini Flash (20 free requests a day, already short)
    "chart_political": ["gemini_lite", "groq_alt", "groq"],
    "news_political": ["groq_alt", "gemini_lite", "groq"],
    "referee": ["gemini", "groq", "gemini_lite"],
    "reporter": ["gemini", "groq", "gemini_lite"],
}
PAID_TAIL = ["openai", "anthropic"]
# C53: the card bot asks as "card:<seat>": that seat's chain, free providers only, its own name in the cost ledger
CARD_PREFIX = "card:"

# C49 rate limits. The 8 seats ask at once; free tiers allow little per minute (Groq: 8,000 tokens a minute per
# model) or per day (Gemini 3.5 Flash free: 20 requests). A short wait the provider asks for is waited out on the
# same provider (a few times); a longer one, or a per-day quota, parks that provider until it says it is back, so
# later seats go straight to the next one instead of being refused again.
RATE_WAIT_MAX = 65.0
RATE_TRIES = 3
RATE_PARK_UNKNOWN = 3600.0  # a per-day refusal without a reset time: try again in an hour


class LLMRouter:
    def __init__(self, chains: dict[str, list[LLMClient]], budget: BudgetTracker,
                 blocked_fn: Callable[[], bool] | None = None, sleep_fn: Callable[[float], None] | None = None,
                 clock: Callable[[], datetime] | None = None):
        self.chains = chains
        self.budget = budget
        # checked before EVERY call (not once per run): True -> LLMHalted, nothing is sent. The app wires the
        # /stop emergency halt here; a failing check counts as blocked (fail closed).
        self.blocked_fn = blocked_fn
        self.sleep_fn = sleep_fn or time.sleep
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._parked: dict[int, datetime] = {}  # id(client) -> refused until (wall clock)
        self._park_lock = threading.Lock()

    def _parked_until(self, client: LLMClient) -> datetime | None:
        with self._park_lock:
            until = self._parked.get(id(client))
            if until is not None and self.clock() >= until:
                del self._parked[id(client)]
                return None
            return until

    def _park(self, client: LLMClient, seconds: float) -> None:
        with self._park_lock:
            self._parked[id(client)] = self.clock() + timedelta(seconds=seconds)

    def _paid_allowed(self, seat_id: str) -> bool:
        if seat_id.startswith(CARD_PREFIX):  # C53: the card bot is free-only, whatever paid_seats says
            return False
        try:
            return seat_id in self.budget.config().paid_seats
        except Exception:  # noqa: BLE001 - unreadable: no paid call (fail closed)
            return False

    def _is_free(self, client: LLMClient, now: datetime) -> bool:
        """Free only while the user verified this key as free (C39): an unverified free-tier key is paid."""
        try:
            return self.budget.free_status(client, now) == "FREE_VERIFIED"
        except Exception:  # noqa: BLE001 - unreadable: treat as paid (fail closed)
            return False

    def _ordered(self, seat_id: str, now: datetime) -> list[LLMClient]:
        """Verified-free providers first (in chain order), then paid ones only for a selected seat."""
        chain = self.chains.get(seat_id) or self.chains.get(seat_id.removeprefix(CARD_PREFIX), [])
        frees = [c for c in chain if self._is_free(c, now)]
        paids = [c for c in chain if c not in frees] if self._paid_allowed(seat_id) else []
        return frees + paids

    def _blocked(self) -> bool:
        if self.blocked_fn is None:
            return False
        try:
            return bool(self.blocked_fn())
        except Exception:  # noqa: BLE001
            return True

    def complete(self, seat_id: str, req: LLMRequest, now: datetime) -> LLMResponse:
        if self._blocked():
            raise LLMHalted(f"seat {seat_id}: 긴급 정지 중 (AI 호출 안 함)")
        errors: list[str] = []
        for attempt, client in enumerate(self._ordered(seat_id, now)):
            until = self._parked_until(client)
            if until is not None:  # its quota is used up: not asked again until it said it is back
                errors.append(f"{client.provider}: 사용량 한도 소진 ({until:%H:%M} UTC까지 쉼)")
                continue
            r = req if (req.image_png is None or client.supports_image) else req.model_copy(update={"image_png": None})
            resp = self._try(seat_id, client, r, now, attempt, errors)
            if resp is not None:
                return resp
        raise AllProvidersFailed(f"seat {seat_id}: " + ("; ".join(errors) or "no providers"))

    def _try(self, seat_id: str, client: LLMClient, r: LLMRequest, now: datetime, attempt: int,
             errors: list[str]) -> LLMResponse | None:
        """One provider: its answer, or None after noting why it failed. Waits out a short rate limit."""
        for tries in range(1, RATE_TRIES + 1):
            if self._blocked():  # again before every provider attempt: /stop may land mid-chain or mid-wait
                raise LLMHalted(f"seat {seat_id}: 긴급 정지 중 (남은 AI 호출 중단)")
            lookup = getattr(client, "lookup", None)
            hit = lookup(r) if callable(lookup) else None
            if hit is not None:  # answered from the cache: nothing is sent, nothing reserved
                return hit
            try:  # every attempt reserves its own worst case before anything is sent
                res = self.budget.reserve(seat_id, client, r, now, attempt)
            except CostBlocked as e:
                errors.append(f"{client.provider}: {e}")
                return None
            except Exception as e:  # noqa: BLE001 - the cost check itself failed: nothing is sent (fail closed)
                log.error(redact(f"cost check failed for {seat_id}/{client.provider}: {type(e).__name__}: {e}"))
                errors.append(f"{client.provider}: 비용 점검 실패 ({type(e).__name__})")
                return None
            try:
                resp = client.complete(r)
            except RateLimited as e:  # refused before any work: nothing billed
                self.budget.release(res)
                wait = e.retry_after
                if not e.daily and wait is not None and wait <= RATE_WAIT_MAX and tries < RATE_TRIES:
                    log.info(f"{seat_id}/{client.provider}: rate limited, waiting {wait:.1f}s")
                    self.sleep_fn(wait + 1.0)
                    continue
                if e.daily or (wait is not None and wait > RATE_WAIT_MAX):
                    self._park(client, wait if wait is not None else RATE_PARK_UNKNOWN)
                    log.warning(redact(f"{client.provider}/{client.model}: quota used up, parked: {e}"))
                    errors.append(f"{client.provider}: 사용량 한도 소진" + (" (하루)" if e.daily else ""))
                else:
                    errors.append(f"{client.provider}: 사용량 한도 (분당)")
                return None
            except LLMBilledFailure as e:  # billed but unusable (e.g. a refusal): settle its usage, try the next
                try:
                    self.budget.settle_usage(res, client.provider, client.model, e.input_tokens, e.output_tokens,
                                             e.model)
                except Exception as err:  # noqa: BLE001 - the row stays 'reserved' ('uncertain' at restart)
                    log.error(redact(f"cost settle failed: {type(err).__name__}: {err}"))
                errors.append(f"{client.provider}: {type(e).__name__}")
                return None
            except LLMUncertain as e:  # maybe billed: the reservation stays counted
                self.budget.uncertain(res)
                errors.append(f"{client.provider}: {type(e).__name__}")
                return None
            except LLMError as e:  # definitely refused: nothing billed
                self.budget.release(res)
                errors.append(f"{client.provider}: {type(e).__name__} {str(e)[:120]}")
                return None
            except BaseException:  # unknown outcome (a bug, an interrupt): keep it counted
                self.budget.uncertain(res)
                raise
            try:
                if resp.cached:
                    self.budget.release(res)
                else:
                    self.budget.settle(res, resp)
            except Exception as e:  # noqa: BLE001 - the row stays 'reserved' (counted; 'uncertain' at restart)
                log.error(redact(f"cost settle failed for {seat_id}/{client.provider}: {type(e).__name__}: {e}"))
            return resp
        return None


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.S)


def parse_json_text(text: str) -> dict | None:
    t = _FENCE.sub("", text.strip())
    try:
        v = json.loads(t)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            try:
                v = json.loads(m.group(0))
                return v if isinstance(v, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def complete_json(router: LLMRouter, seat_id: str, req: LLMRequest, model_cls: type[T],
                  now: datetime) -> tuple[T | None, LLMResponse | None]:
    last: LLMResponse | None = None
    for attempt in range(2):
        r = req if attempt == 0 else req.model_copy(
            update={"user": req.user + "\n\n중요: 설명 없이 JSON 객체 하나만 출력하세요. Output ONLY one JSON object."})
        last = router.complete(seat_id, r, now)
        data = parse_json_text(last.text)
        if data is not None:
            try:
                return model_cls.model_validate(data), last
            except ValidationError:
                pass
    return None, last


def _make_client(name: str, settings: Settings) -> LLMClient | None:
    from stockbot.llm.providers import GEMINI_BASE, GROQ_BASE, AnthropicClient, OpenAICompatClient

    model = getattr(settings, f"{name}_model", None) or DEFAULT_MODELS[name]
    free, vision = name in FREE_PROVIDERS, name in VISION_PROVIDERS
    if name.startswith("gemini") and settings.gemini_key:
        return OpenAICompatClient(name, GEMINI_BASE, settings.gemini_key, model, free, vision)
    if name.startswith("groq") and settings.groq_key:
        return OpenAICompatClient("groq", GROQ_BASE, settings.groq_key, model, free, vision)
    if name == "openai" and settings.openai_key:
        return OpenAICompatClient("openai", None, settings.openai_key, model, False, True)
    if name == "anthropic" and settings.anthropic_key:
        return AnthropicClient(settings.anthropic_key, model)
    return None


def build_router(settings: Settings, runtime_cfg: RuntimeConfig, session_factory,
                 budget: BudgetTracker | None = None) -> LLMRouter:
    overrides = {a.seat_id: a.providers for a in runtime_cfg.seats}
    built: dict[str, LLMClient | None] = {}
    chains: dict[str, list[LLMClient]] = {}
    for seat in SEAT_IDS:
        names = overrides.get(seat) or (DEFAULT_CHAINS[seat] + PAID_TAIL)
        chain: list[LLMClient] = []
        for n in names:
            if n not in built:
                c = _make_client(n, settings)
                built[n] = CachedClient(c, session_factory) if c else None
            if built[n] is not None and built[n] not in chain:
                chain.append(built[n])
        chains[seat] = chain

    def halted() -> bool:  # read fresh for every call: /stop takes effect mid-debate
        from stockbot.config import trading_halted
        from stockbot.settings_store import load_runtime

        with session_factory() as s:
            return trading_halted(load_runtime(s))

    return LLMRouter(chains, budget or BudgetTracker(session_factory, runtime_cfg.cost), blocked_fn=halted)
