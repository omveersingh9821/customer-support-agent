"""The same WISMO agent, rebuilt with LangChain's `create_agent` (Phase 2, step 6).

Compare with agent/loop.py. What create_agent does for us at each step:

  1. "model" node: sends system prompt + messages + tool schemas to ChatAnthropic.
  2. If the AIMessage has tool_calls -> "tools" node runs each tool and appends a
     ToolMessage per call (matched by tool_call_id). Then back to step 1.
  3. If there are no tool_calls -> the run ends; the last AIMessage is the reply.
  Middleware wraps the steps: ModelCallLimitMiddleware is our "max 8 steps".
  The checkpointer keeps each thread's messages between turns (our MongoDB history).

The tools are the SAME as the hand-written loop's: since Phase 4 they are discovered
from the seller's MCP servers and every call goes through agent/tools.execute, so the
host policy (verification, hidden customer_id, AWB provenance) applies to both agents.

Why not LangChain's own `langchain.mcp.MCPAdapter`? It turns each server tool into a
LangChain tool with the server's RAW schema, customer_id included, so the model could
choose whose orders to read. The host policy has to sit between the model and MCP.
"""

import json
import os
import uuid
from types import SimpleNamespace

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver

from agent import llm, tools
from agent.pricing import estimate_cost_usd
from agent.prompts import render_system_prompt

MAX_MODEL_CALLS = 8


def langchain_tools(ctx: tools.ToolContext) -> list[StructuredTool]:
    """One LangChain tool per discovered tool. The ToolContext is captured here, in our
    code: the model only ever sees name, description and the (host-filtered) schema."""

    def make(definition: dict) -> StructuredTool:
        name = definition["name"]

        def run(**kwargs) -> str:
            args = {k: v for k, v in kwargs.items() if v is not None}
            output, _ = tools.execute(ctx, name, args)
            return json.dumps(output, ensure_ascii=False, default=str)

        return StructuredTool.from_function(
            func=run,
            name=name,
            description=definition["description"],
            args_schema=definition["input_schema"],
        )

    return [make(d) for d in tools.definitions(ctx)]


def build_agent(system_prompt: str, ctx: tools.ToolContext):
    model = ChatAnthropic(
        model=llm.configured_model(),
        max_tokens=16000,
        effort="low",
        base_url=os.getenv("ANTHROPIC_BASE_URL") or None,  # the LiteLLM gateway
    )
    return create_agent(
        model,
        tools=langchain_tools(ctx),
        system_prompt=system_prompt,
        middleware=[ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end")],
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
    agent = build_agent(render_system_prompt(seller), tools.ToolContext(db=db, seller_id=seller_id))
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    out, seen = [], 0
    for text in turns:
        state = agent.invoke({"messages": [{"role": "user", "content": text}]}, config=config)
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
