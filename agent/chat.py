"""One chat turn: load history, run the agent loop (Phase 2), save every step.

The model API is STATELESS: it remembers nothing between requests. "Memory" in a
chat is just us re-sending the whole conversation every turn:

    turn 1 sends: [user 1]
    turn 2 sends: [user 1, assistant 1, user 2]
    turn 3 sends: [user 1, assistant 1, user 2, assistant 2, user 3]

So input tokens (and cost) grow every turn. That is why each conversation has a
context budget, and why Phase 7 adds summarisation.

Rules this module follows, and why:
- History is APPEND-ONLY. We never edit, reorder or drop an earlier message.
  Opus 5.5 ties its thinking blocks to the exact conversation that produced
  them; editing history invalidates them (and prompt caching too).
- The system prompt, model and effort are read from the conversation, where
  they were frozen when it started. Never re-render them per turn.
- Assistant turns are replayed exactly as the API returned them (`content`
  blocks, thinking included), not rebuilt from the display text.
- The whole turn (message, tool calls, tool results, reply) is saved only after it
  has fully finished, so a failed turn never leaves a tool call without its result.

`stream_reply` is a generator of events, so the same code serves the
streaming endpoint (SSE) and the plain JSON endpoint (`run_turn`).
"""

import os
from collections.abc import Iterator

import anthropic
from pymongo.database import Database

from agent import guards, handoff, llm, loop, memory, metering, providers, router, telemetry, tools
from agent.prompts import render_system_prompt
from store import chats

DEFAULT_SELLER = "desi-threads"
DEFAULT_EFFORT = "low"  # chat replies are short; low effort measured well in Phase 0
MAX_TOKENS = 16000  # a ceiling, not a target

HANDOFF_TOO_LONG = (
    "This chat has become quite long, so I'm handing it to our support team, who "
    "can see everything you've written. You can also start a new chat any time."
)
HANDOFF_STUCK = (
    "Sorry, I couldn't finish looking that up just now. I'm passing your chat to our "
    "support team, who will get back to you here."
)
REFUSAL_REPLY = (
    "Sorry, I can't help with that here. I can help with your orders, deliveries, "
    "returns and payments."
)


class ChatError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def guards_enabled() -> bool:
    """GUARDS=off turns the input and output guards off (to measure what they cost)."""
    return os.getenv("GUARDS", "on") != "off"


def with_system_note(messages: list[dict], note: str) -> list[dict]:
    """Append a system note; merge into the last message if that is already a system note
    (the API wants a system message right after a user message, not after another system)."""
    if messages and messages[-1]["role"] == "system":
        return [
            *messages[:-1],
            {"role": "system", "content": messages[-1]["content"] + "\n\n" + note},
        ]
    return [*messages, {"role": "system", "content": note}]


def _drain(events, out: list) -> Iterator[dict]:
    """Pass a loop's events through (PII-masked for the console) and keep its loop_end."""
    for event in events:
        if event["type"] == "loop_end":
            out.append(event)
        elif event["type"] in ("tool_call", "tool_result"):
            yield guards.mask_obj(event)
        else:
            yield event


def context_budget() -> int:
    """Max tokens a conversation may send per request before we hand off to a human."""
    return int(os.getenv("CHAT_CONTEXT_BUDGET", "30000"))


def open_stream(**params):
    """The one line that talks to a model. Phase 9: through the provider layer (routing to
    the chosen model, prompt caching, failover to a second provider). Tests replace this."""
    return providers.open_stream(**params)


def start_or_load(
    db: Database, conversation_id: str | None, seller_id: str, channel: str = "web"
) -> tuple[dict, bool]:
    if conversation_id:
        conversation = chats.get_conversation(db, conversation_id)
        # Phase 11: a chat ID from another seller is "not found", never continued
        if conversation is None or conversation["seller_id"] != seller_id:
            raise ChatError(f"Conversation {conversation_id} not found", status=404)
        return conversation, False
    seller = db.sellers.find_one({"seller_id": seller_id}, {"_id": 0})
    if seller is None:
        raise ChatError(f"Seller {seller_id} not found", status=404)
    chats.ensure_chat_schema(db)
    memory.ensure_memory_schema(db)
    conversation = chats.create_conversation(
        db,
        seller_id=seller_id,
        system_prompt=render_system_prompt(seller),
        model=llm.configured_model(),
        effort=DEFAULT_EFFORT,
        channel=channel,
    )
    return conversation, True


