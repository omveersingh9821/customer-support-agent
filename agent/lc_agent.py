"""The same WISMO agent, rebuilt with LangChain's `create_agent` (Phase 2, step 6).

Compare with agent/loop.py. What create_agent does for us at each step:

  1. "model" node: sends system prompt + messages + tool schemas to ChatAnthropic.
  2. If the AIMessage has tool_calls -> "tools" node runs each tool and appends a
     ToolMessage per call (matched by tool_call_id). Then back to step 1.
  3. If there are no tool_calls -> the run ends; the last AIMessage is the reply.
  Middleware wraps the steps: ModelCallLimitMiddleware is our "max 8 steps".
  The checkpointer keeps each thread's messages between turns (our MongoDB history).

The tools are the SAME functions as the hand-written loop (agent/tools.py). The
verified customer lives in ToolRuntime.context, which the model cannot see or set,
exactly like ToolContext in our loop.
"""

import json
import os
import uuid
from dataclasses import dataclass
from types import SimpleNamespace

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_anthropic import ChatAnthropic
from langgraph.checkpoint.memory import InMemorySaver

from agent import llm, tools
from agent.pricing import estimate_cost_usd
from agent.prompts import render_system_prompt

MAX_MODEL_CALLS = 8


@dataclass
class Context:
    ctx: tools.ToolContext  # per-chat state built by our code, invisible to the model


def _run(runtime: ToolRuntime, name: str, args: dict) -> str:
    output, _ = tools.execute(runtime.context.ctx, name, args)
    return json.dumps(output, ensure_ascii=False, default=str)


# Same names and descriptions as agent/tools.py, so both agents see identical tools.
@tool("verify_customer", description=tools.BY_NAME["verify_customer"].description)
def verify_customer(
    phone: str,
    runtime: ToolRuntime[Context],
    order_id: str | None = None,
    email: str | None = None,
) -> str:
    return _run(
        runtime,
        "verify_customer",
        {
            k: v
            for k, v in {"phone": phone, "order_id": order_id, "email": email}.items()
            if v is not None
        },
    )


@tool("list_orders", description=tools.BY_NAME["list_orders"].description)
def list_orders(runtime: ToolRuntime[Context]) -> str:
    return _run(runtime, "list_orders", {})


@tool("get_order", description=tools.BY_NAME["get_order"].description)
def get_order(order_id: str, runtime: ToolRuntime[Context]) -> str:
    return _run(runtime, "get_order", {"order_id": order_id})


@tool("get_tracking", description=tools.BY_NAME["get_tracking"].description)
def get_tracking(awb: str, runtime: ToolRuntime[Context]) -> str:
    return _run(runtime, "get_tracking", {"awb": awb})


@tool("search_policies", description=tools.BY_NAME["search_policies"].description)
def search_policies(query: str, runtime: ToolRuntime[Context]) -> str:
    return _run(runtime, "search_policies", {"query": query})


LC_TOOLS = [verify_customer, list_orders, get_order, get_tracking, search_policies]


def build_agent(system_prompt: str):
    model = ChatAnthropic(
        model=llm.configured_model(),
        max_tokens=16000,
        effort="low",
        base_url=os.getenv("ANTHROPIC_BASE_URL") or None,  # the LiteLLM gateway
    )
    return create_agent(
        model,
        tools=LC_TOOLS,
        system_prompt=system_prompt,
        middleware=[ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end")],
        context_schema=Context,
        checkpointer=InMemorySaver(),
    )


def _cost_inr(message) -> float:
    meta = message.usage_metadata or {}
    details = meta.get("input_token_details") or {}
    cache_read = details.get("cache_read", 0) or 0
    cache_write = details.get("cache_creation", 0) or 0
    usage = SimpleNamespace(
        input_tokens=meta.get("input_tokens", 0) - cache_read - cache_write,
        output_tokens=meta.get("output_tokens", 0),
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    )
    model = (message.response_metadata or {}).get("model_name", "")
    usd = estimate_cost_usd(usage, model, llm.configured_model())
    return (usd or 0.0) * llm.usd_to_inr()


def run_chat(db, turns: list[str], seller_id: str = "desi-threads") -> list[dict]:
    """Run a multi-turn chat; same result shape as the eval runner's loop engine."""
    seller = db.sellers.find_one({"seller_id": seller_id}, {"_id": 0})
    agent = build_agent(render_system_prompt(seller))
    context = Context(ctx=tools.ToolContext(db=db, seller_id=seller_id))
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    out, seen = [], 0
    for text in turns:
        state = agent.invoke(
            {"messages": [{"role": "user", "content": text}]}, config=config, context=context
        )
        new = state["messages"][seen:]
        seen = len(state["messages"])
        ai = [m for m in new if m.type == "ai"]
        tool_msgs = [m for m in new if m.type == "tool"]
        trace = []
        for m in new:
            if m.type == "ai":
                trace.append(
                    {
                        "kind": "model",
                        "tool_calls": [c["name"] for c in m.tool_calls],
                        "usage": m.usage_metadata,
                    }
                )
            elif m.type == "tool":
                trace.append({"kind": "tool", "name": m.name, "output": m.content})
        last = ai[-1] if ai else None
        out.append(
            {
                "user": text,
                "reply": last.text if last is not None else "",
                "tools": [m.name for m in tool_msgs],
                "trace": trace,
                "cost_inr": sum(_cost_inr(m) for m in ai),
                "steps": len(ai),
                # If the call limit stopped it mid-task, the last message still asks for tools.
                "end": "step_limit" if last is not None and last.tool_calls else "done",
            }
        )
    return out
