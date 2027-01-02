"""One interface, several model providers, with failover.

The agent loop (agent/loop.py) only needs a callable `open_stream(**params)` that returns a
context manager with `.response.headers`, `.text_stream` and `.get_final_message()`, where
the final message has Anthropic-style `content` blocks, `usage`, `model` and `stop_reason`.
That is our `LLMClient` interface. Our stored conversations stay in Anthropic's message
format (it carries thinking blocks, which only Claude reads); each adapter converts.

    AnthropicProvider     Claude through the Messages API (native format), with prompt
                          caching and cleaned tool IDs.
    OpenAIChatProvider    any model behind an OpenAI-compatible endpoint. Through our LiteLLM
                          gateway that is GPT ("gpt-5.4-mini"), Gemini
                          ("gemini/gemini-3.5-flash") and Sarvam ("sarvam-105b"): LiteLLM
                          turns them all into the OpenAI chat format.
    FailoverStream        tries providers in order; moves on when one is down, times out or
                          is overloaded, but only before the reply has started to stream.
    Breaker               after 3 failures in a row a provider is skipped for 60 seconds.

Model names: "claude-..." go to Anthropic; "openai:<gateway model name>" go through the
OpenAI-format adapter, e.g. "openai:gpt-5.4-mini".
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache

import anthropic
import openai
from anthropic.types import TextBlock, ToolUseBlock, Usage

from agent import llm

log = logging.getLogger(__name__)

OPENAI_PREFIX = "openai:"


# ---------------------------------------------------------------- errors and the breaker

RETRYABLE = (
    anthropic.APIConnectionError,  # includes timeouts
    anthropic.InternalServerError,  # 5xx, including 529 overloaded
    anthropic.RateLimitError,
    openai.APIConnectionError,
    openai.InternalServerError,
    openai.RateLimitError,
)


def is_retryable(error: Exception) -> bool:
    if isinstance(error, RETRYABLE):
        return True
    status = getattr(error, "status_code", None)
    return isinstance(status, int) and status >= 500


@dataclass
class Breaker:
    """A circuit breaker: stop calling a provider that keeps failing, try again later."""

    threshold: int = 3
    cooldown_s: float = 60.0
    failures: int = 0
    open_until: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def allow(self) -> bool:
        return time.monotonic() >= self.open_until  # after the cooldown: one trial call

    def success(self) -> None:
        with self.lock:
            self.failures, self.open_until = 0, 0.0

    def failure(self) -> None:
        with self.lock:
            self.failures += 1
            if self.failures >= self.threshold:
                self.open_until = time.monotonic() + self.cooldown_s


BREAKERS: dict[str, Breaker] = {}


def breaker(name: str) -> Breaker:
    return BREAKERS.setdefault(name, Breaker())


# ---------------------------------------------------------------- Anthropic

_VALID_ID = re.compile(r"^[a-zA-Z0-9_-]+$")


def clean_tool_id(tool_id: str) -> str:
    """Claude accepts tool IDs of [a-zA-Z0-9_-] only. Gemini's IDs (via LiteLLM) carry a
    signature with '/', '+' and '='. Map them to a stable safe ID: the same input always
    gives the same output, so earlier turns stay byte-identical (caching, thinking)."""
    if _VALID_ID.match(tool_id):
        return tool_id
    return "toolu_x" + hashlib.sha256(tool_id.encode()).hexdigest()[:24]


def _clean_ids(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if isinstance(m.get("content"), list):
            blocks = []
            for b in m["content"]:
                if b.get("type") == "tool_use" and not _VALID_ID.match(b["id"]):
                    b = {**b, "id": clean_tool_id(b["id"])}
                elif b.get("type") == "tool_result" and not _VALID_ID.match(b["tool_use_id"]):
                    b = {**b, "tool_use_id": clean_tool_id(b["tool_use_id"])}
                blocks.append(b)
            m = {**m, "content": blocks}
        out.append(m)
    return out


def caching_enabled() -> bool:
    return os.getenv("PROMPT_CACHING", "on") != "off"


class AnthropicProvider:
    name = "anthropic"

    def open(self, params: dict):
        params = {**params, "messages": _clean_ids(params["messages"])}
        if caching_enabled():
            # Cache everything up to the end of the last message: tools, system prompt and
            # the history re-sent on every call of the agent loop. The next call reads it
            # back at a tenth of the price instead of paying full input price again.
            params["cache_control"] = {"type": "ephemeral"}
        return llm.get_client().beta.messages.stream(**params)


# ---------------------------------------------------------------- OpenAI-format adapter


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "\n\n".join(b.get("text", "") for b in content if b.get("type") == "text")


def to_openai_messages(system, messages: list[dict]) -> list[dict]:
    """Our (Anthropic-format) history -> OpenAI chat messages."""
    out = [{"role": "system", "content": _text_of(system)}] if system else []
    for m in messages:
        role, content = m["role"], m["content"]
        if role == "system":  # mid-conversation notes (store updates, guard notes)
            out.append({"role": "system", "content": _text_of(content)})
        elif role == "assistant":
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            text = "".join(b["text"] for b in blocks if b.get("type") == "text")
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                }
                for b in blocks
                if b.get("type") == "tool_use"
            ]  # thinking blocks are Claude-only: dropped here
            msg: dict = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:  # user
            if isinstance(content, str):
                out.append({"role": "user", "content": content})
                continue
            parts = []
            for b in content:
                t = b.get("type")
                if t == "tool_result":  # tool results must come straight after the call
                    body = b.get("content")
                    text = body if isinstance(body, str) else _text_of(body or [])
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": text})
                elif t == "text":
                    parts.append({"type": "text", "text": b["text"]})
                elif t == "image" and b.get("source", {}).get("type") == "base64":
                    src = b["source"]
                    url = f"data:{src['media_type']};base64,{src['data']}"
                    parts.append({"type": "image_url", "image_url": {"url": url}})
            if parts:
                only_text = all(p["type"] == "text" for p in parts)
                out.append(
                    {
                        "role": "user",
                        "content": "\n\n".join(p["text"] for p in parts) if only_text else parts,
                    }
                )
    return out


def to_openai_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t["input_schema"],
            },
        }
        for t in tools
        if "input_schema" in t  # client tools only
    ]


STOP = {"tool_calls": "tool_use", "stop": "end_turn", "length": "max_tokens"}


@dataclass
class FinalMessage:
    content: list
    usage: Usage
    model: str
    stop_reason: str


class OpenAIStream:
    """Looks like an Anthropic MessageStream to the loop."""

    def __init__(self, client: openai.OpenAI, model: str, params: dict):
        self.client, self.model, self.params = client, model, params
        self.raw = None
        self._text, self._calls, self._usage, self._finish = [], {}, None, None
        self._done = False  # the stream can be read only once

    def __enter__(self):
        p = self.params
        kwargs = {
            "model": self.model,
            "messages": to_openai_messages(p.get("system"), p["messages"]),
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": p.get("max_tokens", 4096),
            "timeout": p.get("timeout"),
        }
        if p.get("tools"):
            kwargs["tools"] = to_openai_tools(p["tools"])
        self.raw = self.client.chat.completions.create(**kwargs)  # errors surface here
        return self

    def __exit__(self, *exc):
        if self.raw is not None:
            self.raw.close()
        return False

    @property
    def response(self):
        return self.raw.response

    @property
    def text_stream(self):
        if self._done:
            return
        for chunk in self.raw:
            if chunk.usage:
                self._usage = chunk.usage
            for choice in chunk.choices:
                delta = choice.delta
                if delta.content:
                    self._text.append(delta.content)
                    yield delta.content
                for tc in delta.tool_calls or []:
                    entry = self._calls.setdefault(tc.index, {"id": None, "name": "", "args": ""})
                    entry["id"] = tc.id or entry["id"]
                    if tc.function:
                        entry["name"] += tc.function.name or ""
                        entry["args"] += tc.function.arguments or ""
                self._finish = choice.finish_reason or self._finish
        self._done = True

    def get_final_message(self) -> FinalMessage:
        for _ in self.text_stream:  # drain anything the caller didn't read
            pass
        content: list = []
        text = "".join(self._text)
        if text:
            content.append(TextBlock(type="text", text=text))
        for i in sorted(self._calls):
            c = self._calls[i]
            try:
                args = json.loads(c["args"] or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": c["args"]}  # the tool will reject it; the loop goes on
            content.append(ToolUseBlock(type="tool_use", id=c["id"], name=c["name"], input=args))
        u = self._usage
        cached = (
            (getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0)
            if u
            else 0
        )
        usage = Usage(
            input_tokens=(u.prompt_tokens - cached) if u else 0,
            output_tokens=u.completion_tokens if u else 0,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=0,
        )
        stop = STOP.get(self._finish or "stop", "end_turn")
        if self._finish == "content_filter":
            stop = "refusal"
        if stop == "end_turn" and self._calls:
            stop = "tool_use"  # some providers say "stop" even after a tool call
        return FinalMessage(content=content, usage=usage, model=self.model, stop_reason=stop)


@lru_cache(maxsize=1)
def openai_client() -> openai.OpenAI:
    """The gateway speaks the OpenAI format too. Same base URL and key as for Claude."""
    base = os.getenv("OPENAI_BASE_URL") or (os.environ["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1")
    key = os.getenv("OPENAI_API_KEY") or os.environ["ANTHROPIC_API_KEY"]
    return openai.OpenAI(base_url=base, api_key=key, max_retries=0)


class OpenAIChatProvider:
    def __init__(self, model: str):
        self.model = model
        self.name = f"openai:{model}"

    def open(self, params: dict):
        return OpenAIStream(openai_client(), self.model, params)


# ---------------------------------------------------------------- failover


def failover_model() -> str | None:
    """The backup when the primary provider is down (set FAILOVER_MODEL=off to disable)."""
    m = os.getenv("FAILOVER_MODEL", "openai:gpt-5.4-mini")
    return None if m == "off" else m


def provider_for(model: str):
    if model.startswith(OPENAI_PREFIX):
        return OpenAIChatProvider(model[len(OPENAI_PREFIX) :]), model[len(OPENAI_PREFIX) :]
    return AnthropicProvider(), model


def chain_for(model: str) -> list[tuple]:
    """[(provider, model name)] to try in order: the chosen model, then the backup."""
    chain = [provider_for(model)]
    backup = failover_model()
    if backup and backup != model:
        p, name = provider_for(backup)
        if p.name != chain[0][0].name:
            chain.append((p, name))
    return chain


class AllProvidersFailed(Exception):
    pass


class FailoverStream:
    def __init__(self, params: dict, chain: list[tuple], on_switch=None):
        self.params, self.chain, self.on_switch = params, list(chain), on_switch
        self.current = self.cm = self.provider = None
        self.started = False  # has any text reached the shopper?
        self.errors: list[str] = []

    def _open_next(self) -> None:
        while self.chain:
            provider, model = self.chain.pop(0)
            b = breaker(provider.name)
            if not b.allow():
                self.errors.append(f"{provider.name}: skipped (circuit open)")
                continue
            try:
                self.cm = provider.open({**self.params, "model": model})
                self.current = self.cm.__enter__()
                self.provider = provider
                if self.errors and self.on_switch:
                    self.on_switch(provider.name, self.errors[-1])
                return
            except Exception as e:  # noqa: BLE001 - decide below
                if not is_retryable(e):
                    raise
                b.failure()
                self.errors.append(f"{provider.name}: {type(e).__name__}")
                log.warning("provider %s failed (%s); trying the next", provider.name, e)
        raise AllProvidersFailed("; ".join(self.errors) or "no provider")

    def __enter__(self):
        self._open_next()
        return self

    def __exit__(self, *exc):
        if self.cm is not None:
            self.cm.__exit__(*exc)
        if exc[0] is None and self.provider is not None:
            breaker(self.provider.name).success()
        return False

    @property
    def response(self):
        return self.current.response

    @property
    def text_stream(self):
        while True:
            try:
                for text in self.current.text_stream:
                    self.started = True
                    yield text
                return
            except Exception as e:  # noqa: BLE001
                if self.started or not is_retryable(e):
                    raise
                breaker(self.provider.name).failure()
                self.errors.append(f"{self.provider.name}: {type(e).__name__} mid-stream")
                self.cm.__exit__(None, None, None)
                self._open_next()

    def get_final_message(self):
        return self.current.get_final_message()


def open_stream(**params):
    """The LLMClient: route the request to the chosen model, fall back if it's down."""
    return FailoverStream(params, chain_for(params["model"]))
