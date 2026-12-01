"""C41 (2026-12-02): the configured Groq models were shut down (console.groq.com/docs/deprecations).

- groq -> openai/gpt-oss-120b, groq_alt -> openai/gpt-oss-20b (production models, no shutdown announced);
- groq_vision (only a preview vision model is left) is out of every default chain: images stay with Gemini, the
  chart seats keep their text/number analysis on the text providers (the router drops the image for them);
- an unverified free key is still never called (C39).
"""
from datetime import datetime, timezone

import pytest
from llm_fakes import ScriptedClient

from stockbot.config import CostConfig
from stockbot.llm.base import LLMError, LLMRequest
from stockbot.llm.budget import BudgetTracker
from stockbot.llm.pricing import DEFAULT_MODELS, VISION_PROVIDERS
from stockbot.llm.router import DEFAULT_CHAINS, LLMRouter

NOW = datetime(2026, 12, 2, 6, tzinfo=timezone.utc)


def test_groq_text_models_are_the_current_production_ones():
    assert DEFAULT_MODELS["groq"] == "openai/gpt-oss-120b"
    assert DEFAULT_MODELS["groq_alt"] == "openai/gpt-oss-20b"


def test_groq_vision_is_in_no_default_chain():
    assert all("groq_vision" not in chain for chain in DEFAULT_CHAINS.values())


@pytest.mark.parametrize("seat", ["chart_trend", "chart_volume", "chart_candle", "chart_indicator"])
def test_chart_seats_keep_a_vision_provider_and_text_providers(seat):
    chain = DEFAULT_CHAINS[seat]
    if seat in ("chart_trend", "chart_candle"):                       # the seats that look at the chart image
        assert chain[0] in VISION_PROVIDERS and chain[0].startswith("gemini")
    assert any(p in ("groq", "groq_alt") for p in chain)              # text / number analysis goes on
    assert len(chain) >= 2


def test_every_seat_keeps_its_default_chain():
    for seat, chain in DEFAULT_CHAINS.items():
        assert chain, seat
        assert len(set(chain)) == len(chain), seat


def test_a_text_model_gets_the_chart_seat_request_without_the_image(session_factory):
    ok = {"groq": {"until": "2027-03-01T00:00:00+00:00", "evidence": "free plan", "key_id": None}}
    b = BudgetTracker(session_factory, CostConfig(free_verified=ok))
    text_only = ScriptedClient(['{"action": "HOLD"}'], provider="groq", model="openai/gpt-oss-120b",
                               supports_image=False)
    LLMRouter({"chart_trend": [text_only]}, b).complete(
        "chart_trend", LLMRequest(system="s", user="u", image_png=b"\x89PNG..."), NOW)
    assert text_only.calls[0].image_png is None


def test_an_unverified_groq_key_is_still_not_called(session_factory):
    b = BudgetTracker(session_factory, CostConfig())
    g = ScriptedClient(["x"], provider="groq", model="openai/gpt-oss-120b")
    with pytest.raises(LLMError):
        LLMRouter({"s": [g]}, b).complete("s", LLMRequest(system="s", user="u"), NOW)
    assert g.calls == []
