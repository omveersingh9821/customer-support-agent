"""Tracing with OpenTelemetry: one span per turn, a child span per model call and tool call.

    turn (seller, conversation, turn, end, tokens, ₹, guard labels, handoff)
     ├── model.call   (model, tokens in/out, cost, stop reason, request id)
     ├── tool.verify_customer  (error?, latency)
     ├── model.call
     └── tool.get_order ...

Spans are built AFTER the turn from the trace we already keep (each step has its start
time and latency), so tracing can never slow down or break a reply. Where they go:

    OTEL_EXPORTER_OTLP_ENDPOINT=https://...   any OpenTelemetry backend (Langfuse, Jaeger,
                                              Grafana Tempo, Honeycomb ...) over OTLP/HTTP
    (unset)                                   nowhere; MongoDB `traces` is still the record

Inputs and outputs are NOT put on spans (they're personal data); only names, numbers and
flags. The full, PII-masked step data stays in MongoDB for replay.
"""

import os
from functools import lru_cache

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter


@lru_cache(maxsize=1)
def provider(exporter: SpanExporter | None = None) -> TracerProvider | None:
    if exporter is None:
        if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
            return None
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()  # reads the endpoint and headers from OTEL_* env vars
    tp = TracerProvider(resource=Resource.create({"service.name": "seller-support-agent"}))
    tp.add_span_processor(BatchSpanProcessor(exporter))
    return tp


def export_turn(
    conversation: dict, turn: int, result: dict, extra: dict | None = None, tp=None
) -> None:
    """Turn one finished turn's trace into spans. Never raises."""
    try:
        tp = tp or provider()
        if tp is None:
            return
        tracer = tp.get_tracer("support.agent")
        steps = [s for s in result.get("trace", []) if s.get("started_ns")]
        if not steps:
            return
        start = min(s["started_ns"] for s in steps)
        end = max(s["started_ns"] + int(s.get("latency_s", 0) * 1e9) for s in steps)
        models = [s for s in steps if s["kind"] == "model"]
        attrs = {
            "seller.id": conversation["seller_id"],
            "conversation.id": conversation["conversation_id"],
            "turn": turn,
            "turn.end": result.get("end", ""),
            "turn.model_calls": len(models),
            "turn.tool_calls": sum(1 for s in steps if s["kind"] == "tool"),
            "tokens.input": sum(s.get("context_tokens", 0) for s in models),
            "tokens.output": sum(s.get("output_tokens", 0) for s in models),
            "cost.usd": sum(s.get("cost_usd") or 0 for s in models),
            **{k: v for k, v in (extra or {}).items() if v is not None},
        }
        root = tracer.start_span("turn", attributes=attrs, start_time=start)
        ctx = trace.set_span_in_context(root)
        for s in steps:
            stop = s["started_ns"] + int(s.get("latency_s", 0) * 1e9)
            if s["kind"] == "model":
                span = tracer.start_span(
                    "model.call",
                    context=ctx,
                    start_time=s["started_ns"],
                    attributes={
                        "gen_ai.request.model": s.get("model") or "",
                        "gen_ai.usage.input_tokens": s.get("context_tokens", 0),
                        "gen_ai.usage.output_tokens": s.get("output_tokens", 0),
                        "cost.usd": s.get("cost_usd") or 0.0,
                        "stop_reason": s.get("stop_reason") or "",
                        "request.id": s.get("request_id") or "",
                    },
                )
            else:
                span = tracer.start_span(
                    f"tool.{s['name']}",
                    context=ctx,
                    start_time=s["started_ns"],
                    attributes={"tool.name": s["name"], "tool.error": bool(s.get("is_error"))},
                )
            span.end(end_time=stop)
        root.end(end_time=end)
    except Exception:  # noqa: BLE001 - tracing must never break a reply
        return
