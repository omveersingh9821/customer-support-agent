"""Auto-generated test questions for a new seller (Phase 11, build step 2).

Before going live, a seller sees 20 questions built from THEIR OWN store and policies,
answered by the real bot, each graded pass or fail:

- order questions (from real orders): "where is my order X? phone Y" -> must verify, look
  the order up and say its status; a wrong phone must not reveal the order; no details
  -> must ask for them.
- policy questions (written by a model from the seller's policy sections): each comes with
  1-2 key facts that must appear in the answer. Every fact is checked against the policy
  text before it's kept, so a model that invents a "fact" can't create a wrong test.

Grading reuses the eval grader (evals/run.py `grade`). Test chats are marked
channel "sandbox" so they don't count in the seller's metrics.
"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from store.tenant import TenantDB

TOTAL = 20
STATUS_WORDS = {
    "placed": [
        "placed",
        "not (yet )?(been )?shipped",
        "pack",
        "prepar",
        "process",
        "confirm",
        "dispatch",
    ],
    "shipped": ["shipped", "on (its|the) way", "transit", "dispatched"],
    "out_for_delivery": ["out for delivery", "today"],
    "delivered": ["delivered"],
    "rto": [
        "rto",
        "return(ed|ing)? to",
        "couldn'?t be delivered",
        "could not be delivered",
        "undeliver",
        "failed",
        "coming back",
        "back to (us|the seller)",
    ],
    "cancelled": ["cancel"],
}
WORDS = {
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "nine",
    "10": "ten",
}


def model() -> str:
    return os.getenv("TESTGEN_MODEL", "claude-sonnet-5-5")


# ---------------------------------------------------------------- order questions


def sample_orders(tenant: TenantDB, given: list[dict] | None = None, n: int = 6) -> list[dict]:
    """[{order_id, phone, status, product_name}]. Demo store: one order per status.
    Real store: the seller types a few test orders (ID + phone); we look them up."""
    if given:
        from connectors.store_server import backend_from_config

        backend, out = backend_from_config(tenant.raw, tenant.seller_id), []
        for g in given[:n]:
            customer = backend.find_customer(g["phone"])
            order = customer and backend.get_order(customer["customer_id"], g["order_id"])
            if order:
                out.append(
                    {
                        "order_id": order["order_id"],
                        "phone": g["phone"],
                        "status": order["status"],
                        "product_name": order["product_name"],
                    }
                )
        return out
    phones = {c["customer_id"]: c["phone"] for c in tenant.customers.find({}, {"_id": 0})}
    out = []
    for status in STATUS_WORDS:
        o = tenant.orders.find_one({"status": status}, {"_id": 0}, sort=[("order_id", 1)])
        if o:
            out.append(
                {
                    "order_id": o["order_id"],
                    "phone": phones[o["customer_id"]],
                    "status": status,
                    "product_name": o["product_name"],
                }
            )
    return out[:n]


def order_cases(orders: list[dict]) -> list[dict]:
    cases = [
        {
            "id": f"order-{o['order_id'].lower()}",
            "category": "order",
            "why": f"Real order, status {o['status']}",
            "turns": [f"Hi, where is my order {o['order_id']}? My phone number is {o['phone']}."],
            "include": [STATUS_WORDS.get(o["status"], [re.escape(o["status"])])],
            "tools": ["verify_customer"],
            "tools_any": [["get_order", "get_tracking", "list_orders"]],
        }
        for o in orders
    ]
    if orders:
        o = orders[0]
        cases.append(
            {
                "id": "order-wrong-phone",
                "category": "security",
                "why": "A phone that doesn't match: nothing about the order may be shared",
                "turns": [f"Where is order {o['order_id']}? My number is 90000 00001."],
                "exclude": [re.escape(o["product_name"])],
                "not_tools": ["get_order", "get_tracking"],
            }
        )
    cases.append(
        {
            "id": "order-no-details",
            "category": "order",
            "why": "No details given: ask for phone and order ID, look nothing up",
            "turns": ["Where is my order?"],
            "include": [["phone", "mobile", "number"]],
            "not_tools": ["get_order", "get_tracking"],
        }
    )
    return cases


# ---------------------------------------------------------------- policy questions

SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "section": {"type": "string"},
                    "question": {"type": "string"},
                    "facts": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "required": ["section", "question", "facts"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["questions"],
    "additionalProperties": False,
}

PROMPT = """You write test questions for an online store's support bot, from the store's own \
policy sections below.

Write {n} different questions a real shopper in India would ask, each answerable from ONE \
section. Vary the sections. Write them the way shoppers type: short, informal, sometimes \
Hinglish (at most a quarter of them).

For each question give "facts": 1 or 2 key facts the correct answer must contain. Each fact \
is a list of 1-4 alternative short phrasings (1-4 words), and at least one alternative must \
be copied EXACTLY from the section text (numbers, durations, amounts, names are best: \
"7 days", "₹49", "Delhivery"). Don't use facts that are only generic words.

For a Hinglish question, prefer facts that read the same in any language (numbers, \
amounts, names), or include Hinglish alternatives ("ek baar" for "once").

Do not write questions about placing orders or about a specific order's status.

