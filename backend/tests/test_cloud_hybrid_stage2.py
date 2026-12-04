"""Regression tests for Package 2A: prompt caching, cache-aware v2 receipts,
daily cloud spend guardrails, and E21 cloud bounds."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.ai import agent_loop
from app.ai.agent_config import (
    BuiltinAgentConfig,
    BuiltinAgentConfigUpdate,
    update_builtin_agent_config,
)
from app.ai.cloud_spend_guard import (
    AICloudBudgetExceededError,
    enforce_daily_cloud_spend_limit,
    estimate_and_record_cloud_call_cost,
    get_today_cloud_spend_usd,
    record_cloud_spend_usd,
    reset_cloud_spend_for_tests,
)
from app.ai.model_registry import ModelRegistry
from app.ai.providers.anthropic_provider import AnthropicProvider
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.router import AIRouter
from app.ai.schemas import (
    AIRequest,
    AITask,
    ChatMessage,
    Modality,
    ModelCapability,
    ProviderConfig,
    ProviderKind,
    TaskRoute,
    ToolSpec,
)
from app.ai.work_budget_context import BudgetExecutionStopped, bind_airouter_budget_context
from app.domain.work_budget_usage import (
    LLM_USAGE_SCHEMA_V2,
    TariffTerms,
    anthropic_usage_from_body,
    canonical_usage_payload,
    capture_ollama_usage,
    openai_usage_from_body,
    valid_usage_receipt_payload,
)
from tests.test_work_budget_airouter import Decision, _claimed_context
from tests.test_work_budget_usage_airouter import _receipts


@pytest.fixture(autouse=True)
def _clean_cloud_spend():
    reset_cloud_spend_for_tests()
    yield
    reset_cloud_spend_for_tests()


def _reservation():
    return SimpleNamespace(
        id=uuid.uuid4(),
        ledger_id=uuid.uuid4(),
        work_order_id=uuid.uuid4(),
        operation_key="llm:cloud",
        request_digest="r" * 64,
        binding_digest="b" * 64,
    )


@pytest.mark.asyncio
async def test_anthropic_chat_prompt_cache_and_discounted_v2_receipt(monkeypatch):
    sent: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "id": "msg_1",
                "type": "message",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 200,
                    "output_tokens": 50,
                },
            }

    async def _post(self, url, **kwargs):
        sent["headers"] = kwargs.get("headers") or {}
        sent["json"] = kwargs.get("json") or {}
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)

    provider = AnthropicProvider(
        ProviderConfig(
            kind=ProviderKind.ANTHROPIC,
            base_url="https://api.anthropic.com/v1",
            api_key="test-key",
            is_local=False,
        )
    )
    request = AIRequest(
        task=AITask.ORCHESTRATOR_PLANNING,
        messages=[
            ChatMessage(role="system", content="System instructions"),
            ChatMessage(role="user", content="Hello"),
        ],
        tools=[
            ToolSpec(
                name="first_tool",
                description="First",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolSpec(
                name="last_tool",
                description="Last",
                input_schema={"type": "object", "properties": {}},
            ),
        ],
        allow_cloud=True,
    )

    with capture_ollama_usage(provider="anthropic", model="claude-sonnet-4-5") as cap:
        response = await provider.chat(request, "claude-sonnet-4-5")

    assert "anthropic-beta" not in sent["headers"]
    assert sent["json"]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in sent["json"]["tools"][0]
    assert sent["json"]["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    assert response.usage.input_tokens == 1300
    assert response.usage.output_tokens == 50
    assert response.usage.cache_read_input_tokens == 1000
    assert response.usage.cache_creation_input_tokens == 200
    assert response.usage.total_tokens == 1350

    tariff = TariffTerms(
        version="v-anthropic-1",
        currency="USD",
        input_per_1m=Decimal("3"),
        output_per_1m=Decimal("15"),
        free=False,
    )
    reservation = _reservation()
    payload = canonical_usage_payload(reservation, cap.evidence, owner_key="alice", tariff=tariff)
    assert payload["schema"] == LLM_USAGE_SCHEMA_V2
    assert payload["tokens"]["input"] == {"status": "known", "units": 1300}
    assert payload["tokens"]["cache_read"] == {"status": "known", "units": 1000}
    assert payload["tokens"]["cache_creation"] == {"status": "known", "units": 200}
    assert payload["tokens"]["total"] == {"status": "known", "units": 1350}
    # Cost: (100*3 + 1000*3*0.1 + 200*3*1.25 + 50*15) / 1_000_000
    # = (300 + 300 + 750 + 750) / 1_000_000 = 0.0021 USD
    assert payload["cost"]["status"] == "known"
    assert payload["cost"]["amount"] == "0.0021"
    assert valid_usage_receipt_payload(payload, reservation, owner_key="alice")

    # OpenAI cached_tokens also round-trips on v2 receipts.
    openai_ev = openai_usage_from_body(
        {
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 300},
            },
            "choices": [{"finish_reason": "stop"}],
        },
        provider="openai",
        model="gpt-4o",
    )
    openai_payload = canonical_usage_payload(
        reservation, openai_ev, owner_key="alice", tariff=tariff
    )
    assert openai_payload["tokens"]["cache_read"] == {"status": "known", "units": 300}
    assert valid_usage_receipt_payload(openai_payload, reservation, owner_key="alice")

    # Malformed cache tokens mark paid tariff cost as tokens_unknown.
    bad_ev = anthropic_usage_from_body(
        {
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": "bad",
                "output_tokens": 10,
            },
        },
        provider="anthropic",
        model="claude-sonnet-4-5",
    )
    bad_payload = canonical_usage_payload(reservation, bad_ev, owner_key="alice", tariff=tariff)
    assert bad_payload["cost"]["status"] == "unknown"
    assert bad_payload["cost"]["reason"] == "tokens_unknown"
    assert valid_usage_receipt_payload(bad_payload, reservation, owner_key="alice")


@pytest.mark.asyncio
async def test_anthropic_streaming_thinking_cache_and_durable_v2_receipt(test_engine, monkeypatch):
    factory, run, context = await _claimed_context(test_engine)
    captured_requests: list[dict] = []

    events = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 40,
                    "cache_read_input_tokens": 200,
                    "cache_creation_input_tokens": 60,
                }
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "step-1 "},
        },
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "answer"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 25},
        },
    ]

    class _StreamResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_lines(self):
            for ev in events:
                yield f"data: {json.dumps(ev)}"

    class _StreamCtx:
        async def __aenter__(self):
            return _StreamResp()

        async def __aexit__(self, *_args):
            return None

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, **kwargs):
            captured_requests.append(
                {
                    "url": url,
                    "headers": kwargs.get("headers") or {},
                    "json": kwargs.get("json") or {},
                }
            )
            return _StreamCtx()

    monkeypatch.setattr(agent_loop.httpx, "AsyncClient", lambda **_kwargs: _Client())
    monkeypatch.setattr(agent_loop, "_model_thinking_levels", lambda _m: ["low", "medium", "high"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")

    tokens: list[str] = []
    thinking_chunks: list[str] = []

    async def on_token(tok: str) -> None:
        tokens.append(tok)

    async def on_thinking(tok: str) -> None:
        thinking_chunks.append(tok)

    config = BuiltinAgentConfig(provider="anthropic", prompt_cache_enabled=True)
    result = await agent_loop._call_provider_streaming(
        [{"role": "user", "content": "hi"}],
        [
            {
                "type": "function",
                "function": {
                    "name": "ping",
                    "description": "Ping",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "You are helpful.",
        config,
        on_token,
        model_override="claude-haiku-4-5",
        disable_thinking_override=False,
        thinking_level_override="low",
        on_thinking=on_thinking,
        budget_context=context,
    )

    assert len(captured_requests) == 1
    req_json = captured_requests[0]["json"]
    req_headers = captured_requests[0]["headers"]
    assert "anthropic-beta" not in req_headers
    assert req_json["model"] == "claude-haiku-4-5"
    assert req_json["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    assert req_json["max_tokens"] >= 1024 + 1024
    assert req_json["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req_json["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    assert "".join(tokens) == "answer"
    assert "".join(thinking_chunks) == "step-1 "
    assert result["_usage"] == {
        "input_tokens": 300,
        "output_tokens": 25,
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 60,
    }

    reservations, [event] = await _receipts(factory, run["work_order_id"])
    assert [row.state for row in reservations] == ["charged"]
    assert event is not None
    assert event.payload["schema"] == LLM_USAGE_SCHEMA_V2
    assert event.payload["provider"] == "anthropic"
    assert event.payload["model"] == "claude-haiku-4-5"
    assert event.payload["tokens"]["input"] == {"status": "known", "units": 300}
    assert event.payload["tokens"]["cache_read"] == {"status": "known", "units": 200}
    assert event.payload["tokens"]["cache_creation"] == {"status": "known", "units": 60}
    assert event.payload["tokens"]["total"] == {"status": "known", "units": 325}


@pytest.mark.asyncio
async def test_unknown_provider_raises_value_error_instead_of_ollama_fallback(monkeypatch):
    called_ollama = False

    async def _fail_if_called(*_args, **_kwargs):
        nonlocal called_ollama
        called_ollama = True
        return {"content": "should not run"}

    monkeypatch.setattr(agent_loop, "_call_ollama_streaming", _fail_if_called)

    async def on_token(_tok: str) -> None:
        return None

    config = BuiltinAgentConfig(provider="nonexistent_engine")
    with pytest.raises(ValueError, match="Unsupported LLM provider: 'nonexistent_engine'"):
        await agent_loop._call_provider_streaming(
            [{"role": "user", "content": "hi"}],
            [],
            None,
            config,
            on_token,
        )
    assert called_ollama is False


@pytest.mark.asyncio
async def test_daily_cloud_spend_guardrail_blocks_dispatch(tmp_path, monkeypatch):
    from app.ai import agent_config as agent_config_module

    monkeypatch.setattr(agent_config_module, "_CONFIG_FILE", tmp_path / "agent_config.json")
    monkeypatch.setattr(agent_config_module, "_redis_get_agent_config", lambda: None)
    monkeypatch.setattr(agent_config_module, "_redis_set_agent_config", lambda _d: None)
    monkeypatch.setattr(
        agent_config_module,
        "gateway_config",
        SimpleNamespace(
            agent_name="Света",
            reasoning_model="qwen3.5:9b",
            reasoning_base_url="http://ollama:11434",
            backend_url="http://backend:8000",
            backend_timeout=30,
            exposed_skills={"memory.search"},
            approval_gates={"email.send"},
        ),
    )

    updated = update_builtin_agent_config(BuiltinAgentConfigUpdate(max_daily_cloud_cost_usd=0.05))
    assert updated.max_daily_cloud_cost_usd == 0.05
    assert updated.prompt_cache_enabled is True

    # Under limit -> allowed.
    enforce_daily_cloud_spend_limit()
    record_cloud_spend_usd(0.05)
    assert get_today_cloud_spend_usd() >= 0.05

    with pytest.raises(AICloudBudgetExceededError) as exc_info:
        enforce_daily_cloud_spend_limit()
    assert exc_info.value.code == "daily_cloud_spend_exceeded"

    # Streaming dispatch also stops before touching network.
    async def on_token(_tok: str) -> None:
        return None

    with pytest.raises(AICloudBudgetExceededError):
        await agent_loop._call_provider_streaming(
            [{"role": "user", "content": "hi"}],
            [],
            None,
            BuiltinAgentConfig(provider="anthropic", max_daily_cloud_cost_usd=0.05),
            on_token,
        )

    # Cost estimation uses 0.1x cache read and 1.25x cache creation multipliers.
    reset_cloud_spend_for_tests()
    fake_reg = SimpleNamespace(
        models={
            "claude-test": ModelCapability(
                name="claude-test",
                provider=ProviderKind.ANTHROPIC,
                provider_model="claude-test",
                cost_per_1k_input=0.01,
                cost_per_1k_output=0.03,
                local_only=False,
            )
        }
    )
    monkeypatch.setattr(ModelRegistry, "from_yaml", classmethod(lambda cls, _p: fake_reg))
    spent = estimate_and_record_cloud_call_cost(
        "claude-test",
        input_tokens=1000,
        output_tokens=100,
        cache_read_tokens=500,
        cache_creation_tokens=200,
    )
    # uncached=300: 0.3*0.01 + 0.5*0.01*0.1 + 0.2*0.01*1.25 + 0.1*0.03
    # = 0.003 + 0.0005 + 0.0025 + 0.003 = 0.009
    assert spent == pytest.approx(0.009)
    assert get_today_cloud_spend_usd() == pytest.approx(0.009)


@pytest.mark.asyncio
async def test_durable_airouter_cloud_override_and_fail_closed(test_engine, monkeypatch):
    model_key = "claude_cloud_budget_test"
    registry = ModelRegistry(
        providers={
            ProviderKind.ANTHROPIC: ProviderConfig(
                kind=ProviderKind.ANTHROPIC,
                base_url="https://api.anthropic.com/v1",
                api_key="test-key",
                is_local=False,
            ),
            ProviderKind.OPENAI_COMPATIBLE: ProviderConfig(
                kind=ProviderKind.OPENAI_COMPATIBLE,
                base_url="https://cloud.example/v1",
                api_key="test-key",
                is_local=False,
            ),
        },
        models={
            model_key: ModelCapability(
                name=model_key,
                provider=ProviderKind.ANTHROPIC,
                provider_model="claude-sonnet-4-5",
                modalities={Modality.TEXT},
                supports_structured_output=False,
                local_only=False,
            ),
            "openai_compat_cloud": ModelCapability(
                name="openai_compat_cloud",
                provider=ProviderKind.OPENAI_COMPATIBLE,
                provider_model="gpt-compat",
                modalities={Modality.TEXT},
                supports_structured_output=False,
                local_only=False,
            ),
        },
        routes={
            AITask.ORCHESTRATOR_PLANNING: TaskRoute(
                task=AITask.ORCHESTRATOR_PLANNING,
                fallback_chain=[model_key],
            )
        },
    )

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": '{"ok": true}'}],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 80,
                    "output_tokens": 10,
                },
            }

    posts: list[str] = []

    async def _post(self, url, **kwargs):
        posts.append(url)
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    monkeypatch.setattr("app.ai.cloud_spend_guard.enforce_daily_cloud_spend_limit", lambda: None)

    anthropic = AnthropicProvider(registry.providers[ProviderKind.ANTHROPIC])
    openai_compat = OpenAICompatibleProvider(registry.providers[ProviderKind.OPENAI_COMPATIBLE])
    router = AIRouter(
        registry,
        providers={
            ProviderKind.ANTHROPIC: anthropic,
            ProviderKind.OPENAI_COMPATIBLE: openai_compat,
        },
    )

    # 1. Fail-closed when cloud_override=False.
    _, _, blocked_ctx = await _claimed_context(test_engine)
    monkeypatch.setattr(
        "app.ai.task_routing.get_routing_for",
        lambda _task: SimpleNamespace(
            models=[model_key],
            cloud_override=False,
            local_only=False,
            allow_cloud=True,
            thinking=None,
            thinking_level=None,
        ),
    )
    req = AIRequest(
        task=AITask.ORCHESTRATOR_PLANNING,
        messages=[ChatMessage(role="user", content="plan")],
        response_schema=Decision,
        preferred_model=model_key,
        allow_cloud=True,
        confidential=False,
    )
    with bind_airouter_budget_context(blocked_ctx):
        with pytest.raises(BudgetExecutionStopped) as stopped:
            await router.run(req)
    assert stopped.value.code == "airouter_provider_path_unsupported"
    assert posts == []

    # 2. Allowed when cloud_override=True: 1 physical POST, 1 charged reservation, v2 receipt.
    factory, run, allowed_ctx = await _claimed_context(test_engine)
    monkeypatch.setattr(
        "app.ai.task_routing.get_routing_for",
        lambda _task: SimpleNamespace(
            models=[model_key],
            cloud_override=True,
            local_only=False,
            allow_cloud=True,
            thinking=None,
            thinking_level=None,
        ),
    )
    with bind_airouter_budget_context(allowed_ctx):
        response = await router.run(req)

    assert response.data.ok is True
    assert len(posts) == 1
    reservations, [event] = await _receipts(factory, run["work_order_id"])
    assert [row.state for row in reservations] == ["charged"]
    assert event is not None
    assert event.payload["schema"] == LLM_USAGE_SCHEMA_V2
    assert event.payload["provider"] == "anthropic"
    assert event.payload["model"] == "claude-sonnet-4-5"
    assert event.payload["tokens"]["input"] == {"status": "known", "units": 100}
    assert event.payload["tokens"]["cache_read"] == {"status": "known", "units": 80}
    assert event.payload["tokens"]["total"] == {"status": "known", "units": 110}
