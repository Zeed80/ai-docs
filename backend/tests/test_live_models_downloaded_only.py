"""Downloaded-only filtering for Assignment (`live_models`, `slot_candidates`),
Strata variant alias resolution, and per-quant `context_choices`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.ai.model_registry import ModelRegistry
from app.ai.provider_registry import ResolvedProvider
from app.ai.providers import llamacpp_manager, strata_manager, vllm_manager
from app.ai.schemas import Modality, ModelCapability, ModelStatus, ProviderKind
from app.api import providers_api as pa


def _cap(
    name: str,
    provider: ProviderKind,
    provider_model: str,
    *,
    local_only: bool | None = None,
    status: ModelStatus = ModelStatus.CANDIDATE,
    capability_source: str = "manual",
    modalities: set[Modality] | None = None,
) -> ModelCapability:
    return ModelCapability(
        name=name,
        provider=provider,
        provider_model=provider_model,
        status=status,
        modalities=modalities or {Modality.TEXT, Modality.VISION},
        local_only=(provider in pa._LOCAL_KINDS) if local_only is None else local_only,
        capability_source=capability_source,
    )


class _DummyDB:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _patch_common(
    monkeypatch,
    *,
    registry: ModelRegistry,
    instances: dict[ProviderKind, list[ResolvedProvider]] | None = None,
    loaded_by_node: dict[str, list[tuple[str, float | None]]] | None = None,
    installed_quants: list[str] | None = None,
    installed_configs: dict[str, dict] | None = None,
    ggufs: list | None = None,
    vllm_local: list[dict] | None = None,
    assigned_by_slot: dict[str, str | None] | None = None,
):
    monkeypatch.setattr(pa, "_registry", lambda: registry)
    inst_map = instances or {}
    monkeypatch.setattr(
        pa.provider_registry,
        "list_instances",
        lambda kind: list(inst_map.get(kind, [])),
    )

    loaded_map = loaded_by_node or {}

    async def fake_node_loaded(inst: ResolvedProvider):
        return list(loaded_map.get(inst.name, []))

    monkeypatch.setattr(pa, "_node_loaded_models", fake_node_loaded)
    monkeypatch.setattr(strata_manager, "installed_quants", lambda: list(installed_quants or []))
    cfg_map = installed_configs or {}
    monkeypatch.setattr(
        strata_manager,
        "_installed_config",
        lambda vid: dict(cfg_map.get(vid, {})),
    )

    async def fake_ggufs():
        return list(ggufs or [])

    monkeypatch.setattr(llamacpp_manager, "list_gguf_models", fake_ggufs)
    monkeypatch.setattr(vllm_manager, "list_local_models", lambda: list(vllm_local or []))

    slot_map = assigned_by_slot or {}
    monkeypatch.setattr(pa, "_slot_current_model", lambda slot, _reg: slot_map.get(slot))


@pytest.mark.asyncio
async def test_live_models_keeps_only_installed_strata_families(monkeypatch):
    registry = ModelRegistry(
        providers={},
        models={
            "strata_ling_3_2_air": _cap("strata_ling_3_2_air", ProviderKind.STRATA, "ling-3.2-air"),
            "strata_swift_1_5": _cap("strata_swift_1_5", ProviderKind.STRATA, "swift-1.5"),
            "strata_qwen4_35b_a3b": _cap(
                "strata_qwen4_35b_a3b", ProviderKind.STRATA, "qwen4-35b-a3b"
            ),
            "strata_maya_ling_3_2_air": _cap(
                "strata_maya_ling_3_2_air", ProviderKind.STRATA, "ling-3.2-air"
            ),
        },
        routes={},
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        installed_quants=["ling-3.2-air-SQ-96", "swift-IQ2_XS"],
    )

    items = await pa.live_models(db=_DummyDB())
    keys = {item.key for item in items}

    assert keys == {"strata_ling_3_2_air", "strata_swift_1_5"}
    assert "strata_qwen4_35b_a3b" not in keys
    assert "strata_maya_ling_3_2_air" not in keys


@pytest.mark.asyncio
async def test_live_models_resolves_strata_variant_alias_without_duplicate(monkeypatch):
    registry = ModelRegistry(
        providers={},
        models={
            "strata_ling_3_2_air": _cap("strata_ling_3_2_air", ProviderKind.STRATA, "ling-3.2-air"),
            # Stale synthetic discovered entry from an earlier discovery pass.
            "strata_ling_3_2_air_sq_96": _cap(
                "strata_ling_3_2_air_sq_96",
                ProviderKind.STRATA,
                "ling-3.2-air-sq-96",
                capability_source="discovered",
            ),
        },
        routes={},
    )
    strata_node = ResolvedProvider(
        kind=ProviderKind.STRATA,
        base_url="http://strata:8080",
        is_local=True,
        name="infra-strata-1",
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        instances={ProviderKind.STRATA: [strata_node]},
        loaded_by_node={"infra-strata-1": [("ling-3.2-air-sq-96", None)]},
        installed_quants=["ling-3.2-air-SQ-96"],
        installed_configs={"ling-3.2-air-SQ-96": {"model_name": "ling-3.2-air-sq-96"}},
    )

    items = await pa.live_models(db=_DummyDB())
    by_key = {item.key: item for item in items}

    assert list(by_key.keys()) == ["strata_ling_3_2_air"]
    assert by_key["strata_ling_3_2_air"].loaded is True
    assert by_key["strata_ling_3_2_air"].node == "infra-strata-1"
    assert "strata_ling_3_2_air_sq_96" not in by_key


@pytest.mark.asyncio
async def test_live_models_hides_llamacpp_and_vllm_when_no_local_models(monkeypatch):
    registry = ModelRegistry(
        providers={},
        models={
            "llamacpp_active": _cap("llamacpp_active", ProviderKind.LLAMACPP, "local"),
            "vllm_active": _cap("vllm_active", ProviderKind.VLLM, "local"),
        },
        routes={},
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        ggufs=[],
        vllm_local=[],
    )

    items = await pa.live_models(db=_DummyDB())
    assert items == []

    # When files exist on disk, both single-server entries appear even while stopped.
    _patch_common(
        monkeypatch,
        registry=registry,
        ggufs=[SimpleNamespace(name="qwen3.gguf")],
        vllm_local=[{"name": "Qwen2.5-7B-AWQ"}],
    )
    items_with_files = await pa.live_models(db=_DummyDB())
    assert {item.key for item in items_with_files} == {"llamacpp_active", "vllm_active"}


@pytest.mark.asyncio
async def test_live_models_filters_unconfigured_cloud_providers(monkeypatch):
    registry = ModelRegistry(
        providers={},
        models={
            "claude_sonnet_anthropic": _cap(
                "claude_sonnet_anthropic",
                ProviderKind.ANTHROPIC,
                "claude-sonnet-4-5",
                local_only=False,
                status=ModelStatus.PRODUCTION,
            ),
            "openrouter_gpt5": _cap(
                "openrouter_gpt5",
                ProviderKind.OPENROUTER,
                "openai/gpt-5",
                local_only=False,
                status=ModelStatus.PRODUCTION,
            ),
        },
        routes={},
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        instances={
            ProviderKind.ANTHROPIC: [
                ResolvedProvider(
                    kind=ProviderKind.ANTHROPIC,
                    base_url="https://api.anthropic.com",
                    is_local=False,
                    api_key="",
                    name="anthropic (default)",
                )
            ],
            ProviderKind.OPENROUTER: [
                ResolvedProvider(
                    kind=ProviderKind.OPENROUTER,
                    base_url="https://openrouter.ai/api/v1",
                    is_local=False,
                    api_key="sk-test",
                    name="openrouter (default)",
                )
            ],
        },
    )

    items = await pa.live_models(db=_DummyDB())
    assert [item.key for item in items] == ["openrouter_gpt5"]


@pytest.mark.asyncio
async def test_live_models_keeps_assigned_models_and_slot_candidates_respects_filter(monkeypatch):
    registry = ModelRegistry(
        providers={},
        models={
            "strata_ling_3_2_air": _cap("strata_ling_3_2_air", ProviderKind.STRATA, "ling-3.2-air"),
            "strata_qwen4_35b_a3b": _cap(
                "strata_qwen4_35b_a3b", ProviderKind.STRATA, "qwen4-35b-a3b"
            ),
            "strata_ling_3_2_air_sq_96": _cap(
                "strata_ling_3_2_air_sq_96",
                ProviderKind.STRATA,
                "ling-3.2-air-sq-96",
                capability_source="discovered",
            ),
            "llamacpp_active": _cap("llamacpp_active", ProviderKind.LLAMACPP, "local"),
            "claude_sonnet_anthropic": _cap(
                "claude_sonnet_anthropic",
                ProviderKind.ANTHROPIC,
                "claude-sonnet-4-5",
                local_only=False,
                status=ModelStatus.PRODUCTION,
            ),
        },
        routes={},
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        installed_quants=["ling-3.2-air-SQ-96"],
        assigned_by_slot={"ocr_fast": "llamacpp_active"},
    )
    monkeypatch.setattr(
        pa.provider_registry,
        "catalog_availability",
        lambda _models: {},
    )

    live = await pa.live_models(db=_DummyDB())
    assert {item.key for item in live} == {"strata_ling_3_2_air", "llamacpp_active"}

    cands_ocr = await pa.slot_candidates("ocr_fast")
    assert {c.key for c in cands_ocr} == {"strata_ling_3_2_air", "llamacpp_active"}

    cands_email = await pa.slot_candidates("agent_email")
    assert {c.key for c in cands_email} == {"strata_ling_3_2_air"}


def test_strata_collect_disk_and_quants_reports_per_quant_context_choices(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    _installed, _orphans, _ram, _runtime, _active_cfg, quants = (
        strata_manager._collect_disk_and_quants_sync(
            desired={"id": strata_manager.DEFAULT_QUANT, "context": strata_manager.DEFAULT_CONTEXT},
            maya_installed=False,
            active_dl_vid=None,
        )
    )
    by_id = {q["id"]: q for q in quants}
    assert by_id["ling-3.2-air-SQ-96"]["context_choices"] == list(
        strata_manager.context_choices("ling-3.2-air-SQ-96")
    )
    assert by_id["qwen4-35b-a3b-UD-IQ3_XXS"]["context_choices"] == list(
        strata_manager.QWEN4_GGUF_CONTEXTS
    )


@pytest.mark.asyncio
async def test_strata_vs_maya_collision_resolves_official_strata_and_hides_uninstalled_maya(
    monkeypatch,
):
    """Alphabetically earlier strata_maya_qwen4_35b_a3b must never hijack agent slots,
    live_models, slot_candidates, _loaded_node_for, or loop_supported capability lookup
    when only official Strata qwen4-35b-a3b-UD-IQ4_XS is installed."""
    from app.ai import agent_config as ac
    from app.ai import gpu_runtime
    from app.ai.model_registry import resolve_catalog_key, resolve_model_capability

    # Insertion order intentionally mirrors Postgres alphabetical ordering (maya before qwen4).
    registry = ModelRegistry(
        providers={},
        models={
            "strata_maya_qwen4_35b_a3b": _cap(
                "strata_maya_qwen4_35b_a3b",
                ProviderKind.STRATA,
                "qwen4-35b-a3b",
                status=ModelStatus.PRODUCTION,
            ).model_copy(update={"loop_supported": False}),
            "strata_qwen4_35b_a3b": _cap(
                "strata_qwen4_35b_a3b",
                ProviderKind.STRATA,
                "qwen4-35b-a3b",
                status=ModelStatus.PRODUCTION,
            ).model_copy(update={"loop_supported": True}),
        },
        routes={},
    )
    _patch_common(
        monkeypatch,
        registry=registry,
        installed_quants=["qwen4-35b-a3b-UD-IQ4_XS"],
    )
    monkeypatch.setattr(gpu_runtime, "strata_engine", lambda: "strata")
    monkeypatch.setattr(
        pa.provider_registry,
        "catalog_availability",
        lambda _models: {},
    )
    cfg = ac.BuiltinAgentConfig(
        provider="strata",
        model="qwen4-35b-a3b",
        orchestrator_provider="strata",
        orchestrator_model="qwen4-35b-a3b",
        compression_provider="strata",
        compression_model="qwen4-35b-a3b",
        auditor_provider="strata",
        auditor_model="qwen4-35b-a3b",
        main_model="strata_qwen4_35b_a3b",
    )
    monkeypatch.setattr(ac, "get_builtin_agent_config", lambda: cfg)

    # Restore real _slot_current_model for agent slots to exercise _key_for_raw.
    monkeypatch.setattr(
        pa,
        "_slot_current_model",
        lambda slot, reg: (
            pa._key_for_raw(
                reg,
                cfg.orchestrator_model,
                provider=cfg.orchestrator_provider,
                preferred_key=cfg.orchestrator_model_key or cfg.main_model,
            )
            if slot == "agent_orchestrator"
            else (
                pa._key_for_raw(
                    reg,
                    cfg.compression_model,
                    provider=cfg.compression_provider,
                    preferred_key=cfg.compression_model_key or cfg.main_model,
                )
                if slot == "agent_compression"
                else (
                    pa._key_for_raw(
                        reg,
                        cfg.auditor_model,
                        provider=cfg.auditor_provider,
                        preferred_key=cfg.auditor_model_key or cfg.main_model,
                    )
                    if slot == "agent_auditor"
                    else None
                )
            )
        ),
    )

    assert (
        resolve_catalog_key(registry, "qwen4-35b-a3b", provider="strata") == "strata_qwen4_35b_a3b"
    )
    resolved_cap = resolve_model_capability(registry, "qwen4-35b-a3b", provider="strata")
    assert resolved_cap is not None and resolved_cap.loop_supported is True

    autoswitch_idx = pa._installed_autoswitch_models()
    assert pa._loaded_node_for(registry.models["strata_qwen4_35b_a3b"], autoswitch_idx) is not None
    assert pa._loaded_node_for(registry.models["strata_maya_qwen4_35b_a3b"], autoswitch_idx) is None

    live = await pa.live_models(db=_DummyDB())
    assert {item.key for item in live} == {"strata_qwen4_35b_a3b"}

    cands = await pa.slot_candidates("agent_orchestrator")
    assert {c.key for c in cands} == {"strata_qwen4_35b_a3b"}


def test_invoice_ocr_fallback_and_primary_deduplicate_tail(monkeypatch):
    """Repeatedly switching main_model across ocr_fast + ocr_large must not accumulate duplicates."""
    from app.ai import assignment_groups as ag
    from app.ai import task_routing as tr
    from app.ai.schemas import AITask
    from app.ai.task_routing import TaskRouting

    state = {
        AITask.INVOICE_OCR: TaskRouting(
            task=AITask.INVOICE_OCR,
            models=[
                "ollama_qwen4_256k_latest",
                "ollama_qwen4_256k_latest",
                "strata_swift_1_5",
                "strata_swift_1_5",
            ],
            local_only=True,
        )
    }
    monkeypatch.setattr(tr, "get_routing_for", lambda task: state[task])
    monkeypatch.setattr(
        tr, "save_task_routing", lambda task, routing: state.__setitem__(task, routing)
    )
    monkeypatch.setattr(ag, "get_routing_for", lambda task: state[task])
    monkeypatch.setattr(
        ag, "save_task_routing", lambda task, routing: state.__setitem__(task, routing)
    )
    monkeypatch.setattr(ag, "_is_local_key", lambda _k: True)
    monkeypatch.setattr(ag, "policy_filtered_tail", lambda _t, _m, tail: tail)
    monkeypatch.setattr(ag, "prune_dead_keys", lambda tail: (tail, []))

    ag._set_primary(AITask.INVOICE_OCR, "strata_qwen4_35b_a3b")
    pa._set_ocr_fallback("strata_qwen4_35b_a3b")
    assert state[AITask.INVOICE_OCR].models == [
        "strata_qwen4_35b_a3b",
        "strata_qwen4_35b_a3b",
        "ollama_qwen4_256k_latest",
        "strata_swift_1_5",
    ]
    assert pa._get_ocr_fallback() == "strata_qwen4_35b_a3b"
