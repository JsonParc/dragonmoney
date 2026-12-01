"""Provider clients. OpenAI-compatible endpoints (OpenAI, Groq, Gemini) share one client;
Claude goes through the official Anthropic SDK."""
from __future__ import annotations

import base64

from stockbot.llm.base import LLMError, LLMRequest, LLMResponse, LLMUncertain, RateLimited
from stockbot.llm.pricing import cost

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
GROQ_BASE = "https://api.groq.com/openai/v1"


class OpenAICompatClient:
    def __init__(self, provider: str, base_url: str | None, api_key: str, model: str, is_free: bool,
                 supports_image: bool, timeout: float = 60.0):
        import openai

        self.provider, self.model, self.is_free, self.supports_image = provider, model, is_free, supports_image
        self._client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)

    def complete(self, req: LLMRequest) -> LLMResponse:
        import openai

        content: list | str = req.user
        if req.image_png is not None:
            b64 = base64.b64encode(req.image_png).decode()
            content = [{"type": "text", "text": req.user},
                       {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
        try:
            r = self._client.chat.completions.create(
                model=self.model, max_tokens=req.max_tokens, temperature=req.temperature,
                messages=[{"role": "system", "content": req.system}, {"role": "user", "content": content}],
            )
        except openai.RateLimitError as e:
            raise RateLimited(str(e)) from e
        except (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError) as e:
            raise LLMUncertain(str(e)) from e  # may have been processed and billed: counted at the reservation
        except openai.APIError as e:
            raise LLMError(str(e)) from e
        text = (r.choices[0].message.content or "") if r.choices else ""
        tin = getattr(r.usage, "prompt_tokens", 0) or 0
        tout = getattr(r.usage, "completion_tokens", 0) or 0
        meta = {"id": getattr(r, "id", None), "model": getattr(r, "model", None),
                "system_fingerprint": getattr(r, "system_fingerprint", None),
                "finish_reason": r.choices[0].finish_reason if r.choices else None}
        return LLMResponse(text=text, provider=self.provider, model=self.model, input_tokens=tin,
                           output_tokens=tout, cost_usd=cost(self.model, self.is_free, tin, tout), meta=meta)


class AnthropicClient:
    """Claude via the official SDK. Sampling params are not sent (rejected on current models);
    server-side refusal fallback is enabled by default."""

    provider = "anthropic"
    is_free = False
    supports_image = True

    def __init__(self, api_key: str, model: str, timeout: float = 120.0):
        import anthropic

        self.model = model
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=0)

    def complete(self, req: LLMRequest) -> LLMResponse:
        import anthropic

        content: list = []
        if req.image_png is not None:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                        "data": base64.standard_b64encode(req.image_png).decode()}})
        content.append({"type": "text", "text": req.user})
        try:
            r = self._client.beta.messages.create(  # the reserved max_tokens, never more (cost control)
                model=self.model, max_tokens=req.max_tokens, system=req.system,
                messages=[{"role": "user", "content": content}],
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            )
        except anthropic.RateLimitError as e:
            raise RateLimited(str(e)) from e
        except (anthropic.APITimeoutError, anthropic.APIConnectionError, anthropic.InternalServerError) as e:
            raise LLMUncertain(str(e)) from e  # may have been processed and billed: counted at the reservation
        except anthropic.APIStatusError as e:
            raise LLMError(str(e)) from e
        if r.stop_reason == "refusal":
            raise LLMError("refusal")
        text = "".join(b.text for b in r.content if b.type == "text")
        tin, tout = r.usage.input_tokens, r.usage.output_tokens
        meta = {"id": getattr(r, "id", None), "model": getattr(r, "model", None), "stop_reason": r.stop_reason}
        return LLMResponse(text=text, provider=self.provider, model=self.model, input_tokens=tin,
                           output_tokens=tout, cost_usd=cost(self.model, False, tin, tout), meta=meta)
