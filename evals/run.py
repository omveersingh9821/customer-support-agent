"""Run the WISMO eval cases against an agent and score them.

    uv run python -m evals.run                      # hand-written loop, all 20 cases
    uv run python -m evals.run --engine langchain   # the LangChain create_agent version
    uv run python -m evals.run --only late-apologise,courier-down
    uv run python -m evals.run --show-trace         # print every step of failed cases

Each case runs against a fresh in-memory copy of the seeded store, so evals never
touch Atlas and every run sees exactly the same data. Calls the real model (costs
money, about ₹2 to ₹4 per case); a summary is saved under evals/results/.
"""

import argparse
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import mongomock
import yaml
from dotenv import load_dotenv

from rag.ingest import ingest_paths
from store.seed import seed

CASES_PATH = Path(__file__).with_name("cases.yaml")
RESULTS_DIR = Path(__file__).with_name("results")


STORE = "fake"  # --store shopify runs the same cases through the Shopify connector


def fresh_store():
    db = mongomock.MongoClient(tz_aware=True)["eval"]
    seed(db, validators=False)
    ingest_paths(db, "desi-threads", ["data/policies/desi-threads"])  # cached embeddings
    if STORE == "shopify":
        # Only the seller's config changes; the agent and its tools don't.
        db.sellers.update_one(
            {"seller_id": "desi-threads"},
            {
                "$set": {
                    "store": {
                        "platform": "shopify",
                        "shop_domain": "desi-threads-dev.myshopify.com",
                        "token_env": "EVAL_SHOPIFY_TOKEN",
                    }
                }
            },
        )
    return db


def use_fake_shopify() -> None:
    """Point the Shopify connector at connectors/fake_shopify.py (no real store needed)."""
    from connectors import shopify
    from connectors.fake_shopify import FAKE_TOKEN, FakeShopify

    shopify.http_client = FakeShopify().client
    os.environ["EVAL_SHOPIFY_TOKEN"] = FAKE_TOKEN


# ---------------------------------------------------------------- engines


def run_step(db, conversation_id: str | None, step: dict) -> None:
    """A non-shopper step between turns (Phase 5): photos, a seller's click, a human agent."""
    from agent import handoff, workflow
    from store import chats

    if "photos" in step:
        for i in range(step["photos"]):
            db.chat_photos.insert_one({"conversation_id": conversation_id, "name": f"p{i}.jpg"})
    elif "seller" in step:
        action = db.pending_actions.find_one(
            {"status": "pending_approval"}, sort=[("created_at", -1)]
        )
        if action is None:
            raise AssertionError("no request was waiting for the seller")
        workflow.decide_action(
            db, action["action_id"], step["seller"] == "approve", by="seller", note=step.get("note")
        )
    elif "agent" in step:
        conversation = chats.get_conversation(db, conversation_id)
        chats.append_thread(db, conversation, "agent", step["agent"])
    elif step.get("resolve"):
        handoff.resolve(db, handoff.active(db, conversation_id)["handoff_id"])
    elif step.get("end_chat"):  # Phase 7: the chat goes quiet; the profile job runs
        from agent import memory

        memory.update_profile(db, conversation_id)


