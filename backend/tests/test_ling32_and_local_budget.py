"""Stage 1B tests: Ling-3.2-Air sizing/config/sampling guards, Anthropic usage receipts, and E21 local/operator-cloud budget gating."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config
from app.ai.planner_budget_context import DetachedPlannerBudgetContext
from app.ai.providers import strata_manager
from app.ai.thinking_params import apply_ling32_sampling_guards
from app.ai.work_budget_context import (
    BudgetExecutionStopped,
    DetachedVerifierBudgetContext,
    WorkBudgetContext,
)
from app.domain.work_budget_usage import (
    anthropic_usage_from_body,
    capture_ollama_usage,
    record_anthropic_body,
)


def _make_sparse(path, size_bytes: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)


def test_ling32_size_on_disk_gb_counts_sq96_vision_and_mtp(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    extra_root = tmp_path / "extra"
    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_strata_data_dir", lambda: extra_root)

    family_dir = data_root / strata_manager.STRATA_DATA / "models" / "ling-3.2-air"
    main_file = family_dir / "Ling-3.2-Air-SQ-96.strata"
    vision_file = family_dir / "vision" / "ling32-vision.safetensors"
    mtp_file = family_dir / "Ling-3.2-Air-MTP.strata"

    _make_sparse(main_file, 1_200_000_000)
    _make_sparse(vision_file, 300_000_000)
    _make_sparse(mtp_file, 500_000_000)

    cfg_path = strata_manager._config_path("ling-3.2-air-SQ-96")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "args": ["/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-SQ-96.strata"],
                "vision": {
                    "encoder": "/data/Strata-data/models/ling-3.2-air/vision/ling32-vision.safetensors"
                },
                "ling32_mtp": "/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-MTP.strata",
            }
        ),
        encoding="utf-8",
    )

    total_gb = strata_manager._size_on_disk_gb("ling-3.2-air-SQ-96")
    assert total_gb == 2.0

    # Passing protected_refs for an installed shape model must not collapse to 0.0.
    installed_protected = strata_manager._size_on_disk_gb(
        "ling-3.2-air-SQ-96",
        protected_refs={"Ling-3.2-Air-SQ-96.strata"},
    )
    assert installed_protected == 2.0
    assert installed_protected != 0.0

    # When exclude_installed_refs=True filters every file, None (not 0.0) is returned.
    excluded_all = strata_manager._size_on_disk_gb(
        "ling-3.2-air-SQ-96",
        include_shared=False,
        exclude_installed_refs=True,
        protected_refs={"Ling-3.2-Air-SQ-96.strata"},
    )
    assert excluded_all is None


def test_ling32_config_keys_and_args():
    runtime = {
        **strata_manager.DEFAULT_RUNTIME,
        "ling32_mtp_mode": "on",
        "ling32_thinking": "off",
        "ling32_turbo_ssd": True,
        "ling32_vision_device": "cpu",
    }
    keys = strata_manager._config_keys(runtime, "ling-3.2-air-SQ-96")
    assert keys["ling32_mtp_mode"] == "on"
    assert keys["thinking"] == "off"

    args = strata_manager._config_args(runtime, "ling-3.2-air-SQ-96")
    assert args["--turbo-ssd"] is True
    assert args["--vision-device"] == "cpu"

    auto_runtime = {
        **runtime,
        "ling32_turbo_ssd": False,
        "ling32_vision_device": "auto",
    }
    auto_args = strata_manager._config_args(auto_runtime, "ling-3.2-air-SQ-96")
    assert auto_args["--turbo-ssd"] is None
    assert auto_args["--vision-device"] is None


def test_apply_ling32_sampling_guards():
    payload = {
        "model": "ling-3.2-air",
        "temperature": 0.1,
        "min_p": 0.05,
        "repetition_penalty": 1.1,
        "frequency_penalty": 0.2,
        "presence_penalty": 0.3,
        "logprobs": True,
        "top_logprobs": 5,
    }
    apply_ling32_sampling_guards(
        payload,
        provider="strata",
        model="ling-3.2-air",
        explicit_temp=False,
    )
    for forbidden in (
        "min_p",
        "repetition_penalty",
        "frequency_penalty",
        "presence_penalty",
        "logprobs",
        "top_logprobs",
    ):
        assert forbidden not in payload
    assert payload["top_p"] == 0.95
    assert payload["top_k"] == 20
    assert payload["temperature"] == 0.6

    # Explicit temperature is preserved untouched.
    explicit_payload = {"model": "ling-3.2-air", "temperature": 0.15, "min_p": 0.1}
    apply_ling32_sampling_guards(
        explicit_payload,
        provider="strata",
        model="ling-3.2-air",
        explicit_temp=True,
    )
    assert explicit_payload["temperature"] == 0.15
    assert "min_p" not in explicit_payload


def test_anthropic_usage_from_body_and_record_anthropic_body():
    ev = anthropic_usage_from_body(
        {
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 120,
                "output_tokens": 45,
                "cache_read_input_tokens": 300,
                "cache_creation_input_tokens": 80,
            },
        },
        provider="anthropic",
        model="claude-sonnet-4-5",
    )
    assert ev.outcome == "response_observed"
    assert ev.terminal_observed is True
    assert ev.input_tokens.units == 500
    assert ev.output_tokens.units == 45
    assert ev.cache_read_tokens is not None and ev.cache_read_tokens.units == 300
    assert ev.cache_creation_tokens is not None and ev.cache_creation_tokens.units == 80

    # Missing counters stay None/unknown and are never coerced to 0.
    missing_ev = anthropic_usage_from_body(
        {"usage": {}}, provider="anthropic", model="claude-sonnet-4-5"
    )
    assert missing_ev.terminal_observed is False
    assert missing_ev.input_tokens.units is None
    assert missing_ev.input_tokens.unknown_reason == "missing"
    assert missing_ev.output_tokens.units is None
    assert missing_ev.output_tokens.unknown_reason == "missing"
    assert missing_ev.cache_read_tokens is None
    assert missing_ev.cache_creation_tokens is None

    invalid_ev = anthropic_usage_from_body(
        {"stop_reason": "end_turn", "usage": {"input_tokens": True, "output_tokens": -3}}
    )
    assert invalid_ev.input_tokens.units is None
    assert invalid_ev.input_tokens.unknown_reason == "invalid_type"
    assert invalid_ev.output_tokens.units is None
    assert invalid_ev.output_tokens.unknown_reason == "negative"

    with capture_ollama_usage(provider="anthropic", model="claude-haiku-4-5") as cap:
        record_anthropic_body(
            {
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 7},
            }
        )
    assert cap.observations == 1
    assert cap.evidence.provider == "anthropic"
    assert cap.evidence.model == "claude-haiku-4-5"
    assert cap.evidence.input_tokens.units == 11
    assert cap.evidence.output_tokens.units == 7
    assert cap.evidence.cache_read_tokens is None
    assert cap.evidence.cache_creation_tokens is None


@pytest.mark.asyncio
async def test_e21_contexts_allow_local_engines_and_gate_cloud_on_sql_full_access(monkeypatch):
    update_builtin_agent_config(BuiltinAgentConfigUpdate(sql_full_access=False))

    async def _always_current() -> bool:
        return True

    fake_ledger = SimpleNamespace(
        id=uuid.uuid4(), max_tokens=None, max_cost_usd=None, max_llm_calls=5
    )

    @asynccontextmanager
    async def _noop_session():
        yield SimpleNamespace()

    work_ctx = WorkBudgetContext(
        work_order_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        session_factory=_noop_session,
        expected_owner_key="owner-1",
        expected_plan_id=uuid.uuid4(),
        expected_plan_revision=1,
        expected_ledger_id=fake_ledger.id,
    )

    async def _fake_active_ledger(_self):
        return fake_ledger

    async def _fake_assert_bounds(_self, _ledger, *, path_name: str):
        return None

    async def _fake_begin_logical_call(_self):
        return 1

    monkeypatch.setattr(WorkBudgetContext, "_active_ledger", _fake_active_ledger)
    monkeypatch.setattr(WorkBudgetContext, "_assert_llm_budget_bounds", _fake_assert_bounds)
    monkeypatch.setattr(WorkBudgetContext, "begin_logical_call", _fake_begin_logical_call)

    planner_ctx = DetachedPlannerBudgetContext(
        work_order_id=uuid.uuid4(),
        owner_key="owner-1",
        snapshot_digest="a" * 64,
        prompt_digest="b" * 64,
        operation_scope="test",
        session_factory=_noop_session,
        snapshot_is_current=_always_current,
    )
    verifier_ctx = DetachedVerifierBudgetContext(
        work_order_id=uuid.uuid4(),
        owner_key="owner-1",
        snapshot_digest="c" * 64,
        operation_scope="test",
        session_factory=_noop_session,
        snapshot_is_current=_always_current,
    )

    try:
        # Local OpenAI-compatible engines are always allowed without sql_full_access.
        for local_provider in ("vllm", "llamacpp", "lmstudio"):
            assert (
                await work_ctx.begin_airouter_call(
                    provider=local_provider,
                    task="classification",
                    has_images=False,
                )
                == 1
            )
            await work_ctx.preflight_direct_text_call(local_provider)
            await planner_ctx.assert_supported_provider(local_provider)
            await verifier_ctx.assert_supported_provider(local_provider)

        # Unauthorized cloud provider fails closed when sql_full_access=False.
        with pytest.raises(BudgetExecutionStopped) as work_exc:
            await work_ctx.begin_airouter_call(
                provider="openai",
                task="classification",
                has_images=False,
            )
        assert work_exc.value.code == "airouter_provider_path_unsupported"
        work_ctx._state.stopped = None

        with pytest.raises(BudgetExecutionStopped) as plan_exc:
            await planner_ctx.assert_supported_provider("openai")
        assert plan_exc.value.code == "planning_provider_unsupported"
        planner_ctx._state.stopped = None

        with pytest.raises(BudgetExecutionStopped) as ver_exc:
            await verifier_ctx.assert_supported_provider("openai")
        assert ver_exc.value.code == "verification_provider_unsupported"
        verifier_ctx._state.stopped = None

        # Operator-enabled sql_full_access unlocks single-POST cloud providers across all 3 contexts.
        update_builtin_agent_config(BuiltinAgentConfigUpdate(sql_full_access=True))
        assert (
            await work_ctx.begin_airouter_call(
                provider="openai",
                task="classification",
                has_images=False,
            )
            == 1
        )
        await planner_ctx.assert_supported_provider("openai")
        await verifier_ctx.assert_supported_provider("openai")
    finally:
        update_builtin_agent_config(BuiltinAgentConfigUpdate(sql_full_access=False))
