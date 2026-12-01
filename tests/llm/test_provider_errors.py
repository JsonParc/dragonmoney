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
