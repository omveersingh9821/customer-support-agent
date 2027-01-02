"""Memory: three kinds, three lifetimes.

    SHORT-TERM   this conversation        messages (+ a summary when it gets long)
    LONG-TERM    one customer, all chats  customer_profiles (verified customers only)
    ORG          one seller               policy_gaps -> faq_suggestions -> faq.md (seller approves)

1. COMPACTION. On Opus 5.5 the history must only grow (Phase 1): rewriting old turns into
   a summary would break the model's saved reasoning. So we use "simple compaction": once
   a chat passes COMPACT_EVERY_TURNS turns (or COMPACT_AT_TOKENS), everything so far is
   summarised into ONE message and the next request starts a fresh context (a new
   "epoch") from that summary. Nothing from the old context is replayed. Rows keep their
   epoch, so the console still shows the whole chat.

2. PROFILES. When a chat goes quiet (or the console ends it), a small model extracts a
   short profile: language, what it was about, resolved or not, sentiment. Facts that
   matter (open requests) are read live from the database, never from the model's memory.
   The profile reaches the bot only inside verify_customer's result, i.e. only after THIS
   shopper proved who they are in THIS chat.

3. SELLER INSIGHTS. Questions the bot couldn't answer from the policies are logged; a
   weekly job groups similar ones and suggests an FAQ entry. The seller writes the answer
   and approves; approved FAQs become faq.md, a normal searchable policy document.

4. DELETE MY DATA removes a customer's profile, chats, traces, photos, requests, workflow
   checkpoints and question embeddings, and keeps a receipt without personal data.
"""

import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta

from pymongo import DESCENDING
from pymongo.database import Database

from agent.guards import mask_pii

SMALL_MODEL = os.getenv("MEMORY_MODEL", "claude-haiku-5-5")
PROFILE_DAYS = 180  # retention: a profile unused this long expires (TTL index)
FINAL_ACTION = {"executed", "rejected", "failed", "cancelled", "not_eligible"}


def compact_every_turns() -> int:
    return int(os.getenv("MEMORY_COMPACT_TURNS", "20"))


def compact_at_tokens() -> int:
    return int(os.getenv("MEMORY_COMPACT_TOKENS", "20000"))


def ensure_memory_schema(db: Database) -> None:
    db.customer_profiles.create_index([("seller_id", 1), ("customer_id", 1)], unique=True)
    db.customer_profiles.create_index("expires_at", expireAfterSeconds=0)
    db.policy_gaps.create_index([("seller_id", 1), ("created_at", DESCENDING)])
    db.faq_suggestions.create_index([("seller_id", 1), ("status", 1)])


def small_model_json(
    system: str, user: str, schema: dict, max_tokens: int = 800, model: str | None = None
) -> tuple:
    """One structured call to the small model. Returns (parsed JSON, cost in USD)."""
    from agent import llm

    model = model or SMALL_MODEL
    response = llm.get_client().messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": user}],
    )
    from agent.pricing import estimate_cost_usd

    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:  # e.g. stop_reason "refusal": say so instead of a bare StopIteration
        raise ValueError(f"small model returned no text (stop_reason={response.stop_reason})")
    return json.loads(text), estimate_cost_usd(response.usage, model)


# ---------------------------------------------------------------- 1. compaction


def model_rows(db: Database, conversation: dict) -> list[dict]:
    """The rows the model sees: only the current epoch."""
    epoch = conversation.get("epoch", 0)
    rows = db.messages.find({"conversation_id": conversation["conversation_id"]}, {"_id": 0})
    return [r for r in rows.sort("seq", 1) if r.get("epoch", 0) == epoch]


def needs_compaction(conversation: dict) -> bool:
    since = conversation["turns"] - conversation.get("compacted_at_turn", 0)
    if since < 2:  # never compact a context that was just started
        return False
    return since >= compact_every_turns() or conversation["last_context_tokens"] > (
        compact_at_tokens()
    )