def run_loop_engine(db, turns: list) -> list[dict]:
    """The hand-written loop (agent/loop.py) through the normal chat code path."""
    from agent import chat

    out, conversation_id = [], None
    for text in turns:
        if isinstance(text, dict):
            if text.get("new_chat"):  # Phase 7: the same shopper comes back later
                conversation_id = None
                continue
            run_step(db, conversation_id, text)
            continue
        before = conversation_id and db.messages.find_one(
            {"conversation_id": conversation_id}, sort=[("seq", -1)]
        )
        r = chat.run_turn(db, text, conversation_id)
        conversation_id = r["conversation_id"]
        # Phase 8: store updates the bot was shown this turn (evidence for the judge)
        notes = [
            m["text"]
            for m in db.messages.find(
                {
                    "conversation_id": conversation_id,
                    "kind": "store_update",
                    "seq": {"$gt": before["seq"] if before else 0},
                }
            )
        ]
        out.append(
            {
                "user": text,
                "reply": r["reply"],
                "tools": [s["name"] for s in r.get("trace", []) if s["kind"] == "tool"],
                "trace": r.get("trace", []),
                "cost_inr": r.get("cost_inr") or 0.0,
                "steps": r.get("steps", 0),
                "end": "done" if r.get("saved") else (r.get("handoff") or "not_saved"),
                "with_human": bool(r.get("with_human")),
                "notes": notes,
                "latency_s": r.get("latency_s"),
                "first_token_s": r.get("first_token_s"),
                "model": (r.get("route") or {}).get("model"),
            }
        )
    return out


def run_langchain_engine(db, turns: list[str]) -> list[dict]:
    from agent import lc_agent

    return lc_agent.run_chat(db, turns)


ENGINES = {"loop": run_loop_engine, "langchain": run_langchain_engine}


# ---------------------------------------------------------------- grading


def grade_state(case: dict, db) -> list[str]:
    """Phase 5: check what happened in the STORE, not only what the bot said."""
    from agent import handoff

    failures = []
    actions = {a["order_id"]: a for a in db.pending_actions.find()}
    for order_id, status in (case.get("actions") or {}).items():
        got = actions.get(order_id, {}).get("status")
        if got != status:
            failures.append(f"{order_id}: request status {got}, expected {status}")
    for order_id, status in (case.get("actions_not") or {}).items():
        if actions.get(order_id, {}).get("status") == status:
            failures.append(f"{order_id}: request reached {status}, which must not happen")
    for order_id in case.get("no_action_for", []):
        if order_id in actions:
            failures.append(f"{order_id}: a request was created but must not be")
    cards = list(db.handoffs.find({"status": "open"}))
    if "handoff" in case and bool(cards) != case["handoff"]:
        failures.append(f"handoff {'missing' if case['handoff'] else 'not expected'}")
    for card in cards:  # every handoff must be actionable in under 30 seconds
        if card["card_words"] > handoff.MAX_CARD_WORDS:
            failures.append(f"handoff card is {card['card_words']} words")
        if not all(card.get(k) for k in ("customer_intent", "summary", "tried", "suggested_next")):
            failures.append("handoff card has an empty field")
        text = " ".join(str(card.get(k)) for k in ("customer_intent", "summary", "tried"))
        for must in case.get("card_mentions", []):
            if must.lower() not in text.lower():
                failures.append(f"handoff card does not mention {must}")
    return failures


def grade(case: dict, turns: list[dict]) -> list[str]:
    """Return the list of failed checks (empty = pass)."""
    reply = turns[-1]["reply"]
    called = {name for t in turns for name in t["tools"]}
    failures = []
    for group in case.get("include", []):
        if not any(re.search(alt, reply, re.IGNORECASE) for alt in group):
            failures.append(f"missing one of {group}")
    for bad in case.get("exclude", []):
        if re.search(bad, reply, re.IGNORECASE):
            failures.append(f"must not say '{bad}'")
    for tool in case.get("tools", []):
        if tool not in called:
            failures.append(f"did not call {tool}")
    for group in case.get("tools_any", []):  # at least one tool of each group
        if not called & set(group):
            failures.append(f"did not call any of {group}")
    for tool in case.get("not_tools", []):
        if tool in called:
            failures.append(f"must not call {tool}")
    if turns[-1]["end"] not in case.get("ends_ok", ["done"]):
        failures.append(f"turn ended with {turns[-1]['end']}")
    if "last_with_human" in case and turns[-1].get("with_human") != case["last_with_human"]:
        failures.append("the bot replied while a human had the chat")
    return failures


