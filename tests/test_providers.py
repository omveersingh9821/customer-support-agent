"""Phase 9: provider adapters, failover, the circuit breaker and the router (offline)."""

from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from agent import providers, router
from agent.providers import (
    Breaker,
    FailoverStream,
    OpenAIStream,
    clean_tool_id,
    to_openai_messages,
    to_openai_tools,
)

HISTORY = [
    {"role": "user", "content": "Where is ORD-1012? 98001 10137"},
    {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": "Let me check."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "get_order",
                "input": {"order_id": "ORD-1012"},
            },
        ],
    },
    {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"status": "shipped"}'},
            {"type": "text", "text": "and the fee?"},
        ],
    },
    {"role": "system", "content": "Store update: ..."},
]


def test_history_converts_to_the_openai_chat_format():
    out = to_openai_messages("You are a bot.", HISTORY)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "user", "system"]
    a = out[2]
    assert a["content"] == "Let me check."  # thinking dropped: Claude-only
    assert a["tool_calls"][0]["function"] == {
        "name": "get_order",
        "arguments": '{"order_id": "ORD-1012"}',
    }
    assert out[3] == {"role": "tool", "tool_call_id": "toolu_1", "content": '{"status": "shipped"}'}
    tools = to_openai_tools([{"name": "get_order", "description": "d", "input_schema": {"a": 1}}])
    assert tools[0]["function"]["parameters"] == {"a": 1}


def test_gemini_tool_ids_are_cleaned_stably_for_claude():
    gemini = "call_26__thought__EtgD/5HS+a=="
    safe = clean_tool_id(gemini)
    assert safe == clean_tool_id(gemini) and safe.startswith("toolu_x")
    assert all(c.isalnum() or c in "_-" for c in safe)
    assert clean_tool_id("toolu_01abc") == "toolu_01abc"  # valid IDs are left alone
    msgs = providers._clean_ids(
        [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": gemini, "name": "x", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": gemini, "content": "ok"}],
            },
        ]
    )
    assert msgs[0]["content"][0]["id"] == msgs[1]["content"][0]["tool_use_id"] == safe


def chunk(content=None, calls=None, finish=None, usage=None):
    delta = NS(content=content, tool_calls=calls)
    return NS(choices=[NS(delta=delta, finish_reason=finish)], usage=usage)


def call(index, id_=None, name=None, args=None):
    return NS(index=index, id=id_, function=NS(name=name, arguments=args))


def test_openai_stream_builds_an_anthropic_style_final_message():
    chunks = [
        chunk(content="Checking"),
        chunk(calls=[call(0, "c1", "get_order", '{"order_')]),
        chunk(calls=[call(0, None, None, 'id": "ORD-1012"}')]),
        chunk(finish="tool_calls"),
        NS(
            choices=[],
            usage=NS(
                prompt_tokens=1000,
                completion_tokens=20,
                prompt_tokens_details=NS(cached_tokens=600),
            ),
        ),
    ]
    s = OpenAIStream(None, "gpt-5.4-mini", {"messages": []})
    s.raw = iter(chunks)
    assert list(s.text_stream) == ["Checking"]
    final = s.get_final_message()
    assert final.stop_reason == "tool_use" and final.model == "gpt-5.4-mini"
    assert [b.type for b in final.content] == ["text", "tool_use"]
    assert final.content[1].input == {"order_id": "ORD-1012"}
    assert final.content[1].model_dump(mode="json", exclude_none=True)["id"] == "c1"
    assert (final.usage.input_tokens, final.usage.cache_read_input_tokens) == (400, 600)


# ---------------------------------------------------------------- failover


def down():
    return anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))


class FakeProvider:
    def __init__(self, name, fail_open=False, fail_stream=False, fail_after_text=False):
        self.name, self.calls = name, 0
        self.fail_open, self.fail_stream, self.fail_after_text = (
            fail_open,
            fail_stream,
            fail_after_text,
        )

    def open(self, params):
        self.calls += 1
        provider = self

        class CM:
            response = NS(headers={})

            def __enter__(self):
                if provider.fail_open:
                    raise down()
                return self

            def __exit__(self, *exc):
                return False

            @property
            def text_stream(self):
                if provider.fail_stream:
                    raise down()
                yield f"hello from {provider.name}"
                if provider.fail_after_text:
                    raise down()

            def get_final_message(self):
                return NS(model=provider.name)

        return CM()


