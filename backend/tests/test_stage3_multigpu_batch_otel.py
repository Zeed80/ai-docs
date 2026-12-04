"""Tests for Stage 3C: Multi-GPU per-device locks, Cloud Batch API (-50%), and W3C/OTel tracing."""

from __future__ import annotations

import json
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
import structlog
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.ai import gpu_lock, gpu_runtime, provider_registry, telemetry
from app.ai.cloud_spend_guard import (
    AICloudBudgetExceededError,
    get_today_cloud_spend_usd,
    record_cloud_spend_usd,
    reset_cloud_spend_for_tests,
)
from app.ai.model_registry import ModelRegistry
from app.ai.providers.batch_api import (
    BatchRequestItem,
    BatchResultItem,
    BatchStatus,
    CloudBatchClient,
    enforce_batch_policy,
    record_batch_settlement_cost,
)
from app.ai.router import AIGpuBusyError, AIRouter
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    AIUsage,
    ChatMessage,
    Modality,
    ModelCapability,
    ProviderKind,
)
from app.middleware.security import SecurityHeadersMiddleware
from app.observability import tracing
from app.tasks import celery_app as celery_module
from app.tasks.gpu_lock import gpu_single_flight
from app.utils import redis_client


@pytest.fixture(autouse=True)
def _clean_state():
    reset_cloud_spend_for_tests()
    tracing.clear_trace_context()
    structlog.contextvars.clear_contextvars()
    yield
    reset_cloud_spend_for_tests()
    tracing.clear_trace_context()
    structlog.contextvars.clear_contextvars()


# ── 1. Multi-GPU Per-Device Lock ─────────────────────────────────────────────


def test_resolved_provider_gpu_device_id_and_url_resolution(monkeypatch):
    cloud = provider_registry.ResolvedProvider(
        kind=ProviderKind.ANTHROPIC,
        base_url="https://api.anthropic.com",
        is_local=False,
    )
    assert cloud.gpu_device_id is None

    default_local = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama:11434",
        is_local=True,
    )
    assert default_local.gpu_device_id == 0

    gpu1 = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-gpu1:11434/v1/",
        is_local=True,
        extra={"gpu_device": "1"},
    )
    assert gpu1.gpu_device_id == 1

    for raw in ("cpu", "CPU", "none", "None", -1, "-1"):
        cpu_node = provider_registry.ResolvedProvider(
            kind=ProviderKind.OLLAMA,
            base_url="http://ollama-cpu:11434",
            is_local=True,
            extra={"gpu_device": raw},
        )
        assert cpu_node.gpu_device_id is None

    bad_node = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-bad:11434",
        is_local=True,
        extra={"gpu_device": -2},
    )
    with pytest.raises(ValueError):
        _ = bad_node.gpu_device_id

    monkeypatch.setattr(
        provider_registry,
        "list_instances",
        lambda kind: [default_local, gpu1] if kind == ProviderKind.OLLAMA else [],
    )
    assert (
        provider_registry.resolve_gpu_device_for_url(
            ProviderKind.OLLAMA, "HTTP://OLLAMA-GPU1:11434/V1/"
        )
        == 1
    )
    assert provider_registry.resolve_gpu_device_for_url("ollama", "http://unlisted:11434") == 0
    assert (
        provider_registry.resolve_gpu_device_for_url(
            ProviderKind.ANTHROPIC, "https://api.anthropic.com"
        )
        is None
    )


