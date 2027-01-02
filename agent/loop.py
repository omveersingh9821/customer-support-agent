"""The agent loop, written by hand. This is the heart of Phase 2.

A chatbot makes ONE model call per message. An agent makes as many as it needs:

    send the conversation + tool list to the model
    while the model's answer is "please run these tools" (stop_reason == "tool_use"):
        run each tool it asked for
        add its request and our results to the conversation
        send it all back
    the model's last answer (stop_reason == "end_turn") is the reply

Everything else in this file is the guard rails a real loop needs:
- a STEP LIMIT (max 8 model calls) so a confused model can't loop forever;
- a TIMEOUT for the whole turn, because the shopper is waiting;
- a TRACE of every step (model call, tool, input, output, latency, tokens);
- the stop reasons that are NOT "done": refusal, max_tokens (never run a tool whose
  input may be cut off), and hitting the limits;
- tool calls answered in ONE user message, each matched by its tool_use_id.

It is a generator of events, so the caller can stream text to the browser while it
runs. The last event is {"type": "loop_end", ...} with everything the caller needs.
"""

import json
import logging
import time
from collections.abc import Callable, Iterator

from agent import llm, tools
from agent.pricing import estimate_cost_usd

log = logging.getLogger("agent.trace")

MAX_STEPS = 8
TURN_TIMEOUT_S = 90.0


def run_loop(
    open_stream: Callable,
    params: dict,
    messages: list[dict],
    ctx: tools.ToolContext,
    max_steps: int = MAX_STEPS,
    timeout_s: float = TURN_TIMEOUT_S,
) -> Iterator[dict]:
    """Run one agent turn. `params` holds model, system, max_tokens, output_config, ..."""
    started = time.perf_counter()
    added: list[dict] = []  # new messages this turn: assistant steps and tool results
    trace: list[dict] = []
    final = None
    end = "step_limit"
    first_token_s = None

    for step in range(1, max_steps + 1):
        remaining = timeout_s - (time.perf_counter() - started)
        if remaining <= 0:
            end = "timeout"
            break

        # 1. Ask the model. It sees the whole conversation plus this turn's steps so far.
        t0, t0_ns = time.perf_counter(), time.time_ns()
        with open_stream(
            **params,
            tools=tools.definitions(ctx),
            messages=messages + added,
            timeout=max(remaining, 5.0),
        ) as stream:
            request_id = llm.request_id_from(stream.response.headers)
            for text in stream.text_stream:
                if first_token_s is None:
                    first_token_s = round(time.perf_counter() - started, 2)
                yield {"type": "delta", "text": text}
            final = stream.get_final_message()
        usage = final.usage
        context = (
            usage.input_tokens
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        )
        model_step = {
            "step": step,
            "kind": "model",
            "stop_reason": final.stop_reason,
            "latency_s": round(time.perf_counter() - t0, 2),
            "context_tokens": context,
            "output_tokens": usage.output_tokens,
            "cost_usd": estimate_cost_usd(usage, final.model, params["model"]),
            "model": final.model,
            "request_id": request_id,
            "started_ns": t0_ns,  # Phase 8: for tracing spans
        }
        trace.append(model_step)
        log.info(json.dumps(model_step))
        yield {"type": "step", **model_step}

        # 2. Decide what the stop reason means.
        if final.stop_reason == "refusal":
            end = "refusal"
            break
        if final.stop_reason == "max_tokens":
            # A tool_use block cut off here may have half an input: never run it.
            end = "max_tokens"
            break

        content = [b.model_dump(mode="json", exclude_none=True) for b in final.content]
        added.append({"role": "assistant", "content": content})
        calls = [b for b in final.content if b.type == "tool_use"]
        if final.stop_reason != "tool_use" or not calls:
            end = "done"
            break

        # 3. Run every tool the model asked for (it may ask for several at once),
        #    and answer them all in ONE user message, matched by tool_use_id.
        results = []
        for call in calls:
            yield {"type": "tool_call", "step": step, "name": call.name, "input": call.input}
            t1, t1_ns = time.perf_counter(), time.time_ns()
            try:
                output, is_error = tools.execute(ctx, call.name, call.input)
            except Exception as e:  # a bug or outage in OUR code: tell the model, keep going
                output = tools.error(
                    "tool_crashed",
                    f"{type(e).__name__}: {e}",
                    "Apologise and offer to connect a support agent.",
                )
                is_error = True
            tool_step = {
                "step": step,
                "kind": "tool",
                "name": call.name,
                "input": call.input,
                "output": output,
                "is_error": is_error,
                "latency_s": round(time.perf_counter() - t1, 3),
                "started_ns": t1_ns,
            }
            trace.append(tool_step)
            log.info(json.dumps(tool_step, default=str))
            yield {"type": "tool_result", **tool_step}
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(output, ensure_ascii=False, default=str),
                    **({"is_error": True} if is_error else {}),
                }
            )
        added.append({"role": "user", "content": results})

    yield {
        "type": "loop_end",
        "end": end,  # done | step_limit | timeout | refusal | max_tokens
        "final": final,
        "added": added,
        "trace": trace,
        "steps": sum(1 for s in trace if s["kind"] == "model"),
        "latency_s": round(time.perf_counter() - started, 2),
        "first_token_s": first_token_s,  # when the shopper saw the first word
    }