def build_messages(history: list[dict], new_message: str, note: str | None = None) -> list[dict]:
    """Stored rows -> the API's messages list, plus the new user message at the end.

    `note` (store news) goes in a SYSTEM message right after the user message: the API
    accepts a mid-conversation system message only after a user message, and the model
    treats it as coming from us, not from the shopper (so it can't be faked by typing).
    """
    messages: list[dict] = []
    summary = None  # Phase 7: a compaction summary opens the next user message
    for row in history:
        if row["role"] == "summary":
            summary = row["content"]
        elif row["role"] in ("user", "assistant", "system"):
            messages.append({"role": row["role"], "content": _with_summary(row, summary)})
            summary = None if row["role"] == "user" else summary
    messages.append(
        {
            "role": "user",
            "content": _with_summary({"role": "user", "content": new_message}, summary),
        }
    )
    if note:
        messages.append({"role": "system", "content": note})
    return messages


def _with_summary(row: dict, summary: str | None):
    """Same input, same bytes every turn: the summary and the message become two text blocks."""
    if not summary or row["role"] != "user" or not isinstance(row["content"], str):
        return row["content"]
    return [{"type": "text", "text": summary}, {"type": "text", "text": row["content"]}]


def pending_news(db: Database, conversation_id: str) -> tuple[str | None, list, list]:
    """Store updates and human-agent messages the model hasn't seen yet."""
    updates = list(
        db.store_updates.find({"conversation_id": conversation_id, "delivered": False}).sort(
            "created_at", 1
        )
    )
    thread = list(
        db.messages.find(
            {"conversation_id": conversation_id, "kind": "human_thread", "noted": False}
        ).sort("seq", 1)
    )
    lines = [f"- {u['text']}" for u in updates]
    if thread:
        lines.append("- While a human support agent had this chat, these messages were sent:")
        lines += [f"    {m['from']}: {m['text']}" for m in thread]
    if not lines:
        return None, [], []
    note = (
        "Updates since the shopper last wrote (from the store's systems, not from the "
        "shopper). Tell the shopper about any that matter to them:\n" + "\n".join(lines)
    )
    return note, [u["_id"] for u in updates], [m["_id"] for m in thread]


HANDOFF_SPEND_CAP = (
    "Thanks for your message. I'm passing this chat to our support team, who will reply "
    "here as soon as they can."
)


def stream_reply(
    db: Database,
    message: str,
    conversation_id: str | None = None,
    seller_id: str = DEFAULT_SELLER,
) -> Iterator[dict]:
    """Yield {"type": "start"}, then {"type": "delta", "text"}..., then {"type": "done", ...}.
    Phase 11: every finished turn is metered for its seller."""
    for event in _stream_reply(db, message, conversation_id, seller_id):
        if event["type"] == "done" and event.get("cost_inr"):
            u = metering.record(db, seller_id, event["conversation_id"], event["cost_inr"])
            event = {**event, "usage_alerts": u["alerts"]} if u["alerts"] else event
        yield event


