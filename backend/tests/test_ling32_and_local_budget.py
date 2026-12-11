"""Stage 1B tests: Ling-3.2-Air sizing/config/sampling guards, Anthropic usage receipts, and E21 local/operator-cloud budget gating."""

from __future__ import annotations

import json
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config
from app.ai.planner_budget_context import DetachedPlannerBudgetContext
from app.ai.providers import maya_lifecycle, strata_lifecycle, strata_manager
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


def test_ling32_config_keys_and_args(monkeypatch):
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
    assert args["--vision-max-pixels"] == "4194304"
    assert args["--vram-budget-gib"] is None

    auto_runtime = {
        **runtime,
        "ling32_turbo_ssd": False,
        "ling32_vision_device": "auto",
        "ling32_vision_max_pixels": 2097152,
    }
    auto_args = strata_manager._config_args(auto_runtime, "ling-3.2-air-SQ-96")
    assert auto_args["--turbo-ssd"] is None
    assert auto_args["--vision-device"] is None
    assert auto_args["--vision-max-pixels"] == "2097152"
    assert auto_args["--vram-budget-gib"] is None

    # GPU vision on <= 32.5 GB cards reserves headroom for CUDA Graph + 4 MP ViT.
    gpu_runtime = {**runtime, "ling32_vision_device": "gpu"}
    monkeypatch.setenv("GPU_TOTAL_VRAM_GB", "24")
    gpu_args_24 = strata_manager._config_args(gpu_runtime, "ling-3.2-air-SQ-96")
    assert gpu_args_24["--vram-budget-gib"] == "19.5"

    monkeypatch.setenv("GPU_TOTAL_VRAM_GB", "48")
    gpu_args_48 = strata_manager._config_args(gpu_runtime, "ling-3.2-air-SQ-96")
    assert gpu_args_48["--vram-budget-gib"] is None

    # strata-vision GGUF configs lift the 300-token CPU default up to 4096 tokens.
    merged_vis = strata_manager.merge_run_config(
        {"vision": {"exe": "/opt/strata/strata-vision", "max_tokens": 300}},
        {},
        {},
    )
    assert merged_vis["vision"]["max_tokens"] == 4096

    # Inkling disables Strata's 0.8 MP CPU picture downscaling cap.
    ink_keys = strata_manager._config_keys(runtime, "inkling-2-mini-SQ-20")
    assert ink_keys["inkling_image_max_mp"] == 0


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


@pytest.mark.asyncio
async def test_strata_config_bak_auto_recovery_and_delete_cleanup(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    extra_root = tmp_path / "extra"
    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: extra_root)
    monkeypatch.setattr(strata_manager, "extra_strata_data_dir", lambda: extra_root / "Strata-data")
    strata_manager.invalidate_status_cache()

    model_file = (
        data_root
        / strata_manager.STRATA_DATA
        / "models"
        / "ling-3.2-air"
        / "Ling-3.2-Air-SQ-96.strata"
    )
    _make_sparse(model_file, 1024)

    valid_bak = Path(f"{strata_manager._config_path('ling-3.2-air-SQ-96')}.bak")
    valid_bak.parent.mkdir(parents=True, exist_ok=True)
    valid_bak.write_text(
        json.dumps(
            {
                "exe": "/opt/strata/bin/strata-ling32",
                "args": [
                    "--model",
                    "/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-SQ-96.strata",
                    "--max-context",
                    "65536",
                ],
            }
        ),
        encoding="utf-8",
    )

    missing_bak = Path(f"{strata_manager._config_path('ling-3.2-air-SQ-48')}.bak")
    missing_bak.write_text(
        json.dumps(
            {
                "exe": "/opt/strata/bin/strata-ling32",
                "args": [
                    "--model",
                    "/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-SQ-48.strata",
                ],
            }
        ),
        encoding="utf-8",
    )

    installed = strata_manager.installed_quants()
    assert "ling-3.2-air-SQ-96" in installed
    assert strata_manager._config_path("ling-3.2-air-SQ-96").is_file()
    assert "ling-3.2-air-SQ-48" not in installed
    assert not strata_manager._config_path("ling-3.2-air-SQ-48").exists()

    # Deleting the variant must also unlink `.json.bak` so it cannot auto-recover.
    async def _no_installer():
        return None

    async def _v01_server():
        return {"version": "0.1.45"}

    monkeypatch.setattr(strata_lifecycle, "installer_variant", _no_installer)
    monkeypatch.setattr(strata_lifecycle, "server_version", _v01_server)
    await strata_manager.delete_quant("ling-3.2-air-SQ-96")
    assert not valid_bak.exists()
    assert "ling-3.2-air-SQ-96" not in strata_manager.installed_quants()


