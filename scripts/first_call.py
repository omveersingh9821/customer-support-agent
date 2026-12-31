"""Phase 0: your first Claude API call.

Sends one customer question, then prints the answer, why the model stopped,
the token usage, the cost in USD and rupees, and the latency.

  uv run python -m scripts.first_call
  uv run python -m scripts.first_call "Is COD available? What is the fee?"
  uv run python -m scripts.first_call --runs 5 --effort low   # see how answers vary

Notice: the model has NO access to the store or the seller's policies yet, so a
good answer here is "I can't see that, please share..." and a bad one is a guess.
Phases 2 and 3 fix that with tools and RAG.
"""

import argparse
import os
import sys
import time

import anthropic
from dotenv import load_dotenv

from agent.pricing import estimate_cost_usd

SYSTEM_PROMPT = (
    "You are the customer support assistant for Desi Threads, an Indian online clothing store. "
    "Reply in the customer's language: English, Hindi or Hinglish. Keep replies under 80 words. "
    "You cannot see orders, tracking or store policies yet. If answering needs any of those, "
    "say so plainly and tell the customer what you would need. Never invent order details, "
    "dates, fees or policies."
)

# Server-side refusal fallbacks are supported on these models (see the claude-api skill).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"}


def ask(client: anthropic.Anthropic, model: str, effort: str, question: str):
    extra = {}
    if model in FALLBACK_MODELS:
        # If a safety classifier declines, the API retries on a fallback model in the same call.
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    start = time.perf_counter()
    # with_raw_response gives us the HTTP headers too. Direct to Anthropic you get a request-id
    # (quote it to support); through a LiteLLM gateway you get the gateway's call id instead.
    raw = client.beta.messages.with_raw_response.create(
        model=model,
        max_tokens=16000,  # a ceiling, not a target: you pay only for tokens generated
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": question}],
        output_config={"effort": effort},  # low | medium | high | xhigh | max
        **extra,
    )
    response = raw.parse()
    return (
        response,
        raw.headers.get("request-id") or raw.headers.get("x-litellm-call-id"),
        time.perf_counter() - start,
    )


def print_result(
    response, request_id: str | None, latency_s: float, usd_to_inr: float, model: str
) -> float | None:
    if response.stop_reason == "refusal":
        print("Model declined:", getattr(response.stop_details, "category", None))
    text = "".join(block.text for block in response.content if block.type == "text")
    usd = estimate_cost_usd(response.usage, response.model, model)
    print(f"\nAnswer:\n{text}\n")
    print(
        f"model={response.model}  stop_reason={response.stop_reason}  "
        f"latency={latency_s:.2f}s  request_id={request_id}"
    )
    print(
        f"tokens: input={response.usage.input_tokens} output={response.usage.output_tokens} "
        f"(output includes hidden thinking tokens)"
    )
    if usd is None:
        print(f"cost: unknown (no price for {response.model!r}; add it to agent/pricing.py)")
    else:
        print(f"cost: ${usd:.6f}  =  ₹{usd * usd_to_inr:.4f}")
    return usd


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "question", nargs="?", default="Mera order kab aayega? Order ID ORD-1012 hai."
    )
    parser.add_argument(
        "--effort", default="low", choices=["low", "medium", "high", "xhigh", "max"]
    )
    parser.add_argument("--runs", type=int, default=1)
    args = parser.parse_args()

    model = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
    usd_to_inr = float(os.getenv("USD_TO_INR", "85"))
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment / .env

    print(f"Question: {args.question}")
    total_usd = 0.0
    for run in range(1, args.runs + 1):
        if args.runs > 1:
            print(f"\n--- run {run} of {args.runs} ---")
        try:
            response, request_id, latency = ask(client, model, args.effort, args.question)
        except anthropic.AuthenticationError:
            print("Authentication failed: set ANTHROPIC_API_KEY in .env (see .env.example).")
            return 1
        except anthropic.RateLimitError:
            print("Rate limited even after the SDK's automatic retries. Wait and try again.")
            return 1
        except anthropic.APIStatusError as e:
            print(f"API error {e.status_code}: {e.message}")
            return 1
        except anthropic.APIConnectionError:
            print("Network error: could not reach the API.")
            return 1
        usd = print_result(response, request_id, latency, usd_to_inr, model)
        total_usd += usd or 0.0

    if args.runs > 1:
        print(f"\nTotal for {args.runs} runs: ${total_usd:.6f} = ₹{total_usd * usd_to_inr:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
