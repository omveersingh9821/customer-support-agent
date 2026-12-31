"""One place that calls Claude. Used by the CLI script and the test console UI.

Returns a plain AskResult (answer, tokens, cost, latency, ids) so callers never
deal with SDK response objects. Errors are raised as LLMError with a message
that is safe to show a user.
"""

import os
import time
from dataclasses import asdict, dataclass
from functools import lru_cache

import anthropic

from agent.pricing import estimate_cost_usd

SYSTEM_PROMPT = (
    "You are the customer support assistant for Desi Threads, an Indian online clothing store. "
    "Reply in the customer's language: English, Hindi or Hinglish. Keep replies under 80 words. "
    "You cannot see orders, tracking or store policies yet. If answering needs any of those, "
    "say so plainly and tell the customer what you would need. Never invent order details, "
    "dates, fees or policies."
)

EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Server-side refusal fallbacks are supported on these models (see the claude-api skill).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"}


class LLMError(Exception):
    """A failure with a message that is safe to show in the UI or terminal."""


@dataclass
class AskResult:
    answer: str
    model: str
    effort: str
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    cost_inr: float | None
    latency_s: float
    request_id: str | None

    def to_dict(self) -> dict:
        return asdict(self)


def configured_model() -> str:
    return os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")


def usd_to_inr() -> float:
    return float(os.getenv("USD_TO_INR", "85"))


@lru_cache(maxsize=1)
def get_client() -> anthropic.Anthropic:
    # Reads ANTHROPIC_API_KEY and ANTHROPIC_BASE_URL (LiteLLM gateway) from the environment.
    return anthropic.Anthropic()


def ask(question: str, effort: str = "low", model: str | None = None) -> AskResult:
    if effort not in EFFORTS:
        raise LLMError(f"effort must be one of {', '.join(EFFORTS)}")
    model = model or configured_model()
    extra = {}
    if model in FALLBACK_MODELS:
        # If a safety classifier declines, the API retries on a fallback model in the same call.
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

    start = time.perf_counter()
    try:
        # with_raw_response gives us the HTTP headers too. Direct to Anthropic you get a
        # request-id (quote it to support); through LiteLLM you get the gateway's call id.
        raw = get_client().beta.messages.with_raw_response.create(
            model=model,
            max_tokens=16000,  # a ceiling, not a target: you pay only for tokens generated
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": question}],
            output_config={"effort": effort},
            **extra,
        )
    except anthropic.AuthenticationError as e:
        raise LLMError("Authentication failed: check ANTHROPIC_API_KEY in .env") from e
    except anthropic.RateLimitError as e:
        raise LLMError("Rate limited even after automatic retries; wait and try again") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise LLMError("Network error: could not reach the API or gateway") from e
    latency = time.perf_counter() - start

    response = raw.parse()
    answer = "".join(block.text for block in response.content if block.type == "text")
    if response.stop_reason == "refusal":
        category = getattr(response.stop_details, "category", None)
        answer = answer or f"(The model declined to answer: {category})"
    usd = estimate_cost_usd(response.usage, response.model, model)
    return AskResult(
        answer=answer,
        model=response.model,
        effort=effort,
        stop_reason=response.stop_reason,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        cost_usd=usd,
        cost_inr=None if usd is None else usd * usd_to_inr(),
        latency_s=round(latency, 2),
        request_id=raw.headers.get("request-id") or raw.headers.get("x-litellm-call-id"),
    )
