"""Phase 2 agent loop, driven by a scripted fake Claude (no network, no cost)."""

import json

import pytest

from agent import chat, loop
from store import chats
from tests.test_chat import Block, FakeStream, Usage


class ScriptedStream(FakeStream):
    def __init__(self, blocks, stop_reason, usage):
        super().__init__("", usage, stop_reason)
        self.blocks = blocks

    @property
    def text_stream(self):
        for b in self.blocks:
            if b.type == "text":
                yield b.text

    def get_final_message(self):
        return Block(
            content=self.blocks,
            usage=self.usage,
            model="claude-opus-5-5",
            stop_reason=self.stop_reason,
        )


def tool_use(id_, name, **input_):
    return Block(type="tool_use", id=id_, name=name, input=input_)


def text(t):
    return Block(type="text", text=t, citations=None)


class ScriptedClaude:
    """Plays back a list of (blocks, stop_reason); repeats the last one forever."""

    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, **params):
        self.calls.append(json.loads(json.dumps(params, default=str)))
        blocks, stop = self.script[min(len(self.calls), len(self.script)) - 1]
        n = len(self.calls)
        return ScriptedStream(blocks, stop, Usage(1000 + 100 * n, 50))


WISMO = [
    (
        [
            Block(type="thinking", thinking="", signature="s1"),
            tool_use("t1", "verify_customer", phone="98001 10137", order_id="ORD-1012"),
        ],
        "tool_use",
    ),
    ([tool_use("t2", "get_order", order_id="ORD-1012")], "tool_use"),
    ([text("Your kurta is out for delivery today with Ekart.")], "end_turn"),
]


@pytest.fixture
def scripted(monkeypatch):
    def install(script):
        fake = ScriptedClaude(script)
        monkeypatch.setattr(chat, "open_stream", fake)
        return fake

    return install


def test_loop_runs_tools_until_the_model_answers(mongo_db, scripted):
    fake = scripted(WISMO)
    result = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    assert result["reply"] == "Your kurta is out for delivery today with Ekart."
    assert result["steps"] == 3 and result["tools_used"] == ["verify_customer", "get_order"]
    # Step 2 saw step 1's tool call and our result, matched by id.
    sent = fake.calls[1]["messages"]
    assert sent[-2]["content"][-1]["type"] == "tool_use"
    tool_result = sent[-1]["content"][0]
    assert tool_result["tool_use_id"] == "t1"
    assert json.loads(tool_result["content"])["verified"] is True
    assert all(call["tools"] for call in fake.calls)  # every step offers the tools


def test_whole_turn_is_saved_and_replayed_verbatim(mongo_db, scripted):
    fake = scripted(WISMO + [([text("You're welcome!")], "end_turn")])
    first = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    rows = chats.get_messages(mongo_db, first["conversation_id"])
    assert [(r["role"], r["kind"]) for r in rows] == [
        ("user", "message"),
        ("assistant", "tool_call"),
        ("user", "tool_result"),
        ("assistant", "tool_call"),
        ("user", "tool_result"),
        ("assistant", "message"),
    ]
    chat.run_turn(mongo_db, "thanks", first["conversation_id"])
    replay = fake.calls[-1]["messages"]
    assert len(replay) == 7 and replay[1]["content"][0]["signature"] == "s1"
    assert replay[-1] == {"role": "user", "content": "thanks"}


def test_cost_and_trace_cover_every_step(mongo_db, scripted):
    scripted(WISMO)
    result = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    kinds = [(s["kind"], s.get("name")) for s in result["trace"]]
    assert kinds == [
        ("model", None),
        ("tool", "verify_customer"),
        ("model", None),
        ("tool", "get_order"),
        ("model", None),
    ]
    for step in result["trace"]:
        assert "latency_s" in step
    model_costs = sum(s["cost_usd"] for s in result["trace"] if s["kind"] == "model")
    assert result["cost_usd"] == pytest.approx(model_costs)
    stored = chats.get_traces(mongo_db, result["conversation_id"])
    assert stored[0]["end"] == "done" and len(stored[0]["steps"]) == 5


def test_parallel_tool_calls_get_one_message_with_both_results(mongo_db, scripted):
    fake = scripted(
        [
            (
                [
                    tool_use("a", "verify_customer", phone="98001 10137", order_id="ORD-1012"),
                    tool_use("b", "get_order", order_id="ORD-1012"),
                ],
                "tool_use",
            ),
            ([text("Done")], "end_turn"),
        ]
    )
    chat.run_turn(mongo_db, "ORD-1012 98001 10137")
    results = fake.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]
    assert "is_error" not in results[1]  # verify ran first, so get_order was allowed


def test_step_limit_hands_off_and_saves_nothing(mongo_db, scripted):
    fake = scripted([([tool_use("x", "list_orders")], "tool_use")])  # never stops
    result = chat.run_turn(mongo_db, "where is my order")
    assert len(fake.calls) == loop.MAX_STEPS
    assert result["handoff"] == "step_limit" and result["saved"] is False
    assert result["reply"] == chat.HANDOFF_STUCK
    assert chats.get_messages(mongo_db, result["conversation_id"]) == []


def test_cut_off_tool_call_is_never_run(mongo_db, scripted):
    scripted([([tool_use("x", "verify_customer", phone="98001")], "max_tokens")])
    result = chat.run_turn(mongo_db, "ORD-1012 98001 10137")
    assert result["handoff"] == "max_tokens"
    assert [s["kind"] for s in result["trace"]] == ["model"]  # no tool step


def test_tool_crash_becomes_an_error_result(mongo_db, scripted, monkeypatch):
    def boom(ctx, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(chat.tools.BY_NAME["list_orders"], "fn", boom)
    fake = scripted(
        [
            ([tool_use("x", "list_orders")], "tool_use"),
            ([text("Sorry, something went wrong.")], "end_turn"),
        ]
    )
    result = chat.run_turn(mongo_db, "my orders")
    sent = fake.calls[1]["messages"][-1]["content"][0]
    assert sent["is_error"] is True and "tool_crashed" in sent["content"]
    assert result["saved"] is True


def test_timeout_stops_before_the_next_call(mongo_db, scripted, monkeypatch):
    monkeypatch.setattr(loop, "TURN_TIMEOUT_S", 0.0)
    monkeypatch.setattr(loop.run_loop, "__defaults__", (loop.MAX_STEPS, 0.0))
    fake = scripted(WISMO)
    result = chat.run_turn(mongo_db, "hi")
    assert result["handoff"] == "timeout" and fake.calls == []