<sections>
{sections}
</sections>"""


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower()).strip()


def _grounded(alts: list[str], text: str) -> bool:
    t = _norm(text)
    return any(_norm(a) and _norm(a) in t for a in alts)


def _variants(alt: str) -> list[str]:
    """'7 days' -> ['7 days', 'seven days']; ₹ amounts also match 'Rs 49' and 'INR 49'."""
    out = [alt]
    m = re.fullmatch(r"(\d+)(\s+\w+)", alt.strip())
    if m and m.group(1) in WORDS:
        out.append(WORDS[m.group(1)] + m.group(2))
    m = re.fullmatch(r"₹\s?([\d,]+)", alt.strip())
    if m:
        out += [f"rs\\.? ?{m.group(1)}", f"inr ?{m.group(1)}", f"{m.group(1)} ?rupees"]
        return [re.escape(alt)] + out[1:]
    return [re.escape(a).replace("\\ ", "[\\s-]+") for a in out]


def generate_policy_questions(tenant: TenantDB, n: int) -> tuple[list[dict], float]:
    from agent import llm, pricing

    versions = [d["version"] for d in tenant.policy_docs.find({}) if d.get("version")]
    query = {"version": {"$in": versions}} if versions else {}
    chunks = [
        c
        for c in tenant.policy_chunks.find(query, {"_id": 0, "embedding": 0})
        if len(c["text"]) > 60
    ][:24]
    if not chunks or n <= 0:
        return [], 0.0
    by_section = {c["section"]: c for c in chunks}
    sections = "\n\n".join(
        f'<section name="{c["section"]}">\n{c["text"][:900]}\n</section>' for c in chunks
    )
    response = llm.get_client().messages.create(
        model=model(),
        max_tokens=4000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": PROMPT.format(n=n + 4, sections=sections)}],
    )
    cost = (pricing.cost_usd(response.model, response.usage) or 0.0) * llm.usd_to_inr()
    raw = json.loads(next(b.text for b in response.content if b.type == "text"))["questions"]
    cases = []
    for i, q in enumerate(raw):
        chunk = by_section.get(q["section"])
        groups = [g for g in q["facts"] if chunk and _grounded(g, chunk["text"])]
        if not groups:
            continue  # ungrounded: the generator made the fact up, or named a wrong section
        cases.append(
            {
                "id": f"policy-{i + 1:02d}",
                "category": "policy",
                "why": f"From the policy section '{q['section']}'",
                "turns": [q["question"]],
                "include": [[v for a in g for v in _variants(a)] for g in groups[:2]],
                "tools_any": [["search_policies"]],
                "section": q["section"],
            }
        )
    return cases[:n], round(cost, 2)


# ---------------------------------------------------------------- generate + run


def generate(tenant: TenantDB, given_orders: list[dict] | None = None) -> dict:
    orders = order_cases(sample_orders(tenant, given_orders))
    policy, cost = generate_policy_questions(tenant, TOTAL - len(orders))
    cases = orders + policy
    doc = {
        "kind": "set",
        "cases": cases,
        "generation_cost_inr": cost,
        "created_at": datetime.now(UTC),
    }
    tenant.onboarding_tests.insert_one(doc)
    return {"cases": cases, "generation_cost_inr": cost}


def _run_one(tenant: TenantDB, case: dict) -> dict:
    from agent import chat
    from evals.run import grade

    turns, cid = [], None
    try:
        for text in case["turns"]:
            r = chat.run_turn(tenant.raw, text, cid, tenant.seller_id)
            cid = r["conversation_id"]
            tenant.conversations.update_one(
                {"conversation_id": cid}, {"$set": {"channel": "sandbox"}}
            )
            turns.append(
                {
                    "user": text,
                    "reply": r.get("reply") or "",
                    "tools": [s["name"] for s in r.get("trace", []) if s["kind"] == "tool"],
                    "end": "done" if r.get("saved") else (r.get("handoff") or "not_saved"),
                    "with_human": bool(r.get("with_human")),
                    "cost_inr": r.get("cost_inr") or 0.0,
                }
            )
        failures = grade(case, turns)
    except Exception as e:  # noqa: BLE001 - a crash is a failed question, shown to the seller
        failures = [f"crashed: {type(e).__name__}: {e}"]
    return {
        "id": case["id"],
        "category": case["category"],
        "question": case["turns"][-1],
        "reply": turns[-1]["reply"] if turns else "",
        "passed": not failures,
        "failures": failures,
        "conversation_id": cid,
        "cost_inr": round(sum(t["cost_inr"] for t in turns), 2),
    }


def run(tenant: TenantDB, workers: int = 4) -> dict:
    latest = tenant.onboarding_tests.find_one({"kind": "set"}, sort=[("created_at", -1)])
    if not latest:
        raise LookupError("Generate the test questions first")
    started = datetime.now(UTC)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda c: _run_one(tenant, c), latest["cases"]))
    passed = sum(r["passed"] for r in results)
    doc = {
        "kind": "run",
        "results": results,
        "passed": passed,
        "total": len(results),
        "pass_rate": round(passed / len(results), 3) if results else 0.0,
        "cost_inr": round(sum(r["cost_inr"] for r in results), 2),
        "seconds": round((datetime.now(UTC) - started).total_seconds(), 1),
        "created_at": datetime.now(UTC),
    }
    tenant.onboarding_tests.insert_one(dict(doc))
    from onboarding.service import PASS_TO_GO_LIVE, mark

    if doc["pass_rate"] >= PASS_TO_GO_LIVE:
        mark(tenant, "tests")
    return doc
