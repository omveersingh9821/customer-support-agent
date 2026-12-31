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

from agent import llm, loop, tools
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


def context_budget() -> int:
    """Max tokens a conversation may send per request before we hand off to a human."""
    return int(os.getenv("CHAT_CONTEXT_BUDGET", "30000"))


def open_stream(**params):
    """The one line that talks to the API. Tests replace this with a fake."""
    return llm.get_client().beta.messages.stream(**params)


def start_or_load(db: Database, conversation_id: str | None, seller_id: str) -> tuple[dict, bool]:
    if conversation_id:
        conversation = chats.get_conversation(db, conversation_id)
        if conversation is None:
            raise ChatError(f"Conversation {conversation_id} not found", status=404)
        return conversation, False
    seller = db.sellers.find_one({"seller_id": seller_id}, {"_id": 0})
    if seller is None:
        raise ChatError(f"Seller {seller_id} not found", status=404)
    chats.ensure_chat_schema(db)
    conversation = chats.create_conversation(
        db,
        seller_id=seller_id,
        system_prompt=render_system_prompt(seller),
        model=llm.configured_model(),
        effort=DEFAULT_EFFORT,
    )
    return conversation, True


def build_messages(history: list[dict], new_message: str) -> list[dict]:
    """Stored rows -> the API's messages list, plus the new user message at the end."""
    messages = [{"role": row["role"], "content": row["content"]} for row in history]
    messages.append({"role": "user", "content": new_message})
    return messages


def stream_reply(
    db: Database,
    message: str,
    conversation_id: str | None = None,
    seller_id: str = DEFAULT_SELLER,
) -> Iterator[dict]:
    """Yield {"type": "start"}, then {"type": "delta", "text"}..., then {"type": "done", ...}."""
    message = message.strip()
    if not message:
        raise ChatError("Message is empty")

    conversation, is_new = start_or_load(db, conversation_id, seller_id)
    conversation_id = conversation["conversation_id"]
    yield {"type": "start", "conversation_id": conversation_id, "new": is_new}

    if conversation["last_context_tokens"] > context_budget():
        # Don't spend money on a context that has outgrown its budget: hand off instead.
        yield {"type": "delta", "text": HANDOFF_TOO_LONG}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": HANDOFF_TOO_LONG,
            "handoff": "context_budget",
            "saved": False,
        }
        return

    history = chats.get_messages(db, conversation_id)
    model = conversation["model"]
    params = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": conversation["system_prompt"],
        "output_config": {"effort": conversation["effort"]},
        **llm.fallback_params(model),
    }
    ctx = tools.ToolContext.for_conversation(db, conversation)

    result = None
    try:
        for event in loop.run_loop(open_stream, params, build_messages(history, message), ctx):
            if event["type"] == "loop_end":
                result = event
            else:
                yield event
    except anthropic.APIError as e:
        raise llm.as_llm_error(e) from e

    turn = conversation["turns"] + 1
    chats.save_trace(db, conversation, turn, result["end"], result["trace"])
    if result["end"] != "done":
        # Refusal, step limit, timeout or a cut-off reply: answer safely and save nothing,
        # because a half-finished turn (a tool call without its result) would break history.
        reply = REFUSAL_REPLY if result["end"] == "refusal" else HANDOFF_STUCK
        yield {"type": "delta", "text": reply}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": reply,
            "handoff": result["end"],
            "saved": False,
            "steps": result["steps"],
            "trace": result["trace"],
        }
        return

    final = result["final"]
    model_steps = [s for s in result["trace"] if s["kind"] == "model"]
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
    # Every step the loop added, replayed verbatim next turn. The last one is the reply.
    model_by_step = {s["step"]: s for s in model_steps}
    step = 0
    for item in result["added"][:-1]:
        if item["role"] == "assistant":
            step += 1
            s = model_by_step[step]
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

    yield {
        "type": "done",
        "conversation_id": conversation_id,
        "reply": reply,
        "saved": True,
        "handoff": None,
        "turn": turn,
        "user_tokens": user_tokens,
        "trace": result["trace"],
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