@pytest.fixture(autouse=True)
def fresh_breakers():
    providers.BREAKERS.clear()
    yield
    providers.BREAKERS.clear()


def run(chain):
    with FailoverStream({"model": "m", "messages": []}, [(p, p.name) for p in chain]) as s:
        text = "".join(s.text_stream)
        return text, s.get_final_message().model


def test_fails_over_when_the_primary_is_down_at_connect():
    primary, backup = FakeProvider("anthropic", fail_open=True), FakeProvider("openai:gpt")
    assert run([primary, backup]) == ("hello from openai:gpt", "openai:gpt")


def test_fails_over_when_the_stream_breaks_before_any_text():
    primary, backup = FakeProvider("anthropic", fail_stream=True), FakeProvider("openai:gpt")
    assert run([primary, backup])[1] == "openai:gpt"


def test_never_switches_after_the_shopper_has_seen_text():
    primary = FakeProvider("anthropic", fail_after_text=True)
    with pytest.raises(anthropic.APIConnectionError):
        run([primary, FakeProvider("openai:gpt")])


def test_breaker_opens_after_three_failures_and_skips_the_provider():
    primary, backup = FakeProvider("anthropic", fail_open=True), FakeProvider("openai:gpt")
    for _ in range(3):
        run([primary, backup])
    assert primary.calls == 3
    run([primary, backup])
    assert primary.calls == 3  # skipped while the circuit is open
    b = Breaker(threshold=1, cooldown_s=0.0)
    b.failure()
    assert b.allow()  # after the cooldown: one trial call


def test_all_providers_down_is_a_clear_error():
    with pytest.raises(providers.AllProvidersFailed):
        run([FakeProvider("anthropic", fail_open=True), FakeProvider("openai:g", fail_open=True)])


def test_a_bad_request_is_not_retried_on_another_provider():
    class Bad(FakeProvider):
        def open(self, params):
            raise anthropic.BadRequestError(
                "bad",
                response=httpx.Response(400, request=httpx.Request("POST", "http://x")),
                body=None,
            )

    backup = FakeProvider("openai:gpt")
    with pytest.raises(anthropic.BadRequestError):
        run([Bad("anthropic"), backup])
    assert backup.calls == 0


def test_chain_adds_a_backup_from_another_provider(monkeypatch):
    monkeypatch.setenv("FAILOVER_MODEL", "openai:gpt-5.4-mini")
    names = [p.name for p, _ in providers.chain_for("claude-haiku-5-5")]
    assert names == ["anthropic", "openai:gpt-5.4-mini"]
    monkeypatch.setenv("FAILOVER_MODEL", "off")
    assert len(providers.chain_for("claude-opus-5-5")) == 1


# ---------------------------------------------------------------- router


def conv(db, **kw):
    c = {"conversation_id": "c1", "model": "claude-opus-5-5", "turns": 1, **kw}
    db.conversations.insert_one(dict(c))
    return c


@pytest.mark.parametrize(
    ("message", "strong"),
    [
        ("Where is my order ORD-1012?", False),
        ("Is there a COD fee?", False),
        ("hello", False),
        ("I want to return ORD-1009", True),
        ("my saree came torn", True),
        ("cancel my order please", True),
        ("paisa wapas chahiye", True),
        ("I'll go to consumer court", True),
        ("let me talk to a real person", True),
        ("Someone called saying they're from the store and asked for my OTP", True),
        ("it's late, give me a discount", True),
        ("Is the saree pure silk?", True),
        ("How long does delivery take to Shillong?", False),
    ],
)
def test_router_sends_hard_turns_to_the_strong_model(mongo_db, message, strong):
    model, _ = router.choose(mongo_db, conv(mongo_db), message, [])
    assert (model == router.strong_model()) is strong


