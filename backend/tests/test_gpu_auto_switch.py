"""Tests for automatic precision GPU model switching, KV-slot save/restore, and precision slots."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.ai import gpu_auto_switch, gpu_lock, gpu_runtime
from app.ai.providers import strata_manager
from app.ai.schemas import AITask, ProviderKind
from app.api import providers_api as pa
from app.api import strata_api


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def get(self, key: str):
        return self.store.get(key)

    def expire(self, key: str, _ttl: int):
        return key in self.store

    def eval(self, _script: str, _numkeys: int, key: str, token: str):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


def test_fast_path_noop_for_cloud_cpu_ollama_and_already_loaded_strata(monkeypatch):
    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: gpu_runtime.STRATA)
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: "qwen4-35b-a3b")
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "qwen4-35b-a3b-UD-IQ4_XS", "known": True, "context": 262144, "vision": True},
    )
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda url: url == "http://ollama:11434")

    assert gpu_auto_switch.needs_switch("anthropic", "claude-sonnet-4") is False
    assert gpu_auto_switch.needs_switch("ollama", "qwen3-embed", "http://ollama-cpu:11434") is False
    assert gpu_auto_switch.needs_switch("strata", "qwen4-35b-a3b") is False
    assert gpu_auto_switch.needs_switch("strata", "ling-3.2-air") is True
    assert gpu_auto_switch.needs_switch("ollama", "qwen3-vl:32b", "http://ollama:11434") is True


def test_preflight_refuses_uninstalled_strata_variant_without_unloading(monkeypatch):
    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: gpu_runtime.STRATA)
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: "qwen4-35b-a3b")
    monkeypatch.setattr(gpu_lock, "is_locked", lambda: False)
    monkeypatch.setattr(strata_manager, "installed_quants", lambda: ["qwen4-35b-a3b-UD-IQ4_XS"])
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "qwen4-35b-a3b-UD-IQ4_XS", "known": True, "context": 262144, "vision": True},
    )

    events: list[str] = []
    monkeypatch.setattr(
        gpu_auto_switch,
        "_strata_slot_action",
        lambda *_a, **_k: events.append("slot"),
    )

    async def _run():
        async with gpu_auto_switch.precision_gpu_session("strata", "ling-3.2-air"):
            events.append("body")

    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable, match="не установлена на диске"):
        asyncio.run(_run())
    assert events == []


def test_intra_strata_switch_saves_and_restores_slot_even_on_exception(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(gpu_lock, "is_locked", lambda: False)

    state = {
        "owner": gpu_runtime.STRATA,
        "desired_id": "qwen4-35b-a3b-UD-IQ4_XS",
        "served": "qwen4-35b-a3b",
    }
    log: list[tuple] = []

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: state["owner"])
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: state["served"])
    monkeypatch.setattr(
        strata_manager,
        "installed_quants",
        lambda: ["qwen4-35b-a3b-UD-IQ4_XS", "ling-3.2-air-SQ-96"],
    )
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {
            "id": state["desired_id"],
            "known": True,
            "context": 262144,
            "vision": True,
        },
    )

    async def _not_busy():
        return False

    monkeypatch.setattr(strata_manager, "busy", _not_busy)

    async def _is_running(svc: str) -> bool:
        return svc == "strata"

    async def _stop(_svc: str, timeout_s: int = 10) -> bool:
        return False

    async def _slot(action: str, filename: str) -> bool:
        log.append(("slot", action, filename))
        return True

    async def _activate(vid: str, *, was_running: bool, **_kwargs) -> None:
        log.append(("activate", vid, was_running))
        state["desired_id"] = vid
        state["served"] = "ling-3.2-air" if "ling" in vid else "qwen4-35b-a3b"

    monkeypatch.setattr(gpu_auto_switch, "_is_container_running", _is_running)
    monkeypatch.setattr(gpu_auto_switch, "_stop_container_if_running", _stop)
    monkeypatch.setattr(gpu_auto_switch, "_strata_slot_action", _slot)
    monkeypatch.setattr(gpu_auto_switch, "_activate_strata_variant", _activate)

    async def _run():
        async with gpu_auto_switch.precision_gpu_session(
            "strata", "ling-3.2-air", reason="test"
        ) as swapped:
            assert swapped is True
            assert state["served"] == "ling-3.2-air"
            raise ValueError("simulated VLM error")

    with pytest.raises(ValueError, match="simulated VLM error"):
        asyncio.run(_run())

    # Guaranteed restore back to qwen4-35b-a3b and KV slot restore + lock released.
    assert state["served"] == "qwen4-35b-a3b"
    assert state["desired_id"] == "qwen4-35b-a3b-UD-IQ4_XS"
    assert [e[0:2] for e in log] == [
        ("slot", "save"),
        ("activate", "ling-3.2-air-SQ-96"),
        ("activate", "qwen4-35b-a3b-UD-IQ4_XS"),
        ("slot", "restore"),
    ]
    assert log[0][2] == log[3][2]  # same slot filename saved and restored
    assert gpu_auto_switch.AUTO_SWITCH_LOCK_KEY not in fake_redis.store


def test_cross_engine_strata_to_ollama_and_back(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(gpu_lock, "is_locked", lambda: False)
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda _u: True)

    state = {
        "owner": gpu_runtime.STRATA,
        "desired_id": "qwen4-35b-a3b-UD-IQ4_XS",
        "served": "qwen4-35b-a3b",
    }
    log: list[str] = []

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: state["owner"])
    monkeypatch.setattr(gpu_runtime, "set_owner", lambda o, device_id=0: state.update(owner=o))
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: state["served"])
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": state["desired_id"], "known": True, "context": 262144, "vision": True},
    )

    async def _not_busy():
        return False

    async def _is_running(svc: str) -> bool:
        return svc == "strata" and state["owner"] == gpu_runtime.STRATA

    async def _stop_container(_svc: str, timeout_s: int = 10) -> bool:
        return False

    async def _stop_strata():
        log.append("stop_strata")
        state["owner"] = gpu_runtime.OLLAMA

    async def _slot(action: str, _fn: str) -> bool:
        log.append(f"slot_{action}")
        return True

    async def _activate(vid: str, *, was_running: bool, **_kwargs) -> None:
        log.append(f"activate:{vid}:was_running={was_running}")
        state["owner"] = gpu_runtime.STRATA
        state["desired_id"] = vid

    monkeypatch.setattr(strata_manager, "busy", _not_busy)
    monkeypatch.setattr(strata_manager, "stop_strata", _stop_strata)
    monkeypatch.setattr(gpu_lock, "unload_ollama", lambda: log.append("unload_ollama") or 1)
    monkeypatch.setattr(gpu_auto_switch, "_is_container_running", _is_running)
    monkeypatch.setattr(gpu_auto_switch, "_stop_container_if_running", _stop_container)
    monkeypatch.setattr(gpu_auto_switch, "_strata_slot_action", _slot)
    monkeypatch.setattr(gpu_auto_switch, "_activate_strata_variant", _activate)

    async def _run():
        async with gpu_auto_switch.precision_gpu_session(
            "ollama", "qwen3-vl:32b", base_url="http://ollama:11434", reason="drawing_analysis_vlm"
        ) as swapped:
            assert swapped is True
            assert state["owner"] == gpu_runtime.OLLAMA
            log.append("ollama_call")

    asyncio.run(_run())
    assert state["owner"] == gpu_runtime.STRATA
    assert log == [
        "slot_save",
        "stop_strata",
        "ollama_call",
        "unload_ollama",
        "activate:qwen4-35b-a3b-UD-IQ4_XS:was_running=False",
        "slot_restore",
    ]


def test_precision_slots_declared_and_pinned_against_follow_plan(monkeypatch):
    ids = {slot for slot, *_ in pa._SLOTS}
    assert {"drawing_vlm", "engineering_verify"} <= ids
    assert pa._SLOT_MODALITY["drawing_vlm"] == "vision"
    assert pa._SLOT_MODALITY["engineering_verify"] == "text"
    assert set(pa._slot_affected("drawing_vlm")) == {"drawing_analysis", "drawing_analysis_vlm"}
    assert pa._slot_affected("engineering_verify") == ["engineering_reasoning"]
    assert set(pa._slot_affected("ocr_fast")) == {"invoice_ocr", "classification"}

    # Pinned precision slots (not in main_model_slots) are NOT overwritten by _follow_plan
    ling = "strata_ling_3_2_air"
    qwen4 = "strata_qwen4_35b_a3b"
    state = {
        "agent_orchestrator": qwen4,
        "ocr_fast": qwen4,
        "drawing_vlm": ling,
        "engineering_verify": ling,
    }
    monkeypatch.setattr(pa, "_registry", lambda: None)
    monkeypatch.setattr(pa, "_slot_current_model", lambda slot, _r: state.get(slot))
    monkeypatch.setattr(
        "app.ai.agent_config.get_builtin_agent_config",
        lambda: SimpleNamespace(
            main_model=qwen4, main_model_slots=["agent_orchestrator", "ocr_fast"]
        ),
    )
    monkeypatch.setattr(
        gpu_auto_switch,
        "resolve_strata_installed_variant",
        lambda key: "ling-3.2-air-SQ-96" if key == ling else None,
    )
    monkeypatch.setattr("app.ai.task_routing.get_task_routing", lambda: {})

    slots, _tasks, _items = strata_api._follow_plan("strata_qwen3_6_35b")
    assert slots == {
        "agent_orchestrator": "strata_qwen3_6_35b",
        "ocr_fast": "strata_qwen3_6_35b",
    }
    assert "drawing_vlm" not in slots
    assert "engineering_verify" not in slots


def test_precision_auto_switch_covers_all_cad_tasks_and_nested_task_session(monkeypatch):

    required_cad_tasks = {
        AITask.DRAWING_ANALYSIS_VLM,
        AITask.DRAWING_ANALYSIS,
        AITask.CAD_SPEC_READ,
        AITask.CAD_TEXT_OCR,
        AITask.CAD_SPEC_DRAFT,
        AITask.CAD_DRAWING_GRAPH_READ,
        AITask.CAD_DRAWING_GRAPH_LAYOUT,
        AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ,
        AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY,
        AITask.ENGINEERING_REASONING,
    }
    assert required_cad_tasks <= gpu_auto_switch.PRECISION_AUTO_SWITCH_TASKS
    assert {"cad_spec_read", "cad_text_ocr", "cad_spec_draft", "drawing_vlm"} <= (
        gpu_auto_switch.PRECISION_AUTO_SWITCH_SLOTS
    )
    assert set(pa._slot_affected("cad_spec_read")) >= {
        "cad_spec_read",
        "cad_drawing_graph_read",
        "cad_drawing_graph_layout",
        "cad_drawing_graph_fragment_read",
        "cad_drawing_graph_evidence_verify",
    }

    # Nested precision_gpu_session inside precision_task_session must be a no-op
    # (single switch in, single restore out — no per-crop GPU thrashing).
    calls: list[str] = []
    monkeypatch.setattr(
        "app.ai.task_routing.get_routing_for",
        lambda _task: SimpleNamespace(primary="strata_ling_3_2_air"),
    )
    monkeypatch.setattr(
        "app.ai.model_registry.ModelRegistry.from_yaml",
        lambda _path: SimpleNamespace(
            get_model=lambda _k: SimpleNamespace(
                provider=ProviderKind.STRATA, provider_model="ling-3.2-air"
            )
        ),
    )
    monkeypatch.setattr(
        "app.ai.provider_registry.select_instance",
        lambda _p: SimpleNamespace(base_url="http://strata:8080"),
    )
    monkeypatch.setattr(gpu_auto_switch, "needs_switch", lambda *_a, **_kw: False)

    async def _run():
        async with gpu_auto_switch.precision_task_session(
            AITask.CAD_SPEC_READ, reason="test_batch"
        ) as outer_sw:
            calls.append(f"outer:{outer_sw}")
            assert gpu_auto_switch._ACTIVE_SWITCH_TARGET.get() == ("strata", "ling-3.2-air")
            async with gpu_auto_switch.precision_gpu_session(
                "strata", "ling-3.2-air", reason="inner"
            ) as inner_sw:
                calls.append(f"inner:{inner_sw}")
        assert gpu_auto_switch._ACTIVE_SWITCH_TARGET.get() is None

    asyncio.run(_run())
    assert calls == ["outer:False", "inner:False"]


def test_strata_load_settings_caps_temp_context_and_preserves_restore(monkeypatch):
    from app.ai.providers import strata_manager

    monkeypatch.setattr(
        strata_manager,
        "installed_settings",
        lambda vid: {
            "ling-3.2-air-SQ-96": {"context": 32768, "vision": True},
            "qwen4-35b-a3b-Q4_K_M": {"context": 262144, "vision": True},
        }.get(vid, {"context": None, "vision": None}),
    )
    monkeypatch.setattr(
        strata_manager,
        "context_choices",
        lambda vid: (8192, 32768, 65536, 131072, 262144),
    )
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "qwen4-35b-a3b-Q4_K_M", "context": 262144, "vision": True},
    )

    # Temporary precision switch must NOT inherit 262144 from qwen4-35b-a3b.
    ctx, vision = gpu_auto_switch._strata_load_settings("ling-3.2-air-SQ-96")
    assert ctx == 32768
    assert vision is True

    # Even if installed_settings returned None, temporary switch caps at 32768.
    monkeypatch.setattr(
        strata_manager,
        "installed_settings",
        lambda vid: {"context": None, "vision": None},
    )
    ctx2, vision2 = gpu_auto_switch._strata_load_settings("ling-3.2-air-SQ-96")
    assert ctx2 == 32768
    assert vision2 is True

    # Restore explicitly passing preferred_context=262144 preserves the main model's full context.
    ctx_restore, vision_restore = gpu_auto_switch._strata_load_settings(
        "qwen4-35b-a3b-Q4_K_M",
        preferred_context=262144,
        preferred_vision=True,
    )
    assert ctx_restore == 262144
    assert vision_restore is True


def test_mid_activation_cancellation_still_restores_resident_strata_and_releases_lock(monkeypatch):
    """Regression: if asyncio.wait_for cancels precision_gpu_session while
    _activate_strata_variant is partway through loading the precision model,
    finally: must still restore prev_desired and release AUTO_SWITCH_LOCK_KEY."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(gpu_lock, "is_locked", lambda: False)

    state = {
        "owner": gpu_runtime.STRATA,
        "desired_id": "swift-IQ3_XXS",
        "served": "swift-1.5",
    }
    calls: list[tuple] = []

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: state["owner"])
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: state["served"])
    monkeypatch.setattr(
        strata_manager,
        "installed_quants",
        lambda: ["swift-IQ3_XXS", "ling-3.2-air-SQ-96"],
    )
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {
            "id": state["desired_id"],
            "known": True,
            "context": 262144,
            "vision": True,
        },
    )

    async def _not_busy():
        return False

    async def _is_running(svc: str) -> bool:
        return svc == "strata"

    async def _stop(_svc: str, timeout_s: int = 10) -> bool:
        return False

    async def _slot(action: str, filename: str) -> bool:
        calls.append(("slot", action))
        return True

    async def _activate(vid: str, *, was_running: bool, **_kwargs) -> None:
        calls.append(("activate", vid))
        # Simulate write_desired mutating state before waiting on /load
        state["desired_id"] = vid
        state["served"] = "ling-3.2-air" if "ling" in vid else "swift-1.5"
        if "ling" in vid:
            await asyncio.sleep(5.0)  # will be cancelled by asyncio.wait_for

    monkeypatch.setattr(strata_manager, "busy", _not_busy)
    monkeypatch.setattr(gpu_auto_switch, "_is_container_running", _is_running)
    monkeypatch.setattr(gpu_auto_switch, "_stop_container_if_running", _stop)
    monkeypatch.setattr(gpu_auto_switch, "_strata_slot_action", _slot)
    monkeypatch.setattr(gpu_auto_switch, "_activate_strata_variant", _activate)

    async def _run():
        async def _enter():
            async with gpu_auto_switch.precision_gpu_session(
                "strata", "ling-3.2-air", reason="audit_timeout"
            ):
                calls.append(("body",))

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_enter(), timeout=0.05)

    asyncio.run(_run())

    assert state["desired_id"] == "swift-IQ3_XXS"
    assert state["served"] == "swift-1.5"
    assert ("activate", "swift-IQ3_XXS") in calls
    assert gpu_auto_switch.AUTO_SWITCH_LOCK_KEY not in fake_redis.store


