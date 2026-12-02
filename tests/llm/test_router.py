from datetime import datetime, timedelta, timezone

import pytest
from llm_fakes import ScriptedClient
from pydantic import BaseModel

from stockbot.config import CostConfig, RuntimeConfig, Settings
from stockbot.llm.base import AllProvidersFailed, LLMError, LLMRequest, LLMResponse, RateLimited
from stockbot.llm.budget import BudgetTracker
from stockbot.llm.cache import CachedClient
from stockbot.llm.router import LLMRouter, build_router, complete_json

NOW = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)


def req(**kw):
    return LLMRequest(system="sys", user=kw.pop("user", "hello"), **kw)


def resp(cost):
    return LLMResponse(text="x", provider="p", model="m", input_tokens=1, output_tokens=1, cost_usd=cost)


class V(BaseModel):
    v: int


FREE_OK = {"fake": {"until": "2027-03-01T00:00:00+00:00", "evidence": "test"}}


@pytest.fixture
def budget(session_factory):
    """Real cost guard: the scripted 'fake' provider is verified free; seat 's' may use paid providers."""
    return BudgetTracker(session_factory, CostConfig(free_verified=FREE_OK, paid_seats=["s"]))


@pytest.fixture
def budget_at_cap(budget):
    budget.record_krw(160_000, NOW)                                     # the monthly cap (KRW)
    return budget


def free_budget():
    from llm_fakes import NullBudget
    return NullBudget()


def test_cache_hit(session_factory):
    inner = ScriptedClient(['{"a":1}'], cost=0.01)
    c = CachedClient(inner, session_factory)
    c.complete(req())
    r2 = c.complete(req())
    assert len(inner.calls) == 1 and r2.cached and r2.cost_usd == 0


def test_cache_key_includes_image(session_factory):
    inner = ScriptedClient(['{"a":1}'])
    c = CachedClient(inner, session_factory)
    c.complete(req(image_png=b"one"))
    c.complete(req(image_png=b"two"))
    assert len(inner.calls) == 2


def test_router_falls_back_on_rate_limit(budget):
    a = ScriptedClient([RateLimited("429")])
    b = ScriptedClient(['{"x":1}'])
    r = LLMRouter({"s": [a, b]}, budget).complete("s", req(), NOW)
    assert r.text == '{"x":1}' and len(a.calls) == 1


class Clock:
    def __init__(self):
        self.t = NOW
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, sec):
        self.slept.append(sec)
        self.t += timedelta(seconds=sec)


def test_router_waits_out_a_short_rate_limit_on_the_same_provider(budget):
    # C49: 8 seats at once overflow Groq's 8,000 tokens/minute; the provider says how long to wait
    clock = Clock()
    a = ScriptedClient([RateLimited("tpm", retry_after=12.0), '{"x":1}'])
    b = ScriptedClient(['{"y":1}'])
    r = LLMRouter({"s": [a, b]}, budget, sleep_fn=clock.sleep, clock=clock.now).complete("s", req(), NOW)
    assert r.text == '{"x":1}' and len(a.calls) == 2 and b.calls == []
    assert len(clock.slept) == 1 and 12.0 <= clock.slept[0] <= 15.0


def test_router_gives_up_waiting_after_a_few_tries(budget):
    clock = Clock()
    a = ScriptedClient([RateLimited("tpm", retry_after=5.0)])
    b = ScriptedClient(['{"y":1}'])
    r = LLMRouter({"s": [a, b]}, budget, sleep_fn=clock.sleep, clock=clock.now).complete("s", req(), NOW)
    assert r.text == '{"y":1}' and 2 <= len(a.calls) <= 4


def test_router_skips_a_provider_whose_daily_quota_is_used_up(budget):
    # Gemini free: 20 requests a day; once refused for the day it is not asked again until the reset
    clock = Clock()
    a = ScriptedClient([RateLimited("rpd", retry_after=3600.0, daily=True), '{"x":1}'])
    b = ScriptedClient(['{"y":1}'])
    router = LLMRouter({"s": [a, b], "t": [a, b]}, budget, sleep_fn=clock.sleep, clock=clock.now)
    assert router.complete("s", req(), NOW).text == '{"y":1}'
    assert router.complete("t", req(user="other"), NOW).text == '{"y":1}'
    assert len(a.calls) == 1 and clock.slept == []                   # no waiting for a day, no second try
    clock.t += timedelta(seconds=3601)                                # the quota is back
    assert router.complete("t", req(user="third"), NOW).text == '{"x":1}'