def transcript(rows: list[dict], tool_chars: int = 400) -> str:
    """Plain text of model-visible rows: what was said, which tools ran, what they returned."""
    lines = []
    for row in rows:
        role, content = row["role"], row.get("content")
        if role == "summary":
            lines.append(f"[Earlier summary]\n{row['text']}")
        elif role == "system" and isinstance(content, str):
            lines.append(f"[System note] {content}")
        elif role == "user" and isinstance(content, str):
            lines.append(f"Shopper: {content}")
        elif isinstance(content, list):
            for block in content:
                kind = block.get("type")
                if kind == "text" and block.get("text"):
                    lines.append(f"Bot: {block['text']}")
                elif kind == "tool_use":
                    lines.append(f"[Tool call] {block['name']}({json.dumps(block['input'])})")
                elif kind == "tool_result":
                    lines.append(f"[Tool result] {str(block.get('content', ''))[:tool_chars]}")
    return "\n".join(lines)


SUMMARY_PROMPT = """You compact a customer-support chat for an Indian online clothing store so \
the support bot can continue it from your summary alone. Write at most 180 words, as short \
plain sentences or a short list. Keep exactly:
- whether the shopper is verified and their first name (no phone numbers, emails or addresses)
- every order ID discussed, with its latest status, dates and courier from the tool results
- every request (return, exchange, cancellation, handoff) with its ID and status
- anything the bot promised or told them to do, and any question still open
- the language they write in (English, Hindi or Hinglish) and their mood
Don't invent anything that isn't in the chat."""
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}, "current_order_id": {"type": "string"}},
    "required": ["summary", "current_order_id"],
    "additionalProperties": False,
}


def summarize(text: str) -> tuple[dict, float | None]:
    """The small model writes the summary. Replaced by a fake in tests."""
    return small_model_json(SUMMARY_PROMPT, f"<chat>\n{text}\n</chat>", SUMMARY_SCHEMA)


def compact(db: Database, conversation: dict, keep_recent: int = 3) -> dict:
    """Start a new epoch whose first message is a summary of everything so far."""
    from store import chats

    rows = model_rows(db, conversation)
    out, usd = summarize(transcript(rows))
    # The last few exchanges word for word (text only), so tone and open questions carry on.
    said = [r for r in rows if r.get("kind") == "message" and r["role"] in ("user", "assistant")]
    recent = "\n".join(
        f"{'Shopper' if r['role'] == 'user' else 'Bot'}: {r['text']}"
        for r in said[-2 * keep_recent :]
    )
    current = out.get("current_order_id") or ""
    text = (
        "Summary of this chat so far (written by our system; older messages are not "
        "shown):\n"
        f"{out['summary'].strip()}\n"
        + (f"Order being discussed: {current}\n" if current else "")
        + f"\nLast messages, word for word:\n{recent}\n\nThe chat continues below."
    )
    epoch = conversation.get("epoch", 0) + 1
    chats.append_rows(
        db,
        conversation,
        [{"role": "summary", "kind": "summary", "text": text, "content": text, "epoch": epoch,
          "cost_usd": usd or 0.0, "summarised_rows": len(rows)}],
    )  # fmt: skip
    db.conversations.update_one(
        {"conversation_id": conversation["conversation_id"]},
        {
            "$set": {"epoch": epoch, "compacted_at_turn": conversation["turns"],
                     "last_context_tokens": 0},
            "$inc": {"compactions": 1, "total_cost_usd": usd or 0.0},
        },
    )  # fmt: skip
    return {"epoch": epoch, "summary": text, "summarised_rows": len(rows)}


# ---------------------------------------------------------------- 2. customer profiles

PROFILE_PROMPT = """You read one finished customer-support chat from an Indian online clothing \
store and fill a short profile so the bot can greet the shopper next time. Use only what is \
in the chat. issue is at most 20 words, with no phone numbers, emails or addresses."""
PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "enum": ["english", "hinglish", "hindi", "other"]},
        "issue": {"type": "string"},
        "resolved": {"type": "boolean"},
        "sentiment": {"type": "string", "enum": ["happy", "neutral", "frustrated", "angry"]},
    },
    "required": ["language", "issue", "resolved", "sentiment"],
    "additionalProperties": False,
}


def extract_profile(text: str) -> tuple[dict, float | None]:
    """The small model reads the chat. Replaced by a fake in tests."""
    return small_model_json(PROFILE_PROMPT, f"<chat>\n{text}\n</chat>", PROFILE_SCHEMA, 400)


