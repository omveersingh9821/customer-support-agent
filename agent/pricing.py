"""Token pricing and cost math.

Prices are US dollars per 1 million tokens (Anthropic first-party API, as of
Nov 2026). Check https://platform.claude.com/docs/en/about-claude/pricing
before trusting these for billing; they change.

Things worth knowing:
- Thinking tokens are billed as output tokens and are already inside
  usage.output_tokens, even when the thinking text is hidden from you.
- Cache reads are much cheaper than fresh input; cache writes cost a bit more
  (1.25x input for the default 5-minute cache). Phase 1 uses this.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write: float  # 5-minute cache write


def _price(input_: float, output: float, cache_read: float) -> Price:
    return Price(input_, output, cache_read, round(input_ * 1.25, 4))


PRICES: dict[str, Price] = {
    "claude-opus-5-5": _price(4.00, 20.00, 0.20),
    "claude-sonnet-5-5": _price(2.00, 10.00, 0.10),
    "claude-haiku-5-5": _price(0.10, 0.50, 0.01),  # prompts up to 100K tokens
    "claude-fable-5-2": _price(8.00, 40.00, 0.20),
    # Phase 9: other providers through the LiteLLM gateway (its /v1/model/info, Jan 2027).
    # They cache automatically; there is no cache-write surcharge.
    "gpt-5.5": Price(5.00, 30.00, 0.50, 5.00),
    "gpt-5.4-mini": Price(0.75, 4.50, 0.075, 0.75),
    "gpt-5.4-nano": Price(0.20, 1.25, 0.02, 0.20),
    "gemini/gemini-3.5-flash": Price(1.50, 9.00, 0.15, 1.50),
    "gemini/gemini-3.5-flash-lite": Price(0.30, 2.50, 0.03, 0.30),
    "sarvam-105b": Price(0.04, 0.17, 0.013, 0.04),
}


def cost_usd(model: str, usage) -> float:
    """Cost of one API response in USD, from its `usage` object."""
    price = PRICES.get(model)
    if price is None:
        raise KeyError(f"No price for {model!r}; add it to agent/pricing.py")
    per_token = 1 / 1_000_000
    return per_token * (
        (usage.input_tokens or 0) * price.input
        + (usage.output_tokens or 0) * price.output
        + (getattr(usage, "cache_read_input_tokens", 0) or 0) * price.cache_read
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * price.cache_write
    )


def estimate_cost_usd(usage, *models: str) -> float | None:
    """Cost using the first model name we have a price for, or None if none match.

    Through a LiteLLM gateway the model name can be an alias (e.g. "support-opus"), so
    callers pass both the name the response reports and the name they configured.
    """
    for model in models:
        if model in PRICES:
            return cost_usd(model, usage)
    return None
