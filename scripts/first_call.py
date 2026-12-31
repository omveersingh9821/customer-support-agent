"""Phase 0: your first Claude API call.

Sends one customer question, then prints the answer, why the model stopped,
the token usage, the cost in USD and rupees, and the latency.

  uv run python -m scripts.first_call
  uv run python -m scripts.first_call "Is COD available? What is the fee?"
  uv run python -m scripts.first_call --runs 5 --effort low   # see how answers vary

Notice: the model has NO access to the store or the seller's policies yet, so a
good answer here is "I can't see that, please share..." and a bad one is a guess.
Phases 2 and 3 fix that with tools and RAG. The call itself lives in agent/llm.py.
"""

import argparse
import sys

from dotenv import load_dotenv

from agent.llm import EFFORTS, LLMError, ask, usd_to_inr


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "question", nargs="?", default="Mera order kab aayega? Order ID ORD-1012 hai."
    )
    parser.add_argument("--effort", default="low", choices=EFFORTS)
    parser.add_argument("--runs", type=int, default=1)
    args = parser.parse_args()

    print(f"Question: {args.question}")
    total_usd = 0.0
    for run in range(1, args.runs + 1):
        if args.runs > 1:
            print(f"\n--- run {run} of {args.runs} ---")
        try:
            r = ask(args.question, args.effort)
        except LLMError as e:
            print(e)
            return 1
        print(f"\nAnswer:\n{r.answer}\n")
        print(
            f"model={r.model}  stop_reason={r.stop_reason}  "
            f"latency={r.latency_s:.2f}s  request_id={r.request_id}"
        )
        print(
            f"tokens: input={r.input_tokens} output={r.output_tokens} "
            "(output includes hidden thinking tokens)"
        )
        if r.cost_usd is None:
            print(f"cost: unknown (no price for {r.model!r}; add it to agent/pricing.py)")
        else:
            print(f"cost: ${r.cost_usd:.6f}  =  ₹{r.cost_inr:.4f}")
            total_usd += r.cost_usd

    if args.runs > 1:
        print(f"\nTotal for {args.runs} runs: ${total_usd:.6f} = ₹{total_usd * usd_to_inr():.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