def update_profile(db: Database, conversation_id: str) -> dict | None:
    """Fold one conversation into its customer's profile. Verified chats only."""
    conversation = db.conversations.find_one({"conversation_id": conversation_id})
    if not conversation:
        return None
    customer_id = conversation.get("verified_customer_id")
    done = {"$set": {"profiled_turn": conversation["turns"]}}
    if not customer_id or conversation["turns"] == 0:
        db.conversations.update_one({"conversation_id": conversation_id}, done)
        return None
    rows = db.messages.find({"conversation_id": conversation_id}, {"_id": 0}).sort("seq", 1)
    out, _ = extract_profile(transcript(list(rows), tool_chars=200)[-12000:])
    # Orders: only IDs that came out of THIS customer's own tool results (never model text).
    orders = sorted(set((conversation.get("known_values") or {}).get("order_id", [])))
    when = conversation.get("updated_at") or datetime.now(UTC)
    entry = {
        "conversation_id": conversation_id,
        "date": when,
        "issue": mask_pii(out["issue"])[:160],
        "resolved": bool(out["resolved"]),
        "orders": orders,
    }
    db.customer_profiles.update_one(
        {"seller_id": conversation["seller_id"], "customer_id": customer_id},
        {
            "$set": {
                "language": out["language"],
                "last_sentiment": out["sentiment"],
                "last_contact": when,
                "expires_at": when + timedelta(days=PROFILE_DAYS),
            },
            "$addToSet": {"orders_discussed": {"$each": orders}},
            "$push": {"history": {"$each": [entry], "$slice": -5}},
            "$inc": {"conversations": 1},
        },
        upsert=True,
    )
    db.conversations.update_one({"conversation_id": conversation_id}, done)
    return db.customer_profiles.find_one(
        {"seller_id": conversation["seller_id"], "customer_id": customer_id}, {"_id": 0}
    )


def run_profile_job(db: Database, idle_minutes: int = 30) -> int:
    """Background job: profile every verified chat that went quiet since its last update."""
    cutoff = datetime.now(UTC) - timedelta(minutes=idle_minutes)
    count = 0
    for conv in db.conversations.find(
        {"verified_customer_id": {"$ne": None}, "updated_at": {"$lt": cutoff}},
        {"conversation_id": 1, "turns": 1, "profiled_turn": 1},
    ):
        if conv.get("profiled_turn", -1) < conv["turns"]:
            update_profile(db, conv["conversation_id"])
            count += 1
    return count


def _ago(when: datetime, today: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    days = (today.date() - when.date()).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


def profile_brief(db: Database, seller_id: str, customer_id: str) -> dict | None:
    """What the bot may know about a VERIFIED returning shopper. Facts from live data."""
    from connectors.common import store_today

    profile = db.customer_profiles.find_one(
        {"seller_id": seller_id, "customer_id": customer_id}, {"_id": 0}
    )
    open_requests = [
        {"request_id": a["action_id"], "order_id": a["order_id"], "type": a["type"],
         "status": a["status"]}
        for a in db.pending_actions.find(
            {"seller_id": seller_id, "customer_id": customer_id,
             "status": {"$nin": sorted(FINAL_ACTION)}}
        )
    ]  # fmt: skip
    if not profile and not open_requests:
        return None
    now = datetime.combine(store_today(), datetime.min.time(), tzinfo=UTC)
    brief: dict = {"open_requests": open_requests}
    if profile:
        last = profile["history"][-1] if profile.get("history") else {}
        brief |= {
            "chats_before": profile.get("conversations", 0),
            "last_contact": _ago(profile["last_contact"], now),
            "writes_in": profile.get("language"),
            "last_issue": last.get("issue"),
            "last_issue_resolved": last.get("resolved"),
            "last_mood": profile.get("last_sentiment"),
            "orders_discussed_before": profile.get("orders_discussed", [])[-5:],
        }
    brief["how_to_use"] = (
        "Memory from earlier chats with THIS verified shopper. Use it to be helpful: greet "
        "them back and, if something is still open, ask if that's why they're here. Check "
        "current facts with your tools before stating them, and don't recite this list."
    )
    return brief


# ---------------------------------------------------------------- 3. seller insights

NOT_SURE = re.compile(
    r"not sure|don't have (that|this|the) (information|detail)|couldn't find|could not find|"
    r"isn't (covered|mentioned)|not (covered|mentioned) in|no information|pata nahi|"
    r"jaankari nahi|check with (our|the) (support )?team|connect you (with|to) (our|the)",
    re.I,
)


def log_policy_gap(db: Database, conversation: dict, question: str, reply: str, tools_used):
    """A question the policies couldn't answer (the bot searched and then said so)."""
    if "search_policies" not in tools_used or not NOT_SURE.search(reply):
        return
    db.policy_gaps.insert_one(
        {
            "seller_id": conversation["seller_id"],
            "conversation_id": conversation["conversation_id"],
            "customer_id": conversation.get("verified_customer_id"),
            "question": mask_pii(question)[:400],
            "created_at": datetime.now(UTC),
            "clustered": False,
        }
    )


FAQ_PROMPT = """These are questions shoppers asked an online clothing store's support bot that \
its policy documents could not answer. Write ONE short FAQ question (at most 15 words, in \
English) that covers all of them, as the store would title it."""
FAQ_SCHEMA = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}


