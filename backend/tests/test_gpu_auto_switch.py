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
