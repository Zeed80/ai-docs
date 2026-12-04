"""W3C Trace Context propagation and OpenTelemetry GenAI span recording."""

from __future__ import annotations

import json
import re
import secrets
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger()

TRACES_KEY = "ai_telemetry:traces"
TRACES_MAX = 200

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16

_trace_ctx: ContextVar[TraceContext | None] = ContextVar("aiw_trace_context", default=None)


@dataclass(frozen=True)
class TraceContext:
    """W3C Trace Context (`00-<trace_id>-<span_id>-<trace_flags>`)."""

    trace_id: str
    span_id: str
    trace_flags: str = "01"
    parent_span_id: str | None = None


def parse_traceparent(header: str | None) -> TraceContext | None:
    """Parse a W3C ``traceparent`` header; return ``None`` if invalid."""
    if not header or not isinstance(header, str):
        return None
    m = _TRACEPARENT_RE.fullmatch(header.strip().lower())
    if m is None:
        return None
    trace_id, span_id, flags = m.group(1), m.group(2), m.group(3)
    if trace_id == _ZERO_TRACE_ID or span_id == _ZERO_SPAN_ID:
        return None
    return TraceContext(trace_id=trace_id, span_id=span_id, trace_flags=flags)


def format_traceparent(ctx: TraceContext) -> str:
    """Format a ``TraceContext`` as a W3C ``traceparent`` header value."""
    return f"00-{ctx.trace_id}-{ctx.span_id}-{ctx.trace_flags}"


def new_trace_context(parent: TraceContext | None = None) -> TraceContext:
    """Create a new root ``TraceContext`` or a child span sharing ``parent.trace_id``."""
    span_id = secrets.token_hex(8)
    if parent is not None:
        return TraceContext(
            trace_id=parent.trace_id,
            span_id=span_id,
            trace_flags=parent.trace_flags,
            parent_span_id=parent.span_id,
        )
    return TraceContext(
        trace_id=secrets.token_hex(16),
        span_id=span_id,
        trace_flags="01",
    )


def bind_trace_context(
    ctx: TraceContext | None = None,
    *,
    traceparent: str | None = None,
    child: bool = False,
) -> TraceContext:
    """Bind a ``TraceContext`` into the current async/thread contextvar."""
    base = ctx if ctx is not None else parse_traceparent(traceparent)
    if base is None:
        resolved = new_trace_context()
    elif child:
        resolved = new_trace_context(base)
    else:
        resolved = base
    _trace_ctx.set(resolved)
    return resolved


def clear_trace_context() -> None:
    """Clear the active ``TraceContext`` from the current contextvar."""
    _trace_ctx.set(None)


def current_trace_context() -> TraceContext | None:
    """Return the active ``TraceContext`` or ``None``."""
    return _trace_ctx.get()


