"""Phase 1: chat turns, history, storage and the streaming endpoint.

A fake Claude stands in for the API: no network, no cost, and it records every
request so we can check exactly what would have been sent.
"""

import copy
import json

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from agent import chat
from agent.prompts import render_system_prompt
from app.main import app
from store import chats


class Block:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def model_dump(self, mode="json", exclude_none=True):
        return {k: v for k, v in self.__dict__.items() if not (exclude_none and v is None)}


class Usage:
    def __init__(self, input_tokens, output_tokens):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0


class FakeStream:
    def __init__(self, reply: str, usage: Usage, stop_reason: str = "end_turn"):
        self.reply, self.usage, self.stop_reason = reply, usage, stop_reason
        self.response = httpx.Response(200, headers={"x-litellm-call-id": "call-test"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        words = self.reply.split(" ")
        for i, word in enumerate(words):
            yield word if i == 0 else " " + word

    def get_final_message(self):
        content = [
            Block(type="thinking", thinking="", signature=f"sig-{len(self.reply)}"),
            Block(type="text", text=self.reply, citations=None),
        ]
        return Block(
            content=content,
            usage=self.usage,
            model="claude-opus-5-5",
            stop_reason=self.stop_reason,
        )


class FakeClaude:
    """Replies 'Reply N' and grows input tokens like a real conversation would."""

    def __init__(self):
        self.calls: list[dict] = []
        self.stop_reason = "end_turn"

    def __call__(self, **params):
        self.calls.append(copy.deepcopy(params))
        n = len(self.calls)
        usage = Usage(input_tokens=700 + 60 * n, output_tokens=40 + n)
        return FakeStream(f"Reply {n} for you", usage, self.stop_reason)


@pytest.fixture
def fake_claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(chat, "open_stream", fake)
    return fake


def chat_turns(db, texts):
    conversation_id = None
    results = []
    for text in texts:
        result = chat.run_turn(db, text, conversation_id)
        conversation_id = result["conversation_id"]
        results.append(result)
    return conversation_id, results


# ------------------------------------------------------------------ prompt


def test_system_prompt_is_rendered_for_the_seller(mongo_db):
    seller = mongo_db.sellers.find_one({"seller_id": "desi-threads"})
    prompt = render_system_prompt(seller)
    assert "Desi Threads" in prompt
    assert "warm, polite, concise" in prompt
    assert "English, Hindi and Hinglish" in prompt
    assert "{" not in prompt  # every placeholder filled


# ------------------------------------------------------------------ turns


def test_stream_events_arrive_in_order(mongo_db, fake_claude):
    events = list(chat.stream_reply(mongo_db, "mera order kab aayega?"))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "done"
    assert kinds.count("delta") == 4  # "Reply 1 for you", word by word
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Reply 1 for you"


def test_both_messages_saved_with_tokens_and_cost(mongo_db, fake_claude):
    conversation_id, _ = chat_turns(mongo_db, ["Hi, where is my order?"])
    user, assistant = chats.get_messages(mongo_db, conversation_id)
    assert (user["role"], user["seq"], user["text"]) == ("user", 1, "Hi, where is my order?")
    assert user["tokens"] > 0 and user["cost_usd"] == 0.0
    assert (assistant["role"], assistant["seq"]) == ("assistant", 2)
    assert assistant["tokens"] == 41 and assistant["cost_usd"] > 0 and assistant["cost_inr"] > 0
    assert assistant["request_id"] == "call-test"


def test_history_is_replayed_append_only(mongo_db, fake_claude):
    chat_turns(mongo_db, ["first", "second", "third"])
    second, third = fake_claude.calls[1], fake_claude.calls[2]
    # The third request starts with EXACTLY the second request's messages: nothing edited.
    assert third["messages"][: len(second["messages"])] == second["messages"]
    assert [m["role"] for m in third["messages"]] == ["user", "assistant"] * 2 + ["user"]
    # The assistant turn is replayed as the API returned it, thinking block included.
    replayed = third["messages"][1]["content"]
    assert replayed[0] == {"type": "thinking", "thinking": "", "signature": "sig-15"}
    assert replayed[1] == {"type": "text", "text": "Reply 1 for you"}


def test_system_prompt_model_and_effort_frozen_for_the_conversation(mongo_db, fake_claude):
    conversation_id, _ = chat_turns(mongo_db, ["one"])
    # The seller changes their tone mid-conversation...
    mongo_db.sellers.update_one({"seller_id": "desi-threads"}, {"$set": {"support_tone": "curt"}})
    chat.run_turn(mongo_db, "two", conversation_id)
    first, second = fake_claude.calls
    # ...but this conversation keeps the prompt it started with (cache and thinking stay valid).
    assert first["system"] == second["system"] and "curt" not in second["system"]
    assert first["model"] == second["model"]
    assert first["output_config"] == second["output_config"] == {"effort": "low"}
    # A NEW conversation picks up the new tone.
    chat.run_turn(mongo_db, "hello")
    assert "curt" in fake_claude.calls[2]["system"]


def test_ten_turn_conversation_keeps_context(mongo_db, fake_claude):
    texts = [f"message {i}" for i in range(1, 11)]
    conversation_id, results = chat_turns(mongo_db, texts)
    tenth = fake_claude.calls[9]["messages"]
    assert len(tenth) == 19  # 9 earlier pairs + the new message
    assert tenth[0]["content"] == "message 1" and tenth[-1]["content"] == "message 10"
    conversation = chats.get_conversation(mongo_db, conversation_id)
    assert conversation["turns"] == 10 and results[-1]["turn"] == 10
    rows = chats.get_messages(mongo_db, conversation_id)
    assert [r["seq"] for r in rows] == list(range(1, 21))
    assert all(r["tokens"] is not None and r["cost_usd"] is not None for r in rows)
    assert conversation["total_cost_usd"] == pytest.approx(sum(r["cost_usd"] for r in rows))


def test_context_budget_hands_off_without_calling_the_model(mongo_db, fake_claude, monkeypatch):
    monkeypatch.setenv("CHAT_CONTEXT_BUDGET", "500")
    conversation_id, _ = chat_turns(mongo_db, ["first"])  # context 760 > 500
    result = chat.run_turn(mongo_db, "second", conversation_id)
    assert result["handoff"] == "context_budget" and result["saved"] is False
    assert len(fake_claude.calls) == 1  # no money spent on the over-budget turn


def test_refusal_is_answered_politely_and_not_saved(mongo_db, fake_claude):
    fake_claude.stop_reason = "refusal"
    result = chat.run_turn(mongo_db, "something declined")
    assert result["handoff"] == "refusal" and result["reply"] == chat.REFUSAL_REPLY
    assert chats.get_messages(mongo_db, result["conversation_id"]) == []


def test_unknown_conversation_and_seller(mongo_db, fake_claude):
    with pytest.raises(chat.ChatError) as e:
        chat.run_turn(mongo_db, "hi", conversation_id="conv_missing")
    assert e.value.status == 404
    with pytest.raises(chat.ChatError):
        chat.run_turn(mongo_db, "hi", seller_id="no-such-seller")
    assert fake_claude.calls == []


# ------------------------------------------------------------------ API

client = TestClient(app)


def read_sse(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_stream_endpoint_sends_server_sent_events(api_db, fake_claude):
    response = client.post("/chat/stream", json={"message": "mera order kab aayega?"})
    assert response.headers["content-type"].startswith("text/event-stream")
    events = read_sse(response.text)
    assert events[0]["type"] == "start" and events[-1]["type"] == "done"
    conversation_id = events[0]["conversation_id"]
    stored = client.get(f"/api/conversations/{conversation_id}").json()
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant"]
    assert client.get("/api/conversations").json()[0]["conversation_id"] == conversation_id


def test_chat_endpoint_continues_a_conversation(api_db, fake_claude):
    first = client.post("/chat", json={"message": "Hi, I am Priya"}).json()
    second = client.post(
        "/chat", json={"message": "What is my name?", "conversation_id": first["conversation_id"]}
    ).json()
    assert second["turn"] == 2
    assert fake_claude.calls[1]["messages"][0]["content"] == "Hi, I am Priya"


def test_stream_unknown_conversation_is_a_plain_404(api_db, fake_claude):
    response = client.post("/chat/stream", json={"message": "hi", "conversation_id": "conv_x"})
    assert response.status_code == 404


def test_api_failure_mid_stream_becomes_an_error_event(api_db, monkeypatch):
    def broken(**params):
        raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://gateway"))

    monkeypatch.setattr(chat, "open_stream", broken)
    events = read_sse(client.post("/chat/stream", json={"message": "hi"}).text)
    assert events[-1] == {
        "type": "error",
        "detail": "Network error: could not reach the API or gateway",
    }
    assert client.post("/chat", json={"message": "hi"}).status_code == 502