def test_wait_for_active_switch_returns_immediately_when_unlocked_and_waits_when_locked(
    monkeypatch,
):
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_redis)

    # Unlocked -> False immediately
    assert asyncio.run(gpu_auto_switch.wait_for_active_switch(timeout_s=5.0)) is False

    # Locked -> polls until cleared
    fake_redis.store[gpu_auto_switch.AUTO_SWITCH_LOCK_KEY] = "autoswitch:abc"

    async def _sleep_and_clear(_sec: float) -> None:
        fake_redis.store.pop(gpu_auto_switch.AUTO_SWITCH_LOCK_KEY, None)

    monkeypatch.setattr(gpu_auto_switch.asyncio, "sleep", _sleep_and_clear)
    assert asyncio.run(gpu_auto_switch.wait_for_active_switch(timeout_s=5.0)) is True


def test_orchestrator_wait_for_strata_load_skips_ensure_loaded_on_model_mismatch(monkeypatch):
    from app.ai.agent_config import BuiltinAgentConfig
    from app.ai.orchestrator import AgentOrchestrator

    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: gpu_runtime.STRATA)
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: "ling-3.2-air")
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "ling-3.2-air-SQ-96", "known": True, "context": 131072, "vision": True},
    )

    loaded_called = []

    async def _boom_ensure_loaded(*_a, **_kw):
        loaded_called.append(True)
        return True

    async def _unloaded_health():
        return {"status": "ok", "loaded": False}

    monkeypatch.setattr(strata_manager, "ensure_loaded", _boom_ensure_loaded)
    monkeypatch.setattr(strata_manager, "health", _unloaded_health)

    sent: list[dict] = []

    async def _send(ev: dict) -> None:
        sent.append(ev)

    orch = AgentOrchestrator.__new__(AgentOrchestrator)
    orch._outer_send = _send
    cfg = BuiltinAgentConfig(
        provider="strata",
        model="swift-1.5",
        worker_provider="strata",
        worker_model="swift-1.5",
        orchestrator_provider="strata",
        orchestrator_model="swift-1.5",
    )
    asyncio.run(orch._wait_for_strata_load(cfg))

    assert loaded_called == []
    assert sent == []