def current_traceparent() -> str | None:
    """Return the W3C ``traceparent`` string for the active context, if any."""
    ctx = _trace_ctx.get()
    return format_traceparent(ctx) if ctx is not None else None


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``headers`` with ``traceparent`` injected when active."""
    out = dict(headers or {})
    tp = current_traceparent()
    if tp and "traceparent" not in {k.lower(): k for k in out}:
        out["traceparent"] = tp
    return out


def _redis():
    from app.utils import redis_client

    return redis_client.get_sync_redis()


def _get_otel_tracer():
    try:
        from opentelemetry import trace as otel_trace

        return otel_trace.get_tracer("ai_workspace.genai")
    except Exception:  # noqa: BLE001
        return None


def _current_request_id() -> str | None:
    try:
        req_id = structlog.contextvars.get_contextvars().get("request_id")
        return str(req_id) if req_id else None
    except Exception:  # noqa: BLE001
        return None


def _persist_trace_record(record: dict[str, Any]) -> None:
    try:
        r = _redis()
        pipe = r.pipeline()
        pipe.lpush(TRACES_KEY, json.dumps(record, ensure_ascii=False))
        pipe.ltrim(TRACES_KEY, 0, TRACES_MAX - 1)
        pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.debug("genai_trace_persist_failed", error=str(exc))


def _build_genai_attributes(
    *,
    operation: str,
    system: str,
    model: str,
    task: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "gen_ai.system": system,
        "gen_ai.operation.name": operation,
        "gen_ai.request.model": model,
    }
    if input_tokens is not None:
        attrs["gen_ai.usage.input_tokens"] = int(input_tokens)
    if output_tokens is not None:
        attrs["gen_ai.usage.output_tokens"] = int(output_tokens)
    if cache_read_tokens is not None:
        attrs["gen_ai.usage.cache_read_input_tokens"] = int(cache_read_tokens)
    if cache_creation_tokens is not None:
        attrs["gen_ai.usage.cache_creation_input_tokens"] = int(cache_creation_tokens)
    if task:
        attrs["aiw.task"] = task
    eff_req_id = request_id or _current_request_id()
    if eff_req_id:
        attrs["aiw.request_id"] = eff_req_id
    if extra:
        attrs.update(extra)
    return attrs


@dataclass
class GenAISpan:
    """Mutable handle yielded by :func:`genai_span` to record token usage."""

    operation: str
    system: str
    model: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    def set_attribute(self, key: str, value: Any) -> None:
        if value is not None:
            self.attributes[key] = value

    def set_usage(
        self,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_creation_tokens: int | None = None,
    ) -> None:
        if input_tokens is not None:
            self.attributes["gen_ai.usage.input_tokens"] = int(input_tokens)
        if output_tokens is not None:
            self.attributes["gen_ai.usage.output_tokens"] = int(output_tokens)
        if cache_read_tokens is not None:
            self.attributes["gen_ai.usage.cache_read_input_tokens"] = int(cache_read_tokens)
        if cache_creation_tokens is not None:
            self.attributes["gen_ai.usage.cache_creation_input_tokens"] = int(cache_creation_tokens)


def record_genai_span(
    *,
    operation: str = "chat",
    system: str,
    model: str,
    task: str | None = None,
    latency_ms: int = 0,
    ok: bool = True,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
    error: str | None = None,
    request_id: str | None = None,
    extra_attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a completed OpenTelemetry GenAI span in Redis and OTel (if installed)."""
    parent_ctx = current_trace_context()
    span_ctx = new_trace_context(parent_ctx)
    span_name = f"{operation} {model}".strip()
    attributes = _build_genai_attributes(
        operation=operation,
        system=system,
        model=model,
        task=task,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        request_id=request_id,
        extra=extra_attributes,
    )

    tracer = _get_otel_tracer()
    if tracer is not None:
        try:
            with tracer.start_as_current_span(span_name) as otel_span:
                for key, val in attributes.items():
                    otel_span.set_attribute(key, val)
        except Exception as exc:  # noqa: BLE001
            logger.debug("otel_span_proxy_failed", error=str(exc))

    record = {
        "ts": int(time.time()),
        "trace_id": span_ctx.trace_id,
        "span_id": span_ctx.span_id,
        "parent_span_id": span_ctx.parent_span_id,
        "name": span_name,
        "latency_ms": max(0, int(latency_ms)),
        "ok": bool(ok),
        "error": (error or "")[:200] if error else None,
        "attributes": attributes,
    }
    _persist_trace_record(record)
    return record


@contextmanager
def genai_span(
    operation: str,
    *,
    system: str,
    model: str,
    task: str | None = None,
):
    """Context manager creating a GenAI child span and persisting it on exit."""
    parent_ctx = current_trace_context()
    child_ctx = new_trace_context(parent_ctx)
    token = _trace_ctx.set(child_ctx)

    attrs = _build_genai_attributes(
        operation=operation,
        system=system,
        model=model,
        task=task,
    )
    span = GenAISpan(
        operation=operation,
        system=system,
        model=model,
        trace_id=child_ctx.trace_id,
        span_id=child_ctx.span_id,
        parent_span_id=child_ctx.parent_span_id,
        attributes=attrs,
    )
    span_name = f"{operation} {model}".strip()
    tracer = _get_otel_tracer()
    otel_cm = tracer.start_as_current_span(span_name) if tracer is not None else nullcontext(None)

    started = time.perf_counter()
    ok = True
    error_text: str | None = None
    try:
        with otel_cm as otel_span:
            try:
                yield span
            except Exception as exc:
                ok = False
                error_text = str(exc) or exc.__class__.__name__
                raise
            finally:
                if otel_span is not None:
                    try:
                        for key, val in span.attributes.items():
                            otel_span.set_attribute(key, val)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("otel_span_attr_failed", error=str(exc))
    finally:
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        _trace_ctx.reset(token)
        record = {
            "ts": int(time.time()),
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id,
            "name": span_name,
            "latency_ms": latency_ms,
            "ok": ok,
            "error": (error_text or "")[:200] if error_text else None,
            "attributes": dict(span.attributes),
        }
        _persist_trace_record(record)


def get_recent_traces(limit: int = 50) -> list[dict[str, Any]]:
    """Return up to ``limit`` most recent GenAI trace records from Redis."""
    capped = max(1, min(int(limit), TRACES_MAX))
    try:
        raw_items = _redis().lrange(TRACES_KEY, 0, capped - 1) or []
    except Exception as exc:  # noqa: BLE001
        logger.debug("genai_trace_read_failed", error=str(exc))
        return []
    out: list[dict[str, Any]] = []
    for raw in raw_items:
        try:
            text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                out.append(parsed)
        except Exception:  # noqa: BLE001
            continue
    return out