def name_cluster(questions: list[str]) -> str:
    out, _ = small_model_json(FAQ_PROMPT, "\n".join(f"- {q}" for q in questions), FAQ_SCHEMA, 200)
    return out["question"].strip()


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def run_insights(db: Database, seller_id: str, threshold: float = 0.6, min_count: int = 2):
    """Weekly job: group new unanswered questions and suggest FAQ entries."""
    from rag import embeddings

    gaps = list(db.policy_gaps.find({"seller_id": seller_id, "clustered": False}))
    if not gaps:
        return []
    vectors = embeddings.embed([g["question"] for g in gaps])
    for gap, vector in zip(gaps, vectors, strict=True):  # embeddings are customer data too
        db.policy_gaps.update_one({"_id": gap["_id"]}, {"$set": {"embedding": vector}})
    clusters: list[dict] = []  # greedy: join the first cluster whose centre is close enough
    for gap, vector in zip(gaps, vectors, strict=True):
        best = max(clusters, key=lambda c: _cosine(c["centre"], vector), default=None)
        if best and _cosine(best["centre"], vector) >= threshold:
            best["gaps"].append(gap)
            n = len(best["gaps"])
            best["centre"] = [
                (c * (n - 1) + v) / n for c, v in zip(best["centre"], vector, strict=True)
            ]  # noqa: E501
        else:
            clusters.append({"centre": vector, "gaps": [gap]})
    created = []
    for cluster in clusters:
        if len(cluster["gaps"]) < min_count:
            continue  # stays unclustered until more shoppers ask the same thing
        questions = [g["question"] for g in cluster["gaps"]]
        suggestion = {
            "suggestion_id": "FAQ-" + hashlib.sha1(
                "".join(str(g["_id"]) for g in cluster["gaps"]).encode()).hexdigest()[:8].upper(),
            "seller_id": seller_id,
            "question": name_cluster(questions),
            "examples": [{"gap_id": g["_id"], "text": g["question"]} for g in cluster["gaps"]],
            "count": len(cluster["gaps"]),
            "status": "pending",
            "created_at": datetime.now(UTC),
        }  # fmt: skip
        db.faq_suggestions.insert_one(dict(suggestion))
        db.policy_gaps.update_many(
            {"_id": {"$in": [g["_id"] for g in cluster["gaps"]]}},
            {"$set": {"clustered": True, "suggestion_id": suggestion["suggestion_id"]}},
        )
        created.append(suggestion)
    return created


def decide_faq(db: Database, suggestion_id: str, answer: str | None, approve: bool) -> dict:
    """The seller approves (with their own answer) or rejects. Approved FAQs -> faq.md."""
    from rag.store import ingest

    suggestion = db.faq_suggestions.find_one({"suggestion_id": suggestion_id})
    if not suggestion or suggestion["status"] != "pending":
        raise ValueError("no pending suggestion with that id")
    if approve and not (answer or "").strip():
        raise ValueError("an approved FAQ needs the seller's answer")
    update = {"status": "approved" if approve else "rejected", "decided_at": datetime.now(UTC)}
    if approve:
        update["answer"] = answer.strip()
    db.faq_suggestions.update_one({"suggestion_id": suggestion_id}, {"$set": update})
    if not approve:
        return {"status": "rejected"}
    approved = db.faq_suggestions.find(
        {"seller_id": suggestion["seller_id"], "status": "approved"}
    ).sort("decided_at", 1)
    body = "# Frequently asked questions\n\n" + "\n\n".join(
        f"## {s['question']}\n{s['answer']}" for s in approved
    )
    doc = ingest(db, suggestion["seller_id"], "faq.md", body.encode())
    return {"status": "approved", "document": doc}


