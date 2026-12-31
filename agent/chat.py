"""One chat turn: load history, call Claude with streaming, save both messages.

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
- Both messages are saved only after the reply has fully arrived, so a failed
  or interrupted call never leaves a question without an answer in history.

`stream_reply` is a generator of events, so the same code serves the
streaming endpoint (SSE) and the plain JSON endpoint (`run_turn`).
"""

import os
import time
from collections.abc import Iterator

import anthropic
from pymongo.database import Database

from agent import llm
from agent.pricing import estimate_cost_usd
from agent.prompts import render_system_prompt
from store import chats

DEFAULT_SELLER = "desi-threads"
DEFAULT_EFFORT = "low"  # chat replies are short; low effort measured well in Phase 0
MAX_TOKENS = 16000  # a ceiling, not a target

HANDOFF_TOO_LONG = (
    "This chat has become quite long, so I'm handing it to our support team, who "
    "can see everything you've written. You can also start a new chat any time."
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
        "messages": build_messages(history, message),
        "output_config": {"effort": conversation["effort"]},
        **llm.fallback_params(model),
    }

    started = time.perf_counter()
    first_token_s = None
    try:
        with open_stream(**params) as stream:
            request_id = llm.request_id_from(stream.response.headers)
            for text in stream.text_stream:
                if first_token_s is None:
                    first_token_s = time.perf_counter() - started
                yield {"type": "delta", "text": text}
            final = stream.get_final_message()
    except anthropic.APIError as e:
        raise llm.as_llm_error(e) from e
    latency = time.perf_counter() - started

    if final.stop_reason == "refusal":
        # Not saved: replaying a declined turn adds nothing, and the shopper can rephrase.
        yield {"type": "delta", "text": REFUSAL_REPLY}
        yield {
            "type": "done",
            "conversation_id": conversation_id,
            "reply": REFUSAL_REPLY,
            "handoff": "refusal",
            "saved": False,
        }
        return

    usage = final.usage
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    context_tokens = usage.input_tokens + cache_read + cache_write
    usd = estimate_cost_usd(usage, final.model, model)
    inr = None if usd is None else usd * llm.usd_to_inr()
    reply = "".join(block.text for block in final.content if block.type == "text")

    # Tokens the new user message added: this request's context minus the previous one's
    # (previous context + previous reply). The first message also carries the system prompt.
    previous = next((row for row in reversed(history) if row["role"] == "assistant"), None)
    previous_total = previous["context_tokens"] + previous["output_tokens"] if previous else 0
    user_tokens = max(context_tokens - previous_total, 0)

    user_row = {
        "role": "user",
        "text": message,
        "content": message,
        "tokens": user_tokens,
        "cost_usd": 0.0,  # billed as part of the request; see the reply row
        "cost_inr": 0.0,
    }
    assistant_row = {
        "role": "assistant",
        "text": reply,
        # Replayed verbatim next turn. exclude_none drops SDK-only empty fields.
        "content": [block.model_dump(mode="json", exclude_none=True) for block in final.content],
        "tokens": usage.output_tokens,
        "context_tokens": context_tokens,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cost_usd": usd,
        "cost_inr": inr,
        "model": final.model,
        "stop_reason": final.stop_reason,
        "latency_s": round(latency, 2),
        "first_token_s": None if first_token_s is None else round(first_token_s, 2),
        "request_id": request_id,
    }
    chats.save_turn(db, conversation, user_row, assistant_row)

    yield {
        "type": "done",
        "conversation_id": conversation_id,
        "reply": reply,
        "saved": True,
        "handoff": None,
        "turn": conversation["turns"] + 1,
        "user_tokens": user_tokens,
        **{
            k: assistant_row[k]
            for k in (
                "context_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost_usd",
                "cost_inr",
                "model",
                "stop_reason",
                "latency_s",
                "first_token_s",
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