def test_semantic_audit_stays_on_resident_worker_model_for_routine_turns(monkeypatch):
    from app.ai.agent_config import BuiltinAgentConfig
    from app.ai.orchestrator import AgentOrchestrator, AuditReport, Tier, _TurnTrace

    monkeypatch.setattr(
        gpu_auto_switch,
        "needs_switch",
        lambda prov, model, _url=None: prov == "strata" and model == "ling-3.2-air",
    )

    captured: dict = {}

    async def _fake_run(req):
        captured["preferred_model"] = req.preferred_model
        captured["precision_auto_switch"] = req.precision_auto_switch
        return SimpleNamespace(text='{"ok": true, "reason": "ok"}')

    monkeypatch.setattr("app.ai.orchestrator.ai_router.run", _fake_run)
    monkeypatch.setattr("app.ai.orchestrator._registry_model_name", lambda m: f"reg:{m}")

    async def _send(_ev: dict) -> None:
        pass

    orch = AgentOrchestrator.__new__(AgentOrchestrator)
    orch._outer_send = _send
    orch._trace = _TurnTrace()
    orch._trace.text_chunks = ["Вот подробный ответ на ваш вопрос " * 5]
    orch._trace.tool_calls = ["invoices.list"]
    orch._tier = Tier.LARGE
    orch._aux_llm_calls = 0
    orch._llm_calls = 0
    orch._web_register = lambda: None
    orch._published_table_brief = lambda: ""

    cfg = BuiltinAgentConfig(
        audit_enabled=True,
        provider="strata",
        model="swift-1.5",
        worker_provider="strata",
        worker_model="swift-1.5",
        auditor_provider="strata",
        auditor_model="ling-3.2-air",
        orchestrator_plan_timeout_seconds=8.0,
    )
    plan = SimpleNamespace(
        goal="Покажи счета",
        intent="answer_self",
        workspace=SimpleNamespace(required=False, channel="chat", output_type="text"),
    )
    audit = AuditReport(passed=False, workspace_verified=False, final_channel="chat")

    asyncio.run(orch._run_semantic_audit(plan, cfg, audit))

    assert captured["preferred_model"] == "reg:swift-1.5"
    assert captured["precision_auto_switch"] is False
    assert audit.semantic_passed is True


def test_resolve_and_match_strata_variant_by_served_name(monkeypatch):
    """Family id ('swift') can differ from served_name ('swift-1.5'); both
    resolve_strata_installed_variant and strata_model_matches must match served_name."""
    monkeypatch.setattr(strata_manager, "installed_quants", lambda: ["swift-IQ3_XXS"])
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {"swift-IQ3_XXS": {"family": "swift", "model": "IQ3_XXS"}},
    )
    monkeypatch.setattr(
        strata_manager,
        "served_name",
        lambda vid: "swift-1.5" if vid == "swift-IQ3_XXS" else vid,
    )
    monkeypatch.setattr(
        strata_manager,
        "catalog_key",
        lambda vid: "strata_swift_1_5" if vid == "swift-IQ3_XXS" else vid,
    )

    assert gpu_auto_switch.resolve_strata_installed_variant("swift-1.5") == "swift-IQ3_XXS"
    assert gpu_auto_switch.strata_model_matches("swift-1.5", "swift-IQ3_XXS", None) is True
    assert (
        gpu_auto_switch.strata_model_matches("ling-3.2-air", "swift-IQ3_XXS", "swift-1.5") is False
    )