def test_gpu_runtime_per_device_isolation(monkeypatch):
    assert gpu_runtime._owner_key(0) == gpu_runtime.OWNER_KEY
    assert gpu_runtime._owner_key(1) == f"{gpu_runtime.OWNER_KEY}:gpu1"

    gpu0 = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-gpu0:11434",
        is_local=True,
    )
    gpu1 = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-gpu1:11434",
        is_local=True,
        extra={"gpu_device": 1},
    )
    cpu_node = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-cpu:11434",
        is_local=True,
        extra={"gpu_device": "cpu"},
    )
    monkeypatch.setattr(
        provider_registry,
        "list_instances",
        lambda kind: [gpu0, gpu1, cpu_node] if kind == ProviderKind.OLLAMA else [],
    )
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda url: url == gpu0.base_url)

    gpu_runtime.set_owner(gpu_runtime.STRATA, device_id=0)
    assert gpu_runtime.current_owner(device_id=0) == gpu_runtime.STRATA
    assert gpu_runtime.current_owner(device_id=1) == gpu_runtime.OLLAMA

    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable):
        gpu_runtime.check_call("ollama", gpu0.base_url)

    # GPU #1 and CPU node stay usable while GPU #0 holds Strata.
    gpu_runtime.check_call("ollama", gpu1.base_url)
    gpu_runtime.check_call("ollama", gpu1.base_url, device_id=1)
    gpu_runtime.check_call("ollama", cpu_node.base_url)
    gpu_runtime.check_call("ollama", gpu0.base_url, device_id=None)

    # Switching GPU #1 to Strata blocks GPU #1 only when switched.
    gpu_runtime.set_owner(gpu_runtime.STRATA, device_id=1)
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable):
        gpu_runtime.check_call("ollama", gpu1.base_url, device_id=1)


def test_gpu_lock_and_single_flight_per_device():
    assert gpu_lock.acquire("run-gpu0", device_id=0) is True
    assert gpu_lock.is_locked(device_id=0) is True
    assert gpu_lock.is_locked(device_id=1) is False

    # Device 1 lock is independent from device 0.
    assert gpu_lock.acquire("run-gpu1", device_id=1) is True
    assert gpu_lock.holder(device_id=0) == {"run_id": "run-gpu0"}
    assert gpu_lock.holder(device_id=1) == {"run_id": "run-gpu1"}
    assert gpu_lock.refresh("run-gpu1", device_id=1) is True
    gpu_lock.release("run-gpu1", device_id=1)
    assert gpu_lock.is_locked(device_id=1) is False
    assert gpu_lock.is_locked(device_id=0) is True

    # Single-flight lock on GPU #1 is independent of GPU #0 lane.
    r = redis_client.get_sync_redis()
    r.set("gpu:single_flight", "busy-on-gpu0", ex=60)
    with gpu_single_flight("cad-vlm", device_id=1):
        assert r.get("gpu:single_flight:gpu1") is not None
    assert r.get("gpu:single_flight:gpu1") is None
    assert r.get("gpu:single_flight") == "busy-on-gpu0"


def test_airouter_enforce_policy_and_check_call_multigpu(monkeypatch):
    registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
    router = AIRouter(registry)
    model = ModelCapability(
        name="qwen3-vl-local",
        provider=ProviderKind.OLLAMA,
        provider_model="qwen3-vl:8b",
        modalities=[Modality.VISION],
        local_only=True,
    )
    req = AIRequest(
        task=AITask.DRAWING_ANALYSIS_VLM,
        messages=[ChatMessage(role="user", content="inspect")],
    )

    gpu0 = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-gpu0:11434",
        is_local=True,
    )
    gpu1 = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-gpu1:11434",
        is_local=True,
        extra={"gpu_device": 1},
    )
    cpu_node = provider_registry.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-cpu:11434",
        is_local=True,
        extra={"gpu_device": "cpu"},
    )

    assert gpu_lock.acquire("lora-0", device_id=0) is True
    with pytest.raises(AIGpuBusyError):
        router._enforce_policy(req, model, resolved=gpu0)

    # Both GPU #1 and CPU node bypass GPU #0's LoRA training lock.
    router._enforce_policy(req, model, resolved=gpu1)
    router._enforce_policy(req, model, resolved=cpu_node)

    # check_call integration when GPU #0 holds Strata and GPU #1 is free.
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda url: url == gpu0.base_url)
    gpu_runtime.set_owner(gpu_runtime.STRATA, device_id=0)
    gpu_runtime.check_call(
        "ollama", gpu1.base_url, model.provider_model, device_id=gpu1.gpu_device_id
    )
    gpu_runtime.check_call(
        "ollama", cpu_node.base_url, model.provider_model, device_id=cpu_node.gpu_device_id
    )


# ── 2. Cloud Batch API (-50% async lane) ─────────────────────────────────────