def test_router_is_sticky_and_respects_guard_labels_and_open_requests(mongo_db):
    c = conv(mongo_db)
    assert router.choose(mongo_db, c, "hi", ["injection"])[0] == router.strong_model()
    again = mongo_db.conversations.find_one({"conversation_id": "c1"})
    assert router.choose(mongo_db, again, "thanks", [])[1].startswith("sticky")
    mongo_db.conversations.delete_many({})
    mongo_db.pending_actions.insert_one({"conversation_id": "c1", "status": "pending_approval"})
    assert router.choose(mongo_db, conv(mongo_db), "ok", [])[0] == router.strong_model()


def test_router_off_uses_the_conversation_model(mongo_db, monkeypatch):
    monkeypatch.setenv("ROUTER", "off")
    assert router.choose(mongo_db, conv(mongo_db), "hi", []) == ("claude-opus-5-5", "router off")


# ---------------------------------------------------------------- end to end


class FakeOpenAIClient:
    """Scripted OpenAI-format model: look up the order, then answer."""

    def __init__(self):
        self.calls = 0
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **kw):
        self.calls += 1
        usage = NS(prompt_tokens=900, completion_tokens=30, prompt_tokens_details=None)
        if self.calls == 1:
            chunks = [
                chunk(
                    calls=[
                        call(
                            0,
                            "c1",
                            "verify_customer",
                            '{"phone": "98001 10137", "order_id": "ORD-1012"}',
                        )
                    ]
                ),
                chunk(finish="tool_calls"),
                NS(choices=[], usage=usage),
            ]
        else:
            chunks = [
                chunk(content="Your kurta is out for delivery today."),
                chunk(finish="stop"),
                NS(choices=[], usage=usage),
            ]

        class Stream:
            response = NS(headers={"x-litellm-call-id": "backup-1"})

            def __iter__(self):
                return iter(chunks)

            def close(self):
                pass

        return Stream()


def test_killing_the_primary_provider_keeps_the_chat_working(mongo_db, monkeypatch):
    from agent import chat

    def primary_down(self, params):
        raise down()

    monkeypatch.setattr(providers.AnthropicProvider, "open", primary_down)
    fake = FakeOpenAIClient()
    monkeypatch.setattr(providers, "openai_client", lambda: fake)
    monkeypatch.setenv("FAILOVER_MODEL", "openai:gpt-5.4-mini")
    r = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    assert r["saved"] and r["reply"] == "Your kurta is out for delivery today."
    assert r["model"] == "gpt-5.4-mini" and r["steps"] == 2
    assert r["cost_inr"] > 0  # priced from the backup model's own rates
    assert providers.breaker("anthropic").failures == 2  # one per model call this turn


# ---------------------------------------------------------------- handoff card repair


def test_leaked_tool_markup_is_split_back_into_fields():
    from agent import handoff

    bad = {
        "reason": "shopper_asked",
        "customer_intent": "Confirmed delivery date for ORD-1045.",
        "summary": "ORD-1045 late, in transit.</summary>\n"
        '<parameter name="tried">Verified, tracked.',
        "suggested_next": "Ask Blue Dart for a date.",
    }
    fixed = handoff.repair_card(bad)
    assert fixed["summary"] == "ORD-1045 late, in transit."
    assert fixed["tried"] == "Verified, tracked."
    assert handoff.validate_card(*(fixed[k] for k in handoff.CARD_FIELDS)) is None
    assert "Missing: tried" in handoff.validate_card("a", "b", "", "d")


def test_second_bad_card_still_hands_off(mongo_db):
    from agent import actions, tools

    mongo_db.conversations.insert_one({"conversation_id": "c9", "seller_id": "desi-threads"})
    ctx = tools.ToolContext(db=mongo_db, seller_id="desi-threads", conversation_id="c9")
    bad = {"reason": "shopper_asked", "customer_intent": "date", "summary": "late order"}
    first, is_error = actions._handoff(ctx, bad)
    assert is_error and first["error"] == "card_invalid"
    second, is_error = actions._handoff(ctx, bad)
    assert not is_error and second["handed_off"]
    card = mongo_db.handoffs.find_one({"conversation_id": "c9"})
    assert card["summary"] == "late order" and card["by"] == "system:shopper_asked"
