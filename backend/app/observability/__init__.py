"""Observability primitives (W3C trace context & OpenTelemetry GenAI spans)."""

from app.observability.tracing import (
    TRACES_KEY,
    TRACES_MAX,
    GenAISpan,
    TraceContext,
    bind_trace_context,
    clear_trace_context,
    current_trace_context,
    current_traceparent,
    format_traceparent,
    genai_span,
    get_recent_traces,
    inject_trace_headers,
    new_trace_context,
    parse_traceparent,
    record_genai_span,
)

__all__ = [
    "TRACES_KEY",
    "TRACES_MAX",
    "GenAISpan",
    "TraceContext",
    "bind_trace_context",
    "clear_trace_context",
    "current_trace_context",
    "current_traceparent",
    "format_traceparent",
    "genai_span",
    "get_recent_traces",
    "inject_trace_headers",
    "new_trace_context",
    "parse_traceparent",
    "record_genai_span",
]