def _stream_reply(
    db: Database, message: str, conversation_id: str | None, seller_id: str
) -> Iterator[dict]:
    message = message.strip()
    if not message:
        raise ChatError("Message is empty")

    conversation, is_new = start_or_load(db, conversation_id, seller_id)
    conversation_id = conversation["conversation_id"]
    yield {"type": "start", "conversation_id": conversation_id, "new": is_new}

    open_card = handoff.active(db, conversation_id)
    if open_card:
        # A human has this chat: the bot stays silent; the message waits for the human.
        chats.append_thread(db, conversation, "shopper", message)
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": "",
            "handoff": open_card["handoff_id"],
            "with_human": True,
            "saved": True,
        }
        return

    if memory.needs_compaction(conversation):
        # Phase 7: summarise everything so far and start a fresh context from the summary.
        info = memory.compact(db, conversation)
        conversation = chats.get_conversation(db, conversation_id)
        yield {"type": "compacted", "epoch": info["epoch"], "summary": info["summary"],
               "summarised_rows": info["summarised_rows"]}  # fmt: skip

    if metering.over_cap(db, seller_id):
        # Phase 11: the seller's monthly bot budget is used up. No model call; a human takes
        # over (the message is kept for them), so the shopper is never left without a reply.
        handoff.auto_handoff(
            db, conversation_id, "spend_cap", "The seller's monthly bot budget is used up."
        )
        chats.append_thread(db, conversation, "shopper", message)
        yield {"type": "delta", "text": HANDOFF_SPEND_CAP}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": HANDOFF_SPEND_CAP,
            "handoff": "spend_cap",
            "with_human": True,
            "saved": True,
        }
        return

    if conversation["last_context_tokens"] > context_budget():
        # Don't spend money on a context that has outgrown its budget: hand off instead.
        handoff.auto_handoff(
            db,
            conversation_id,
            "too_long",
            "The chat passed its length budget, so the bot stopped to keep answers reliable.",
        )
        yield {"type": "delta", "text": HANDOFF_TOO_LONG}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": HANDOFF_TOO_LONG,
            "handoff": "context_budget",
            "saved": False,
        }
        return

    history = memory.model_rows(db, conversation)  # only the current epoch
    ctx = tools.ToolContext.for_conversation(db, conversation)
    news, update_ids, thread_ids = pending_news(db, conversation_id)

    # ---- INPUT GUARD (Phase 6): secrets removed, fake authority and risky intent flagged
    verdict = guards.check_input(message) if guards_enabled() else guards.InputVerdict(message)
    message = verdict.message  # secrets never reach the model or the database
    if verdict.block_reply:
        yield from _blocked_turn(db, conversation, message, verdict)
        return

    # ---- ROUTER (Phase 9): the cheapest model that handles this kind of turn well
    model, route_reason = router.choose(db, conversation, message, verdict.labels)
    yield {"type": "route", "model": model, "reason": route_reason}
    params = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": conversation["system_prompt"],
        "output_config": {
            "effort": router.small_effort(conversation["effort"])
            if model == router.small_model() and router.enabled()
            else conversation["effort"]
        },
        **llm.fallback_params(model),
    }
    note = "\n\n".join(n for n in (news, verdict.note) if n) or None
    if verdict.labels:
        yield {
            "type": "guard",
            "stage": "input",
            "labels": verdict.labels,
            "classifier": verdict.classifier,
        }

    sent = build_messages(history, message, note)
    runs: list[dict] = []
    try:
        yield from _drain(loop.run_loop(open_stream, params, sent, ctx), runs)
        result = runs[-1]
        # ---- OUTPUT GUARD: every fact in the reply must come from a tool or store update
        guard_note = None
        if result["end"] == "done" and guards_enabled():
            draft = "".join(b.text for b in result["final"].content if b.type == "text")
            evidence = guards.evidence_text(history, sent[len(history) :] + result["added"][:-1])
            problems = guards.check_output(draft, evidence)
            if problems:
                yield {"type": "guard", "stage": "output", "problems": problems}
                yield {"type": "replace"}  # the console clears the draft it streamed
                guard_note = guards.OUTPUT_NOTE.format(problems="; ".join(problems))
                runs[0]["trace"].append(
                    {
                        "step": runs[0]["steps"],
                        "kind": "guard",
                        "problems": problems,
                        "draft": guards.mask_pii(draft),
                    }
                )
                retry = with_system_note(sent + result["added"][:-1], guard_note)
                yield from _drain(loop.run_loop(open_stream, params, retry, ctx), runs)
                result = _combine(runs[0], runs[1], guard_note)
                if result["end"] == "done":
                    again = "".join(b.text for b in result["final"].content if b.type == "text")
                    still = guards.check_output(
                        again,
                        guards.evidence_text(history, sent[len(history) :] + result["added"][:-1]),
                    )
                    if still:
                        result["end"] = "guard_failed"
                        result["trace"].append(
                            {
                                "step": result["steps"],
                                "kind": "guard",
                                "problems": still,
                                "draft": guards.mask_pii(again),
                            }
                        )
    except anthropic.APIError as e:
        raise llm.as_llm_error(e) from e

    turn = conversation["turns"] + 1
    chats.save_trace(db, conversation, turn, result["end"], result["trace"])
    telemetry.export_turn(conversation, turn, result, {"guard.input": ",".join(verdict.labels)})
    if result["end"] != "done":
        # Refusal, step limit, timeout or a cut-off reply: answer safely and save nothing,
        # because a half-finished turn (a tool call without its result) would break history.
        reply = {"refusal": REFUSAL_REPLY, "guard_failed": guards.SAFE_REPLY}.get(
            result["end"], HANDOFF_STUCK
        )
        if result["end"] != "refusal":
            handoff.auto_handoff(
                db,
                conversation_id,
                "bot_error",
                f"The bot could not finish a reply ({result['end']}).",
            )
        yield {"type": "delta", "text": reply}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": reply,
            "handoff": result["end"],
            "saved": False,
            "steps": result["steps"],
            "trace": guards.mask_obj(result["trace"]),
        }
        return

    final = result["final"]
    model_steps = [s for s in result["trace"] if s["kind"] == "model"]
    kept_steps = result.get("kept_steps") or model_steps  # without a discarded draft
    first, last = model_steps[0], model_steps[-1]
    costs = [s["cost_usd"] for s in model_steps]
    usd = None if any(c is None for c in costs) else sum(costs)
    inr = None if usd is None else usd * llm.usd_to_inr()
    reply = "".join(block.text for block in final.content if block.type == "text")

    # Tokens the new user message added: the first request's context minus everything the
    # previous turn ended with (its last request's context + its last reply).
    previous = next((row for row in reversed(history) if row["role"] == "assistant"), None)
    previous_total = previous["context_tokens"] + previous["output_tokens"] if previous else 0
    user_tokens = max(first["context_tokens"] - previous_total, 0)

    rows = [
        {
            "role": "user",
            "kind": "message",
            "text": message,
            "content": message,
            "tokens": user_tokens,
            "cost_usd": 0.0,
            "cost_inr": 0.0,
        }
    ]
    if note:
        rows.append({"role": "system", "kind": "store_update", "text": note, "content": note})
    # Every step the loop added, replayed verbatim next turn. The last one is the reply.
    step = 0
    for item in result["added"][:-1]:
        if item["role"] == "system":  # the output guard's note before a rewrite
            rows.append(
                {
                    "role": "system",
                    "kind": "guard_note",
                    "text": item["content"],
                    "content": item["content"],
                }
            )
            continue
        if item["role"] == "assistant":
            step += 1
            s = kept_steps[step - 1]
            rows.append(
                {
                    "role": "assistant",
                    "kind": "tool_call",
                    "text": "",
                    "content": item["content"],
                    "context_tokens": s["context_tokens"],
                    "output_tokens": s["output_tokens"],
                    "step": step,
                }
            )
        else:
            rows.append(
                {
                    "role": "user",
                    "kind": "tool_result",
                    "text": "",
                    "content": item["content"],
                    "step": step,
                }
            )
    tool_names = [s["name"] for s in result["trace"] if s["kind"] == "tool"]
    final_row = {
        "role": "assistant",
        "kind": "message",
        "text": reply,
        "content": result["added"][-1]["content"],
        "tokens": last["output_tokens"],
        "context_tokens": last["context_tokens"],
        "input_tokens": final.usage.input_tokens,
        "output_tokens": last["output_tokens"],
        "turn_context_tokens": sum(s["context_tokens"] for s in model_steps),
        "turn_output_tokens": sum(s["output_tokens"] for s in model_steps),
        "cache_read_tokens": getattr(final.usage, "cache_read_input_tokens", 0) or 0,
        "cache_write_tokens": getattr(final.usage, "cache_creation_input_tokens", 0) or 0,
        "cost_usd": usd,
        "cost_inr": inr,
        "model": final.model,
        "stop_reason": final.stop_reason,
        "steps": len(model_steps),
        "tools_used": tool_names,
        "latency_s": result["latency_s"],
        "first_token_s": result["first_token_s"],
        "request_id": last["request_id"],
        "route": route_reason,  # Phase 9: why this model was chosen
    }
    rows.append(final_row)
    chats.save_turn(
        db,
        conversation,
        rows,
        {
            "context_tokens": last["context_tokens"],
            "input_tokens": final_row["turn_context_tokens"],
            "output_tokens": final_row["turn_output_tokens"],
            "cost_usd": usd,
        },
    )

    memory.log_policy_gap(db, ctx_conversation(db, conversation_id), message, reply, tool_names)
    if turn == 1:  # Phase 8: first response time, for the dashboard
        db.conversations.update_one(
            {"conversation_id": conversation_id},
            {"$set": {"first_response_s": result["first_token_s"]}},
        )
    if update_ids:
        db.store_updates.update_many({"_id": {"$in": update_ids}}, {"$set": {"delivered": True}})
    if thread_ids:
        db.messages.update_many({"_id": {"$in": thread_ids}}, {"$set": {"noted": True}})

    # Backstops in code: some situations always get a human, whatever the model did.
    if not handoff.active(db, conversation_id):
        if handoff.LEGAL_WORDS.search(message):
            handoff.auto_handoff(
                db,
                conversation_id,
                "legal_or_safety",
                "The shopper mentioned legal action or a complaint to an authority.",
            )
        elif ctx.verify_failures >= tools.MAX_VERIFY_FAILURES:
            handoff.auto_handoff(
                db,
                conversation_id,
                "verification_failed",
                "Three failed identity checks; chat locked for safety.",
            )
    card = handoff.active(db, conversation_id)

    yield {
        "type": "done",
        "conversation_id": conversation_id,
        "reply": reply,
        "saved": True,
        "handoff": card and card["handoff_id"],
        "store_update": bool(news),
        "guard": {"input": verdict.labels, "output_rewrite": bool(guard_note)},
        "route": {"model": model, "reason": route_reason},
        "turn": turn,
        "user_tokens": user_tokens,
        "trace": guards.mask_obj(result["trace"]),
        "message_seq": chats.last_reply_seq(db, conversation_id),  # for thumbs up/down
        "first_token_s": result["first_token_s"],
        **{
            k: final_row[k]
            for k in (
                "context_tokens",
                "output_tokens",
                "turn_context_tokens",
                "turn_output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost_usd",
                "cost_inr",
                "model",
                "stop_reason",
                "steps",
                "tools_used",
                "latency_s",
                "request_id",
            )
        },
        "context_budget": context_budget(),
    }


