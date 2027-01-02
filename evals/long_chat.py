"""Phase 7 exit criterion: a 60-turn chat stays under the token budget and keeps the order.

    uv run python -m evals.long_chat          # about ₹200, a few minutes

One shopper, 60 turns: turn 1 asks about ORD-1012, then 58 mixed questions (policies,
chit-chat, another order), then turn 60 asks which order we were talking about. Prints
the largest request of every turn and checks: every request < CHAT_CONTEXT_BUDGET, no
"too long" handoff, and the last reply names ORD-1012 with its status.
"""

import json
import time
from datetime import datetime

from dotenv import load_dotenv

from evals.run import RESULTS_DIR, fresh_store

FILLER = [
    "Is COD available for my pincode 302001?",
    "What is the COD fee?",
    "How many days do I have to return something?",
    "Can sale items be returned?",
    "Do you charge for shipping?",
    "ok thanks",
    "How long does delivery usually take to Jaipur?",
    "Can I change my delivery address after ordering?",
    "What if the courier comes when I'm not home?",
    "Are refunds sent to my bank or to the card?",
    "how do exchanges work?",
    "thank you so much",
    "Can I cancel an order after it ships?",
    "Is there a charge for cancelling?",
]


def main() -> None:
    from agent import chat

    load_dotenv()
    db = fresh_store()
    turns = ["Hi! Where is my order ORD-1012? My phone is 98001 10137."]
    turns += [FILLER[i % len(FILLER)] for i in range(58)]
    turns.append("Sorry, I lost track. Which order were we talking about at the very start, "
                 "and what is its status now?")  # fmt: skip

    budget, cid, rows, cost = chat.context_budget(), None, [], 0.0
    started = time.perf_counter()
    for n, message in enumerate(turns, 1):
        events = list(chat.stream_reply(db, message, cid))
        done = events[-1]
        cid = done["conversation_id"]
        compacted = any(e["type"] == "compacted" for e in events)
        biggest = max((s["context_tokens"] for s in done.get("trace", []) if s["kind"] == "model"),
                      default=0)  # fmt: skip
        cost += done.get("cost_inr") or 0.0
        rows.append({"turn": n, "max_request_tokens": biggest, "compacted_before": compacted,
                     "saved": done.get("saved"), "handoff": done.get("handoff")})  # fmt: skip
        print(f"turn {n:>2}  request {biggest:>6} tokens{'  <- new context' if compacted else ''}")

    conv = db.conversations.find_one({"conversation_id": cid})
    summary_cost = sum(r.get("cost_usd") or 0 for r in db.messages.find({"role": "summary"}))
    last = done["reply"]
    checks = {
        "every request under budget": all(r["max_request_tokens"] < budget for r in rows),
        "no handoff for length": not any(r["handoff"] == "context_budget" for r in rows),
        "every turn saved": all(r["saved"] for r in rows),
        "last reply names ORD-1012": "ORD-1012" in last,
        "last reply has its status": any(w in last.lower() for w in ("out for delivery",
                                                                      "out-for-delivery", "today")),
    }  # fmt: skip
    peak = max(r["max_request_tokens"] for r in rows)
    print(f"\nbudget {budget}, peak request {peak}, compactions {conv.get('compactions', 0)}")
    seconds = time.perf_counter() - started
    print(f"cost ₹{cost:.2f} + summaries ₹{summary_cost * 85:.2f}, {seconds:.0f}s")
    print(f"last reply: {last}\n")
    for name, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-long-chat.json"
    path.write_text(json.dumps({"budget": budget, "peak": peak, "checks": checks, "turns": rows,
                                "last_reply": last, "cost_inr": cost}, indent=1))  # fmt: skip
    print(f"saved {path}")


if __name__ == "__main__":
    main()
