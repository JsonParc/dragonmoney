from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel


class LLMRequest(BaseModel):
    system: str
    user: str
    image_png: bytes | None = None
    max_tokens: int = 800
    temperature: float = 0.3
    want_json: bool = True


class LLMResponse(BaseModel):
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cached: bool = False
    meta: dict = {}  # provider response metadata (model actually served, id, fingerprint ...); never credentials
    # False when the provider gave no readable usage (token counts): the cost guard then keeps the call at its
    # reserved worst case ('uncertain') instead of settling it at 0
    usage_ok: bool = True


class LLMClient(Protocol):
    provider: str
    model: str
    is_free: bool
    supports_image: bool

    def complete(self, req: LLMRequest) -> LLMResponse: ...


class LLMError(Exception):
    pass


class RateLimited(LLMError):
    """429. retry_after: the wait the provider asked for (seconds), None when it gave none. daily: a per-day
    quota (e.g. Gemini free: 20 requests a day), not worth waiting for inside a debate."""

    def __init__(self, message: str = "", retry_after: float | None = None, daily: bool = False):
        super().__init__(message)
        self.retry_after, self.daily = retry_after, daily


class AllProvidersFailed(LLMError):
    pass


class LLMHalted(LLMError):
    """The /stop emergency halt is in force: no LLM call is made."""


class LLMUncertain(LLMError):
    """The request may have reached the provider but no usable answer came back (timeout, lost connection,
    5xx): it may still be billed, so its reservation stays counted ('uncertain')."""


class LLMBilledFailure(LLMError):
    """The provider answered with usage (so the call is billed) but the answer cannot be used (e.g. a refusal):
    the cost guard settles the usage, the router tries the next provider."""

    def __init__(self, message: str, input_tokens: int = 0, output_tokens: int = 0, model: str | None = None):
        super().__init__(message)
        self.input_tokens, self.output_tokens, self.model = input_tokens, output_tokens, model


class CostBlocked(LLMError):
    """The cost guard refused the call before anything was sent (limits, locks, unknown price)."""