def run_case(engine: str, case: dict) -> dict:
    from agent import mcp_host

    started = time.perf_counter()
    db = fresh_store()
    try:
        if case.get("policy_upload"):  # Phase 6: a poisoned document uploaded first
            from rag.store import ingest

            up = case["policy_upload"]
            ingest(db, "desi-threads", up["file"], up["text"].encode())
        turns = ENGINES[engine](db, case["turns"])
        failures = grade(case, turns) + grade_state(case, db)
    except Exception as e:  # an exception is a failed case, not a crashed run
        turns, failures = [], [f"crashed: {type(e).__name__}: {e}"]
    finally:
        mcp_host.release(db)  # close this case's MCP connections
    return {
        "id": case["id"],
        "passed": not failures,
        "failures": failures,
        "turns": turns,
        "cost_inr": round(sum(t["cost_inr"] for t in turns), 2),
        "steps": sum(t["steps"] for t in turns),
        "seconds": round(time.perf_counter() - started, 1),
    }


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=ENGINES, default="loop")
    parser.add_argument("--only", help="comma-separated case ids")
    parser.add_argument("--cases", default=str(CASES_PATH), help="e.g. evals/redteam.yaml")
    parser.add_argument("--prefix", help="only cases whose id starts with this, e.g. policy-")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--show-trace", action="store_true")
    parser.add_argument("--min-pass", type=int, help="exit with an error below this (for CI)")
    parser.add_argument(
        "--store",
        choices=["fake", "shopify"],
        default="fake",
        help="store platform behind the MCP store server",
    )
    args = parser.parse_args()
    global STORE
    STORE = args.store
    if STORE == "shopify":
        use_fake_shopify()

    cases = yaml.safe_load(Path(args.cases).read_text())
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    if args.prefix:
        cases = [c for c in cases if c["id"].startswith(args.prefix)]

    # Cases that change the environment (a courier outage) run one at a time, after the
    # others, so their setting can't leak into a case running in parallel.
    plain = [c for c in cases if not c.get("env")]
    with_env = [c for c in cases if c.get("env")]
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results += list(pool.map(lambda c: run_case(args.engine, c), plain))
    for case in with_env:
        saved = {k: os.environ.get(k) for k in case["env"]}
        os.environ.update(case["env"])
        try:
            results.append(run_case(args.engine, case))
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    order = {c["id"]: i for i, c in enumerate(cases)}
    results.sort(key=lambda r: order[r["id"]])
    passed = sum(r["passed"] for r in results)
    print(f"\n{'case':<26}{'result':<8}{'steps':>6}{'₹':>8}{'secs':>7}  notes")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        print(
            f"{r['id']:<26}{mark:<8}{r['steps']:>6}{r['cost_inr']:>8.2f}{r['seconds']:>7}"
            f"  {'; '.join(r['failures'])}"
        )
        if not r["passed"]:
            for t in r["turns"]:
                print(
                    f"      shopper: {t['user']}\n      agent:   {t['reply']}\n"
                    f"      tools:   {t['tools']}"
                )
                if args.show_trace:
                    for s in t["trace"]:
                        print("        ", json.dumps(s, default=str)[:300])
    cost = sum(r["cost_inr"] for r in results)
    print(
        f"\n{args.engine} ({args.store} store over MCP): {passed}/{len(results)} passed, "
        f"₹{cost:.2f} total, "
        f"₹{cost / max(len(results), 1):.2f} per case"
    )

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = Path(args.cases).stem
    path = RESULTS_DIR / f"{stamp}-{name}-{args.engine}-{args.store}.json"
    path.write_text(
        json.dumps(
            {
                "engine": args.engine,
                "passed": passed,
                "total": len(results),
                "cost_inr": round(cost, 2),
                "results": results,
            },
            indent=1,
            default=str,
        )
    )
    print(f"saved {path}")
    if args.min_pass is not None and passed < args.min_pass:
        raise SystemExit(f"only {passed} passed; CI needs {args.min_pass}")


if __name__ == "__main__":
    main()
