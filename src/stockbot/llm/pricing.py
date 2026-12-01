"""Model ids and prices (USD per 1M tokens: input, output).

Default ids are provisional (spike 2026-11-27 could not measure without keys) and can be
overridden in .env (STOCKBOT_*_MODEL) without code changes.

Every model the bot may call has a LIST price here, free-tier ones included: a free-tier provider costs 0 only
while the user verified its key as free (CostConfig.free_verified); otherwise it is reserved and recorded at this
list price (cost control, plan §9.1). A model missing here cannot be priced, so the cost guard blocks it.
Bump PRICE_VERSION whenever a price changes (it is stored on every ledger row).
"""
from __future__ import annotations

PRICE_VERSION = "2026-12-01"

DEFAULT_MODELS = {
    "gemini": "gemini-2.5-flash",
    "gemini_lite": "gemini-2.5-flash-lite",
    "groq": "llama-3.3-70b-versatile",
    "groq_alt": "qwen/qwen3-32b",
    "groq_vision": "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai": "gpt-5-mini",
    "anthropic": "claude-opus-5-5",
}

FREE_PROVIDERS = {"gemini", "gemini_lite", "groq", "groq_alt", "groq_vision"}
VISION_PROVIDERS = {"gemini", "gemini_lite", "groq_vision", "openai", "anthropic"}

MODEL_PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "gpt-5-mini": (0.25, 2.00),
    # free-tier models at their paid list price (used while the free status is not verified)
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "qwen/qwen3-32b": (0.29, 0.59),
    "meta-llama/llama-4-scout-17b-16e-instruct": (0.11, 0.34),
}

# conservative input-size estimate for a reservation: one token per character (Korean text can come close to it;
# English is far below), plus a flat allowance per attached image
TOKENS_PER_CHAR = 1.0
IMAGE_TOKENS = 2000


def list_price(model: str) -> tuple[float, float] | None:
    """The model's list price, or None when it is not known (the cost guard then blocks the call)."""
    return MODEL_PRICES.get(model)


def family(provider: str) -> str:
    """'gemini_lite' -> 'gemini', 'groq_alt' -> 'groq': free status is verified per provider account (key)."""
    return provider.split("_")[0]


def price_of(model: str, free: bool) -> tuple[float, float]:
    return (0.0, 0.0) if free else MODEL_PRICES.get(model, (1.0, 5.0))


def cost(model: str, free: bool, tokens_in: int, tokens_out: int) -> float:
    """What a provider client reports (informational). The cost ledger prices calls itself (budget.py)."""
    pi, po = price_of(model, free)
    return (tokens_in * pi + tokens_out * po) / 1_000_000