def test_enforce_batch_policy_confidential_and_spend_guard(monkeypatch):
    with pytest.raises(PermissionError):
        enforce_batch_policy(AITask.INVOICE_OCR, cloud_override=False)

    # Explicit cloud_override allows confidential task if spend is under cap.
    enforce_batch_policy(AITask.INVOICE_OCR, cloud_override=True)
    enforce_batch_policy(AITask.ORCHESTRATOR_PLANNING)

    monkeypatch.setattr(
        "app.ai.agent_config.get_builtin_agent_config",
        lambda: SimpleNamespace(max_daily_cloud_cost_usd=1.0),
    )
    record_cloud_spend_usd(1.25)
    with pytest.raises(AICloudBudgetExceededError):
        enforce_batch_policy(AITask.ORCHESTRATOR_PLANNING)


@pytest.mark.asyncio
async def test_cloud_batch_client_anthropic_lifecycle():
    seen_requests: list[tuple[str, str, dict, dict | None]] = []
    jsonl_body = "\n".join(
        [
            json.dumps(
                {
                    "custom_id": "item-1",
                    "result": {
                        "type": "succeeded",
                        "message": {
                            "content": [{"type": "text", "text": "Batch answer 1"}],
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 200,
                                "cache_creation_input_tokens": 50,
                                "output_tokens": 40,
                            },
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": "item-2",
                    "result": {
                        "type": "errored",
                        "error": {"type": "invalid_request_error", "message": "bad prompt"},
                    },
                }
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen_requests.append((request.method, str(request.url), dict(request.headers), body))
        if request.method == "POST" and request.url.path == "/v1/messages/batches":
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_123",
                    "processing_status": "in_progress",
                    "created_at": "2026-12-03T10:00:00Z",
                    "request_counts": {"processing": 2, "succeeded": 0, "errored": 0},
                },
            )
        if request.method == "GET" and request.url.path == "/v1/messages/batches/msgbatch_123":
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_123",
                    "processing_status": "ended",
                    "results_url": "https://api.anthropic.com/v1/messages/batches/msgbatch_123/results",
                    "request_counts": {"processing": 0, "succeeded": 1, "errored": 1},
                },
            )
        if request.method == "GET" and request.url.path.endswith("/results"):
            return httpx.Response(200, text=jsonl_body)
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            return httpx.Response(
                200,
                json={
                    "id": "msgbatch_123",
                    "processing_status": "ended",
                    "request_counts": {"canceled": 2, "succeeded": 0},
                },
            )
        return httpx.Response(404)

    client = CloudBatchClient(
        "anthropic",
        api_key="ant-key",
        prompt_cache=True,
        transport=httpx.MockTransport(handler),
    )
    items = [
        BatchRequestItem(
            custom_id="item-1",
            model="claude-sonnet-4-5-20250929",
            system="You are an engineer.",
            messages=[{"role": "user", "content": "Summarize spec"}],
        )
    ]

    handle = await client.submit_batch(items, task=AITask.ORCHESTRATOR_PLANNING)
    assert handle.batch_id == "msgbatch_123"
    assert handle.status == BatchStatus.IN_PROGRESS

    submit_headers = seen_requests[0][2]
    submit_payload = seen_requests[0][3]
    assert submit_headers["anthropic-version"] == "2023-06-01"
    assert submit_headers["x-api-key"] == "ant-key"
    assert submit_payload["requests"][0]["params"]["system"][0]["cache_control"] == {
        "type": "ephemeral"
    }

    polled = await client.get_batch_status("msgbatch_123")
    assert polled.status == BatchStatus.SUCCEEDED
    assert polled.results_url is not None

    results = await client.fetch_batch_results(polled)
    assert len(results) == 2
    assert results[0].custom_id == "item-1"
    assert results[0].ok is True
    assert results[0].text == "Batch answer 1"
    assert results[0].usage["input_tokens"] == 350
    assert results[0].usage["cache_read_input_tokens"] == 200
    assert results[0].usage["cache_creation_input_tokens"] == 50
    assert results[0].usage["output_tokens"] == 40
    assert results[1].ok is False
    assert "bad prompt" in (results[1].error or "")

    canceled = await client.cancel_batch("msgbatch_123")
    assert canceled.status == BatchStatus.CANCELED


