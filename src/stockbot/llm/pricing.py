"""Model ids, prices (USD per 1M tokens: input, output) and the worst-case bounds the cost guard reserves.

Default ids can be overridden in .env (STOCKBOT_*_MODEL) without code changes.

PRICES come from the providers' official pages, read 2026-12-01 (PRICE_VERSION; bump it on any change, it is stored
on every ledger row):
- Google: https://aistudio.google.com/docs/pricing — output includes thinking tokens. "Effective December 1, 2026,
  all API requests to gemini-2.5-flash will automatically route to Gemini 3.5 Flash-Lite ... and be billed at
  Gemini 3.5 Flash-Lite rates" (MODEL_ROUTES).
- OpenAI: https://developers.openai.com/api/docs/pricing
- Anthropic: https://platform.claude.com/docs/en/about-claude/pricing — Haiku 5.5 has a >100k-token tier; the higher
  rate is used (never under-counts).
- Groq: never called at a cost (output not proven bounded), so no Groq price is needed; Groq runs only as verified
  free (cost 0). The old models were shut down (llama-3.3-70b-versatile 2026-08-16, qwen/qwen3-32b and
  llama-4-scout 2026-07-17; https://console.groq.com/docs/deprecations) and were replaced in C41.
A model without a price is never called at a cost.

BOUNDS (why a reservation is a worst case, not a guess):
- Input: byte-level BPE tokenizers (OpenAI, Anthropic, Llama, Qwen) and SentencePiece with byte fallback (Gemini)
  never make a token from less than one byte, so tokens <= UTF-8 bytes of the text, plus MESSAGE_OVERHEAD for the
  chat format (system + user turns).
- Image: the largest of the published image-token formulas (OpenAI tiles 85 + 170 per 512 px tile = w*h/1542 + 85;
  OpenAI patches up to 1.62 x w*h/1024; Anthropic w*h/750; Gemini 258 per 768 px tile = w*h/2286) is below
  w*h/256 + 1000. An image whose size cannot be read is not priced (blocked).
- Output: max_tokens, but only where the request parameter is a hard cap on everything billed as output:
  OpenAI max_completion_tokens (includes reasoning tokens) and Anthropic max_tokens (no extended thinking is
  requested). Gemini thinking and other providers are not proven to stay under max_tokens, so they are never
  called at a cost (only as verified free).
"""
from __future__ import annotations

import hashlib
import math
import struct

PRICE_VERSION = "2026-12-01-official"

DEFAULT_MODELS = {
    # C45 (2026-12-02): gemini-2.5-flash and -flash-lite answer 404 on the API (still listed, no longer served);
    # these answered with the owner's free key on that day
    "gemini": "gemini-3.5-flash",
    "gemini_lite": "gemini-3.5-flash-lite",
    # C41 (2026-12-02): the former Groq models were shut down; these are Groq production models with no shutdown
    # announced (console.groq.com/docs/models, /docs/deprecations)
    "groq": "openai/gpt-oss-120b",
    "groq_alt": "openai/gpt-oss-20b",
    # shut down 2026-07-17 and OUT of every default chain (C41): Groq's only vision model left is a preview, which
    # Groq does not recommend for production; images stay with Gemini. Only used if a seat override names it.
    "groq_vision": "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai": "gpt-5-mini",
    "anthropic": "claude-opus-5-5",
}

FREE_PROVIDERS = {"gemini", "gemini_lite", "groq", "groq_alt", "groq_vision"}
VISION_PROVIDERS = {"gemini", "gemini_lite", "groq_vision", "openai", "anthropic"}

MODEL_PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.50, 2.50),          # the >100k-token tier (the lower tier is 0.10 / 0.50)
    "gpt-5-mini": (0.25, 2.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
}
# requests to the key are served (and billed) as the value
MODEL_ROUTES: dict[str, str] = {"gemini-2.5-flash": "gemini-3.5-flash-lite"}
# providers whose request parameter is a hard cap on every billed output token (see BOUNDS above)
BOUNDED_OUTPUT_PROVIDERS = {"openai", "anthropic"}

MESSAGE_OVERHEAD = 64
IMAGE_FLAT = 1000
IMAGE_PIXELS_PER_TOKEN = 256


def billed_model(model: str) -> str:
    return MODEL_ROUTES.get(model, model)


def list_price(model: str) -> tuple[float, float] | None:
    """The price the model is billed at (after a provider-side route), or None when unknown."""
    return MODEL_PRICES.get(billed_model(model))


def family(provider: str) -> str:
    """'gemini_lite' -> 'gemini', 'groq_alt' -> 'groq': free status is verified per provider account (key)."""
    return provider.split("_")[0]


def key_id(api_key: str | None) -> str | None:
    """A non-reversible id of an API key (first 16 hex of SHA-256): a free verification belongs to one key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16] if api_key else None


def input_token_bound(system: str, user: str) -> int:
    return len(system.encode("utf-8")) + len(user.encode("utf-8")) + MESSAGE_OVERHEAD


def image_token_bound(png: bytes) -> int | None:
    """Worst-case image tokens from the PNG's own size, or None when the size cannot be read."""
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", png[16:24])
    if w <= 0 or h <= 0:
        return None
    return math.ceil(w * h / IMAGE_PIXELS_PER_TOKEN) + IMAGE_FLAT


def price_of(model: str, free: bool) -> tuple[float, float]:
    return (0.0, 0.0) if free else MODEL_PRICES.get(billed_model(model), (1.0, 5.0))


def cost(model: str, free: bool, tokens_in: int, tokens_out: int) -> float:
    """What a provider client reports (informational). The cost ledger prices calls itself (budget.py)."""
    pi, po = price_of(model, free)
    return (tokens_in * pi + tokens_out * po) / 1_000_000
