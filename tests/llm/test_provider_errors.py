"""Provider clients sort failures for the cost guard: maybe billed (timeout, lost connection, 5xx) -> LLMUncertain,
definitely refused (4xx, rate limit) -> a plain LLMError / RateLimited. The Anthropic client sends the request's
max_tokens (the reservation is computed from it), not a fixed 16,000."""
import anthropic
import httpx
import openai
import pytest

from stockbot.llm.base import LLMError, LLMRequest, LLMUncertain, RateLimited
from stockbot.llm.providers import AnthropicClient, OpenAICompatClient

REQ = LLMRequest(system="s", user="u", max_tokens=321)
HTTP_REQ = httpx.Request("POST", "https://example.invalid/v1")


def _resp(code):
    return httpx.Response(code, request=HTTP_REQ, json={"error": {"message": "x"}})


def _openai(raise_exc):
    c = OpenAICompatClient("openai", None, "k", "gpt-5-mini", False, True)

    def create(**kw):
        raise raise_exc
    c._client.chat.completions.create = create
    return c


def _anthropic(raise_exc=None, capture=None):
    c = AnthropicClient("k", "claude-opus-5-5")

    def create(**kw):
        if capture is not None:
            capture.update(kw)
        raise raise_exc or anthropic.APIConnectionError(request=HTTP_REQ)
    c._client.beta.messages.create = create
    return c


@pytest.mark.parametrize("exc", [
    openai.APITimeoutError(request=HTTP_REQ),
    openai.APIConnectionError(request=HTTP_REQ),
    openai.InternalServerError("boom", response=_resp(500), body=None),
])
def test_openai_maybe_billed_is_uncertain(exc):
    with pytest.raises(LLMUncertain):
        _openai(exc).complete(REQ)


def test_openai_bad_request_is_a_definite_failure():
    with pytest.raises(LLMError) as ei:
        _openai(openai.BadRequestError("bad", response=_resp(400), body=None)).complete(REQ)
    assert not isinstance(ei.value, LLMUncertain)


def test_openai_rate_limit_is_rate_limited():
    with pytest.raises(RateLimited):
        _openai(openai.RateLimitError("slow", response=_resp(429), body=None)).complete(REQ)


# C49: the real 429 texts seen 2026-12-02 (Groq per-minute tokens, Gemini free daily requests)
GROQ_TPM = ("Rate limit reached for model `openai/gpt-oss-120b` in organization `org_x` service tier `on_demand` on "
            "tokens per minute (TPM): Limit 8000, Used 7473, Requested 2163. Please try again in 12.27s.")
GEMINI_RPD = ("You exceeded your current quota. * Quota exceeded for metric: generativelanguage.googleapis.com/"
              "generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash, description: Generate "
              "content requests per day limit exceeded on Free Tier.\nPlease retry in 3h54m10.689999541s.")


def _rate_limited(text):
    resp = httpx.Response(429, request=HTTP_REQ, text=text)   # Gemini sends the reason in the body only
    with pytest.raises(RateLimited) as ei:
        _openai(openai.RateLimitError("Error code: 429", response=resp, body=None)).complete(REQ)
    return ei.value


def test_rate_limit_reads_a_short_per_minute_wait():
    e = _rate_limited(GROQ_TPM)
    assert e.retry_after == pytest.approx(12.27) and not e.daily


def test_rate_limit_reads_a_daily_quota_from_the_body():
    e = _rate_limited(GEMINI_RPD)
    assert e.daily and e.retry_after == pytest.approx(3 * 3600 + 54 * 60 + 10.69, abs=0.01)


def test_rate_limit_without_a_hint_has_no_wait():
    e = _rate_limited("slow down")
    assert e.retry_after is None and not e.daily


@pytest.mark.parametrize("exc", [
    anthropic.APITimeoutError(request=HTTP_REQ),
    anthropic.APIConnectionError(request=HTTP_REQ),
    anthropic.InternalServerError("boom", response=_resp(500), body=None),
])
def test_anthropic_maybe_billed_is_uncertain(exc):
    with pytest.raises(LLMUncertain):
        _anthropic(exc).complete(REQ)


def test_anthropic_bad_request_is_a_definite_failure():
    with pytest.raises(LLMError) as ei:
        _anthropic(anthropic.BadRequestError("bad", response=_resp(400), body=None)).complete(REQ)
    assert not isinstance(ei.value, LLMUncertain)


def test_anthropic_sends_the_requested_max_tokens():
    sent = {}
    with pytest.raises(LLMError):
        _anthropic(capture=sent).complete(REQ)
    assert sent["max_tokens"] == 321