def test_router_does_not_wait_while_stopped(budget):
    clock = Clock()
    halted = []
    a = ScriptedClient([RateLimited("tpm", retry_after=10.0), '{"x":1}'])

    def sleep(sec):
        clock.sleep(sec)
        halted.append(True)                                           # /stop arrives during the wait
    from stockbot.llm.base import LLMHalted
    router = LLMRouter({"s": [a]}, budget, blocked_fn=lambda: bool(halted), sleep_fn=sleep, clock=clock.now)
    with pytest.raises(LLMHalted):
        router.complete("s", req(), NOW)
    assert len(a.calls) == 1


def test_budget_blocks_paid_not_free(budget_at_cap):
    paid = ScriptedClient(["p"], is_free=False, provider="openai", model="gpt-5-mini")
    free = ScriptedClient(["f"])
    assert LLMRouter({"s": [paid, free]}, budget_at_cap).complete("s", req(), NOW).text == "f"
    assert paid.calls == []


def test_budget_state(budget):  # KRW: monthly cap 160,000, alert at 80 %, daily cap 5,000
    dec20 = NOW.replace(day=20)
    budget.record_krw(130_000, NOW.replace(day=10))                   # 81 % of the month, another day
    assert budget.state(dec20) == "alert"
    budget.record_krw(5_000, dec20)
    assert budget.state(dec20) == "capped"                             # today's cap reached
    assert budget.state(NOW.replace(year=2027, month=1)) == "ok"


def test_router_records_spend(budget):
    paid = ScriptedClient(["p"], is_free=False, provider="openai", model="gpt-5-mini")
    LLMRouter({"s": [paid]}, budget).complete("s", req(), NOW)          # 10 in / 5 out tokens at list price
    assert budget.month_spend(NOW) == pytest.approx((10 * 0.25 + 5 * 2.0) / 1_000_000)


def test_complete_json_retries_once():
    c = ScriptedClient(["not json", '```json\n{"v": 2}\n```'])
    obj, _ = complete_json(LLMRouter({"s": [c]}, free_budget()), "s", req(), V, NOW)
    assert obj.v == 2 and len(c.calls) == 2 and "JSON" in c.calls[1].user


def test_complete_json_gives_up_after_retry():
    c = ScriptedClient(["nope", "still nope"])
    obj, last = complete_json(LLMRouter({"s": [c]}, free_budget()), "s", req(), V, NOW)
    assert obj is None and last.text == "still nope"


def test_image_dropped_for_text_only_model():
    c = ScriptedClient(["{}"], supports_image=False)
    LLMRouter({"s": [c]}, free_budget()).complete("s", req(image_png=b"png"), NOW)
    assert c.calls[0].image_png is None


def test_all_fail_raises():
    with pytest.raises(AllProvidersFailed):
        LLMRouter({"s": [ScriptedClient([LLMError("boom")])]}, free_budget()).complete("s", req(), NOW)


def test_unknown_seat_raises():
    with pytest.raises(AllProvidersFailed):
        LLMRouter({}, free_budget()).complete("nope", req(), NOW)


def test_build_router_uses_only_configured_providers(session_factory, monkeypatch):
    s = Settings(_env_file=None, web_password="p", pin="1", secret_key="k", groq_key="g")
    r = build_router(s, RuntimeConfig(), session_factory)
    for seat in ["chart_trend", "chart_volume", "chart_candle", "news_news", "news_case", "news_macro",
                 "referee", "reporter"]:
        chain = r.chains[seat]
        assert chain and all(c.provider == "groq" for c in chain)


@pytest.mark.network
def test_live_providers_return_json(session_factory):
    try:
        s = Settings()
    except Exception:
        pytest.skip("no .env")
    r = build_router(s, RuntimeConfig(), session_factory)
    seats = [k for k, v in r.chains.items() if v]
    if not seats:
        pytest.skip("no LLM keys configured")
    obj, resp = complete_json(r, seats[0], req(user='Return {"v": 7} as JSON.'), V, datetime.now(timezone.utc))
    assert obj is not None and obj.v == 7, resp