@pytest.mark.asyncio
async def test_cloud_batch_client_openai_lifecycle():
    seen: list[tuple[str, str]] = []
    output_jsonl = "\n".join(
        [
            json.dumps(
                {
                    "custom_id": "row-1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [{"message": {"content": "OpenAI batch ok"}}],
                            "usage": {
                                "prompt_tokens": 500,
                                "completion_tokens": 25,
                                "prompt_tokens_details": {"cached_tokens": 200},
                            },
                        },
                    },
                    "error": None,
                }
            ),
            json.dumps(
                {
                    "custom_id": "row-2",
                    "response": {"status_code": 429, "body": {}},
                    "error": {"message": "rate limit"},
                }
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/files":
            assert b'purpose"\r\n\r\nbatch' in request.content or b"batch" in request.content
            return httpx.Response(200, json={"id": "file_in_1"})
        if request.method == "POST" and request.url.path == "/v1/batches":
            payload = json.loads(request.content.decode())
            assert payload["input_file_id"] == "file_in_1"
            assert payload["endpoint"] == "/v1/chat/completions"
            assert payload["completion_window"] == "24h"
            return httpx.Response(
                200,
                json={
                    "id": "batch_oai_1",
                    "status": "validating",
                    "request_counts": {"total": 1},
                },
            )
        if request.method == "GET" and request.url.path == "/v1/batches/batch_oai_1":
            return httpx.Response(
                200,
                json={
                    "id": "batch_oai_1",
                    "status": "completed",
                    "output_file_id": "file_out_1",
                    "request_counts": {"total": 2, "completed": 2},
                },
            )
        if request.method == "GET" and request.url.path == "/v1/files/file_out_1/content":
            return httpx.Response(200, text=output_jsonl)
        if request.method == "POST" and request.url.path == "/v1/batches/batch_oai_1/cancel":
            return httpx.Response(200, json={"id": "batch_oai_1", "status": "cancelled"})
        return httpx.Response(404)

    client = CloudBatchClient(
        "openai",
        api_key="oai-key",
        transport=httpx.MockTransport(handler),
    )
    items = [
        BatchRequestItem(
            custom_id="row-1",
            model="gpt-4o",
            system="Be concise",
            messages=[{"role": "user", "content": "Hello"}],
        )
    ]

    handle = await client.submit_batch(items)
    assert handle.batch_id == "batch_oai_1"
    assert handle.status == BatchStatus.SUBMITTED

    polled = await client.get_batch_status("batch_oai_1")
    assert polled.status == BatchStatus.SUCCEEDED
    assert polled.output_file_id == "file_out_1"

    results = await client.fetch_batch_results(polled)
    assert len(results) == 2
    assert results[0].ok is True
    assert results[0].text == "OpenAI batch ok"
    assert results[0].usage["input_tokens"] == 500
    assert results[0].usage["output_tokens"] == 25
    assert results[0].usage["cache_read_input_tokens"] == 200
    assert results[1].ok is False
    assert "rate limit" in (results[1].error or "")

    canceled = await client.cancel_batch("batch_oai_1")
    assert canceled.status == BatchStatus.CANCELED
    assert ("POST", "/v1/files") in seen
    assert ("POST", "/v1/batches") in seen


def test_record_batch_settlement_cost_applies_50_percent_discount(monkeypatch):
    # Pin the tariff so the test does not depend on model_registry.yaml contents:
    # $0.003/1k in, $0.015/1k out. For 1000 uncached input + 1000 output:
    from types import SimpleNamespace

    from app.ai import cloud_spend_guard

    monkeypatch.setattr(
        cloud_spend_guard,
        "_lookup_model_pricing",
        lambda _name: SimpleNamespace(cost_per_1k_input=0.003, cost_per_1k_output=0.015),
    )
    # regular = 0.003 + 0.015 = 0.018 USD; 50% batch discount = 0.009 USD.
    results = [
        BatchResultItem(
            custom_id="ok-1",
            ok=True,
            text="done",
            usage={
                "input_tokens": 1000,
                "output_tokens": 1000,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        ),
        BatchResultItem(custom_id="err-1", ok=False, error="boom"),
    ]
    recorded = record_batch_settlement_cost("claude-sonnet-4-5", results)
    assert recorded == pytest.approx(0.009)
    assert get_today_cloud_spend_usd() == pytest.approx(0.009)


# ── 3. W3C traceparent + OpenTelemetry GenAI Spans (OBS-01) ──────────────────


def test_parse_and_format_traceparent_validation():
    header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = tracing.parse_traceparent(header)
    assert ctx is not None
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.span_id == "00f067aa0ba902b7"
    assert ctx.trace_flags == "01"
    assert tracing.format_traceparent(ctx) == header

    assert tracing.parse_traceparent(None) is None
    assert tracing.parse_traceparent("invalid") is None
    assert (
        tracing.parse_traceparent("01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") is None
    )
    assert tracing.parse_traceparent(f"00-{'0' * 32}-00f067aa0ba902b7-01") is None
    assert tracing.parse_traceparent(f"00-4bf92f3577b34da6a3ce929d0e0e4736-{'0' * 16}-01") is None


def test_security_middleware_and_celery_trace_propagation():
    incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    incoming_span_id = "00f067aa0ba902b7"
    incoming_tp = f"00-{incoming_trace_id}-{incoming_span_id}-01"

    captured_in_route: dict = {}

    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/ping")
    async def ping():
        ctx = tracing.current_trace_context()
        assert ctx is not None
        captured_in_route["trace_id"] = ctx.trace_id
        captured_in_route["span_id"] = ctx.span_id
        captured_in_route["parent_span_id"] = ctx.parent_span_id
        captured_in_route["structlog"] = dict(structlog.contextvars.get_contextvars())
        captured_in_route["injected"] = tracing.inject_trace_headers({"X-Test": "1"})

        # Simulate publishing a Celery task from inside the HTTP request.
        celery_headers: dict = {}
        celery_module._propagate_trace_on_publish(headers=celery_headers)
        captured_in_route["celery_headers"] = celery_headers
        return {"ok": True}

    client = TestClient(app)
    resp = client.get(
        "/ping",
        headers={"traceparent": incoming_tp, "X-Request-ID": "req-12345678"},
    )
    assert resp.status_code == 200
    assert captured_in_route["trace_id"] == incoming_trace_id
    assert captured_in_route["span_id"] != incoming_span_id
    assert captured_in_route["parent_span_id"] == incoming_span_id
    assert captured_in_route["structlog"]["trace_id"] == incoming_trace_id
    assert captured_in_route["structlog"]["request_id"] == "req-12345678"
    assert resp.headers["traceparent"].startswith(f"00-{incoming_trace_id}-")

    # Context is cleaned up after HTTP response.
    assert tracing.current_trace_context() is None
    assert structlog.contextvars.get_contextvars() == {}

    # Restore trace context inside Celery worker prerun -> verify -> postrun cleanup.
    fake_task = SimpleNamespace(
        request=SimpleNamespace(headers=captured_in_route["celery_headers"])
    )
    celery_module._restore_trace_on_prerun(task=fake_task)
    worker_ctx = tracing.current_trace_context()
    assert worker_ctx is not None
    assert worker_ctx.trace_id == incoming_trace_id
    assert worker_ctx.parent_span_id == captured_in_route["span_id"]
    assert worker_ctx.span_id != captured_in_route["span_id"]
    worker_log_ctx = structlog.contextvars.get_contextvars()
    assert worker_log_ctx["trace_id"] == incoming_trace_id
    assert worker_log_ctx["request_id"] == "req-12345678"

    celery_module._clear_trace_on_postrun()
    assert tracing.current_trace_context() is None
    assert structlog.contextvars.get_contextvars() == {}


def test_genai_span_router_telemetry_and_otel_proxy(monkeypatch):
    parent = tracing.bind_trace_context(
        tracing.parse_traceparent("00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01")
    )
    structlog.contextvars.bind_contextvars(request_id="req-trace-test")

    # Verify optional OpenTelemetry proxy works cleanly when opentelemetry.trace is present.
    otel_recorded: list[tuple[str, dict]] = []

    class _FakeOtelSpan:
        def __init__(self, name: str):
            self.name = name
            self.attrs: dict = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            otel_recorded.append((self.name, dict(self.attrs)))
            return False

        def set_attribute(self, key: str, value):
            self.attrs[key] = value

    class _FakeTracer:
        def start_as_current_span(self, name: str):
            return _FakeOtelSpan(name)

    fake_otel_pkg = SimpleNamespace(trace=SimpleNamespace(get_tracer=lambda name: _FakeTracer()))
    monkeypatch.setitem(sys.modules, "opentelemetry", fake_otel_pkg)
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", fake_otel_pkg.trace)

    with tracing.genai_span(
        "chat",
        system="anthropic",
        model="claude-sonnet-4-5",
        task="orchestrator_planning",
    ) as span:
        span.set_usage(
            input_tokens=120,
            output_tokens=30,
            cache_read_tokens=80,
            cache_creation_tokens=10,
        )

    assert len(otel_recorded) == 1
    assert otel_recorded[0][0] == "chat claude-sonnet-4-5"
    assert otel_recorded[0][1]["gen_ai.system"] == "anthropic"
    assert otel_recorded[0][1]["gen_ai.usage.input_tokens"] == 120
    assert otel_recorded[0][1]["gen_ai.usage.cache_read_input_tokens"] == 80
    assert otel_recorded[0][1]["aiw.request_id"] == "req-trace-test"

    # AIRouter._record_telemetry records trace_id + cache tokens + GenAI span.
    registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
    router = AIRouter(registry)
    model = ModelCapability(
        name="claude-sonnet-4-5",
        provider=ProviderKind.ANTHROPIC,
        provider_model="claude-sonnet-4-5-20250929",
        modalities=[Modality.TEXT],
        local_only=False,
    )
    req = AIRequest(
        task=AITask.ORCHESTRATOR_PLANNING,
        messages=[ChatMessage(role="user", content="plan")],
        allow_cloud=True,
    )
    resp = AIResponse(
        task=AITask.ORCHESTRATOR_PLANNING,
        provider=ProviderKind.ANTHROPIC,
        model="claude-sonnet-4-5-20250929",
        text="ok",
        usage=AIUsage(
            input_tokens=200,
            output_tokens=50,
            cache_read_input_tokens=150,
            cache_creation_input_tokens=20,
        ),
    )
    router._record_telemetry(req, model, time.perf_counter() - 0.01, ok=True, response=resp)

    summary = telemetry.get_summary()
    assert summary["recent"][0]["trace_id"] == parent.trace_id
    assert summary["recent"][0]["cache_read_tokens"] == 150
    assert summary["recent"][0]["cache_creation_tokens"] == 20

    traces = tracing.get_recent_traces(limit=10)
    assert len(traces) >= 2
    latest = traces[0]
    assert latest["trace_id"] == parent.trace_id
    assert latest["attributes"]["gen_ai.system"] == "anthropic"
    assert latest["attributes"]["gen_ai.operation.name"] == "chat"
    assert latest["attributes"]["gen_ai.request.model"] == "claude-sonnet-4-5-20250929"
    assert latest["attributes"]["gen_ai.usage.input_tokens"] == 200
    assert latest["attributes"]["gen_ai.usage.output_tokens"] == 50
    assert latest["attributes"]["gen_ai.usage.cache_read_input_tokens"] == 150
    assert latest["attributes"]["gen_ai.usage.cache_creation_input_tokens"] == 20
    assert latest["attributes"]["aiw.task"] == "orchestrator_planning"
    assert latest["attributes"]["aiw.request_id"] == "req-trace-test"

    # Redis errors must never crash genai_span or get_recent_traces.
    monkeypatch.setattr(
        tracing, "_redis", lambda: (_ for _ in ()).throw(RuntimeError("redis down"))
    )
    with tracing.genai_span("chat", system="ollama", model="qwen3:8b"):
        pass
    assert tracing.get_recent_traces() == []