def test_shared_qwen4_ple_shard_is_not_counted_as_leftover(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    extra_root = tmp_path / "extra"
    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: extra_root)
    monkeypatch.setattr(strata_manager, "extra_strata_data_dir", lambda: extra_root / "Strata-data")

    qwen4_dir = data_root / strata_manager.STRATA_DATA / "models" / "qwen4-35b-a3b"
    iq4_shard1 = qwen4_dir / "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
    shared_ple = qwen4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf"
    _make_sparse(iq4_shard1, 1_000_000_000)
    _make_sparse(shared_ple, 5_000_000_000)

    assert (
        strata_manager._shape_variant_size_gb(
            "qwen4-35b-a3b-UD-Q4_K_XL", exclude_installed_refs=True
        )
        is None
    )
    assert (
        strata_manager._shape_variant_files("qwen4-35b-a3b-UD-Q4_K_XL", exclude_installed_refs=True)
        == []
    )

    q4_shard1 = qwen4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
    _make_sparse(q4_shard1, 2_000_000_000)
    assert (
        strata_manager._shape_variant_size_gb(
            "qwen4-35b-a3b-UD-Q4_K_XL", exclude_installed_refs=True
        )
        == 7.0
    )


def test_entrypoint_script_safe_reinstall_and_refresh_flags():
    script = strata_lifecycle.ENTRYPOINT_SCRIPT
    assert 'rm -f "$cfg"' not in script
    assert '[ "${REINSTALL:-0}" = "1" ]' in script
    assert '--refresh-draft-layer "$cfg"' in script
    assert "--mtp on" in script
    assert "REFRESH_MODEL_FILES" in script
    assert "LING32_MTP_MODE" in script
    subprocess.run(["sh", "-n", "-c", script], check=True)


@pytest.mark.asyncio
async def test_update_installed_strata_writes_refresh_env_and_launches_installer(
    tmp_path, monkeypatch
):
    data_root = tmp_path / "data"
    extra_root = tmp_path / "extra"
    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: extra_root)
    monkeypatch.setattr(strata_manager, "extra_strata_data_dir", lambda: extra_root / "Strata-data")
    strata_manager.invalidate_status_cache()

    with pytest.raises(
        strata_manager.StrataError, match="не установлена — сначала скачайте её из каталога"
    ):
        await strata_manager.update_installed_strata("ling-3.2-air-SQ-96")

    cfg_path = strata_manager._config_path("ling-3.2-air-SQ-96")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "exe": "/opt/strata/bin/strata-ling32",
                "args": [
                    "--model",
                    "/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-SQ-96.strata",
                    "--max-context",
                    "65536",
                    "--vision",
                ],
            }
        ),
        encoding="utf-8",
    )
    strata_manager.write_runtime(ling32_mtp_mode="on")

    calls: list[tuple[str, str]] = []

    async def _no_installer():
        return None

    async def _fake_run_installer(vid: str, env_file: str) -> None:
        calls.append((vid, env_file))

    monkeypatch.setattr(strata_lifecycle, "installer_variant", _no_installer)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", _no_installer)
    monkeypatch.setattr(strata_lifecycle, "run_installer", _fake_run_installer)

    vid = await strata_manager.update_installed_strata("ling-3.2-air-SQ-96")
    assert vid == "ling-3.2-air-SQ-96"
    assert calls == [("ling-3.2-air-SQ-96", "/data/aiw-install.env")]

    env_text = (data_root / strata_manager.INSTALL_ENV_FILE_NAME).read_text(encoding="utf-8")
    assert "REFRESH_MODEL_FILES=1" in env_text
    assert "LING32_MTP_MODE=on" in env_text
    assert "INSTALL_ONLY=1" in env_text
    assert "CONTEXT=65536" in env_text
    assert "VISION=yes" in env_text