def run_turn(
    db: Database, message: str, conversation_id: str | None = None, seller_id: str = DEFAULT_SELLER
) -> dict:
    """Non-streaming version: run the same generator to the end and return the summary."""
    done = {}
    for event in stream_reply(db, message, conversation_id, seller_id):
        if event["type"] == "done":
            done = event
    return done


def _combine(first: dict, second: dict, guard_note: str) -> dict:
    """One turn made of a draft run and its rewrite. The draft's final reply is dropped
    (never saved, never replayed); its tool steps stay, followed by the guard's note."""
    offset = sum(1 for s in first["trace"] if s["kind"] == "model")
    second_trace = [dict(s, step=s["step"] + offset) for s in second["trace"]]
    first_models = [s for s in first["trace"] if s["kind"] == "model"]
    second_models = [s for s in second_trace if s["kind"] == "model"]
    return {
        **second,
        "added": first["added"][:-1]
        + [{"role": "system", "content": guard_note}]
        + second["added"],
        "trace": first["trace"] + second_trace,
        "kept_steps": first_models[:-1] + second_models,
        "steps": offset + len(second_models),
        "latency_s": round(first["latency_s"] + second["latency_s"], 2),
        "first_token_s": first["first_token_s"],
    }


def _blocked_turn(db: Database, conversation: dict, message: str, verdict) -> Iterator[dict]:
    """Abuse: a fixed reply without calling the main model. Saved like a normal turn so
    history stays valid; the second block in a chat goes to a human."""
    reply = verdict.block_reply
    rows = [
        {
            "role": "user",
            "kind": "message",
            "text": message,
            "content": message,
            "tokens": 0,
            "cost_usd": 0.0,
            "cost_inr": 0.0,
        },
        {
            "role": "assistant",
            "kind": "message",
            "text": reply,
            "content": [{"type": "text", "text": reply}],
            "tokens": 0,
            "context_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "cost_inr": 0.0,
            "steps": 0,
            "tools_used": [],
            "guard": "blocked",
        },
    ]
    chats.save_turn(
        db,
        conversation,
        rows,
        {
            "context_tokens": conversation["last_context_tokens"],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
        },
    )
    strikes = db.conversations.find_one_and_update(
        {"conversation_id": conversation["conversation_id"]},
        {"$inc": {"guard_strikes": 1}},
        return_document=True,
    )["guard_strikes"]
    if strikes >= 2 and not handoff.active(db, conversation["conversation_id"]):
        handoff.auto_handoff(
            db,
            conversation["conversation_id"],
            "upset",
            "Abusive messages twice; the bot stopped replying to them.",
        )
    card = handoff.active(db, conversation["conversation_id"])
    yield {
        "type": "guard",
        "stage": "input",
        "labels": verdict.labels,
        "classifier": verdict.classifier,
    }
    yield {"type": "delta", "text": reply}
    yield {
        "type": "done",
        "conversation_id": conversation["conversation_id"],
        "reply": reply,
        "saved": True,
        "handoff": card and card["handoff_id"],
        "steps": 0,
        "trace": [],
        "cost_inr": 0.0,
        "cost_usd": 0.0,
        "guard": {"input": verdict.labels, "blocked": True},
        "tools_used": [],
        "context_tokens": 0,
        "output_tokens": 0,
        "turn_context_tokens": 0,
        "turn_output_tokens": 0,
        "latency_s": 0.0,
        "user_tokens": 0,
    }


def ctx_conversation(db: Database, conversation_id: str) -> dict:
    """The conversation as saved now (verification may have changed during the turn)."""
    return chats.get_conversation(db, conversation_id)