# ---------------------------------------------------------------- 4. delete my data


def _digits_pattern(phone: str) -> re.Pattern | None:
    digits = re.sub(r"\D", "", phone or "")[-10:]
    if len(digits) != 10:
        return None
    return re.compile(r"[\s-]?".join(digits))


def delete_customer_data(db: Database, seller_id: str, customer_id: str, phone: str | None = None):
    """Remove everything THIS platform holds about one shopper of one seller.

    The seller's store (orders) is the seller's own record and is not touched. Chats that
    never verified are found by the phone number typed in them, when we know it.
    """
    conv_ids = {
        c["conversation_id"]
        for c in db.conversations.find(
            {"seller_id": seller_id, "verified_customer_id": customer_id}, {"conversation_id": 1}
        )
    }
    pattern = _digits_pattern(phone)
    if pattern:
        for m in db.messages.find(
            {"seller_id": seller_id, "role": "user"}, {"conversation_id": 1, "text": 1}
        ):
            if pattern.search(m.get("text") or ""):
                conv_ids.add(m["conversation_id"])
    ids = sorted(conv_ids)
    actions = [a["action_id"] for a in db.pending_actions.find(
        {"seller_id": seller_id, "customer_id": customer_id}, {"action_id": 1})]  # fmt: skip
    mine = {"$or": [{"customer_id": customer_id}, {"conversation_id": {"$in": ids}}]}
    gap_ids = [g["_id"] for g in db.policy_gaps.find({"seller_id": seller_id, **mine}, {"_id": 1})]
    counts = {
        "messages": db.messages.delete_many({"conversation_id": {"$in": ids}}).deleted_count,
        "traces": db.traces.delete_many({"conversation_id": {"$in": ids}}).deleted_count,
        "photos": db.chat_photos.delete_many({"conversation_id": {"$in": ids}}).deleted_count,
        "store_updates": db.store_updates.delete_many(
            {"conversation_id": {"$in": ids}}).deleted_count,
        "handoffs": db.handoffs.delete_many({"conversation_id": {"$in": ids}}).deleted_count,
        "requests": db.pending_actions.delete_many({"action_id": {"$in": actions}}).deleted_count,
        "workflow_checkpoints": db.workflow_checkpoints.delete_many(
            {"thread_id": {"$in": actions}}).deleted_count
        + db.workflow_checkpoint_writes.delete_many({"thread_id": {"$in": actions}}).deleted_count,
        "question_embeddings": db.policy_gaps.delete_many({"_id": {"$in": gap_ids}}).deleted_count,
        "profile": db.customer_profiles.delete_many(
            {"seller_id": seller_id, "customer_id": customer_id}).deleted_count,
        "conversations": db.conversations.delete_many(
            {"conversation_id": {"$in": ids}}).deleted_count,
    }  # fmt: skip
    # FAQ suggestions keep the seller's own question and answer, not this shopper's words.
    for s in db.faq_suggestions.find({"examples.gap_id": {"$in": gap_ids}}):
        kept = [e for e in s["examples"] if e["gap_id"] not in gap_ids]
        if not kept and s["status"] == "pending":
            db.faq_suggestions.delete_one({"_id": s["_id"]})
        else:
            db.faq_suggestions.update_one(
                {"_id": s["_id"]}, {"$set": {"examples": kept, "count": len(kept)}}
            )
    receipt = {
        "seller_id": seller_id,
        "customer_hash": hashlib.sha256(f"{seller_id}:{customer_id}".encode()).hexdigest()[:16],
        "deleted_at": datetime.now(UTC),
        "counts": counts,
    }
    db.deletion_log.insert_one(dict(receipt))
    return receipt


def main() -> None:
    """uv run python -m agent.memory profiles | insights [seller_id]"""
    import sys

    from dotenv import load_dotenv

    from store.db import get_db

    load_dotenv()
    db = get_db()
    job = sys.argv[1] if len(sys.argv) > 1 else "profiles"
    started = time.perf_counter()
    if job == "profiles":
        print(f"profiled {run_profile_job(db)} conversations")
    else:
        seller = sys.argv[2] if len(sys.argv) > 2 else "desi-threads"
        for s in run_insights(db, seller):
            print(f"{s['suggestion_id']}  x{s['count']}  {s['question']}")
    print(f"done in {time.perf_counter() - started:.1f}s")


if __name__ == "__main__":
    main()