def test_strata_config_strips_ling32_flags_from_qwen4_and_swift_snapshots(tmp_path, monkeypatch):
    """Non-Ling32 profiles must strip --turbo-ssd, --vision-device, and ling32_mtp_mode
    from args, user_args, args_written, and args_derived, and aiw-runtime.json must
    include per-tag scoped settings so side installs cannot cross-pollinate families."""
    from app.ai.providers import strata_manager

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    install_dir = tmp_path / "install"
    launch_dir = tmp_path / "state" / "strata" / "launch"
    install_dir.mkdir(parents=True)
    launch_dir.mkdir(parents=True)

    polluted_args = [
        "--pack",
        "/data/Strata-data/packs/qwen4-35b-a3b-ud-iq4_xs",
        "--turbo-ssd",
        "--vision-device",
        "gpu",
        "--vision-max-pixels",
        "1000000",
        "--conversation-cache-mib",
        "4096",
    ]
    polluted_cfg = {
        "exe": "component:strata-q4-lite",
        "args": list(polluted_args),
        "user_args": ["--turbo-ssd", "--vision-device", "gpu", "--vision-max-pixels", "1000000"],
        "args_written": list(polluted_args),
        "args_derived": list(polluted_args),
        "ling32_mtp_mode": "on",
    }
    qwen_path = install_dir / "strata-qwen4-35b-a3b-ud-iq4_xs.json"
    qwen_launch = launch_dir / "docker-qwen4-35b-a3b-ud-iq4_xs.json"
    qwen_path.write_text(json.dumps(polluted_cfg), encoding="utf-8")
    qwen_launch.write_text(json.dumps(polluted_cfg), encoding="utf-8")

    # Desired currently points to Ling-3.2-Air while Qwen4 is also installed.
    (tmp_path / "aiw.env").write_text(
        "FAMILY=ling-3.2-air\nMODEL=SQ-96\nSETUP_ID=ling-3.2-air-SQ-96\nCONTEXT=131072\nVISION=yes\n",
        encoding="utf-8",
    )
    strata_manager.write_runtime(ling32_turbo_ssd=True, ling32_vision_device="cpu")
    rt_body = json.loads((tmp_path / "aiw-runtime.json").read_text(encoding="utf-8"))
    assert "by_tag" in rt_body
    qwen_scoped = rt_body["by_tag"]["qwen4-35b-a3b-ud-iq4_xs"]
    assert qwen_scoped["config_args"]["--turbo-ssd"] is None
    assert qwen_scoped["config_args"]["--vision-device"] is None
    assert qwen_scoped["config_args"]["--vision-max-pixels"] is None
    assert qwen_scoped["config_keys"]["ling32_mtp_mode"] is None
    ling_scoped = rt_body["by_tag"]["ling-3.2-air-sq-96"]
    assert ling_scoped["config_args"]["--turbo-ssd"] is True
    assert ling_scoped["config_args"]["--vision-device"] == "cpu"
    assert ling_scoped["config_args"]["--vision-max-pixels"] == "4194304"

    with pytest.raises(strata_manager.StrataError, match="Разрешение Vision"):
        strata_manager.write_runtime(ling32_vision_max_pixels=123456)

    changed = strata_manager.apply_runtime_keys()
    assert "qwen4-35b-a3b-UD-IQ4_XS" in changed
    for path in (qwen_path, qwen_launch):
        cleaned = json.loads(path.read_text(encoding="utf-8"))
        assert "ling32_mtp_mode" not in cleaned
        for field in ("args", "user_args", "args_written", "args_derived"):
            argv = cleaned.get(field) or []
            assert "--turbo-ssd" not in argv, f"--turbo-ssd leaked in {path.name}:{field}"
            assert "--vision-device" not in argv, f"--vision-device leaked in {path.name}:{field}"
            assert "--vision-max-pixels" not in argv, (
                f"--vision-max-pixels leaked in {path.name}:{field}"
            )
