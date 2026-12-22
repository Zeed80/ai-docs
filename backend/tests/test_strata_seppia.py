"""Tests for Seppia (sfumato-ai/seppia) engine integration and shared-weight reuse."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.ai import gpu_lock, gpu_runtime, model_registry, provider_registry
from app.ai.providers import (
    openai_compatible,
    seppia_lifecycle,
    strata_catalog,
    strata_manager,
)
from app.ai.schemas import AIRequest, AITask, ChatMessage, ProviderKind


def test_bundled_catalog_contains_seppia_families_and_survives_merge():
    bundled = strata_catalog.load_bundled_catalog()
    seppia_fams = {f.id: f for f in bundled.families if f.engine == "seppia"}
    assert {
        "seppia_qwen4",
        "seppia_nemochonk",
        "seppia_inkling2",
        "seppia_qwen36",
        "seppia_deepseek41",
    }.issubset(seppia_fams)

    # Simulate an older durable catalog snapshot that had only Strata/Maya entries.
    legacy_only = bundled.model_copy(
        update={
            "families": [f for f in bundled.families if f.engine != "seppia"],
            "variants": [v for v in bundled.variants if v.engine != "seppia"],
        }
    )
    upgraded, counts = strata_catalog.merge_curated_bundled(legacy_only)
    assert counts["changed"] is True
    upgraded_fams = {f.id for f in upgraded.families if f.engine == "seppia"}
    upgraded_vars = {v.id for v in upgraded.variants if v.engine == "seppia"}
    assert "seppia_qwen4" in upgraded_fams
    assert "seppia-qwen4-35b-a3b-UD-Q4_K_XL" in upgraded_vars
    assert "seppia-nemochonk-maya-l" in upgraded_vars
    assert "seppia-deepseek-1214-maya-xs" in upgraded_vars


def test_shared_gguf_weights_detected_and_protected_from_accidental_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_root = tmp_path / "strata-data"
    models = data_root / "Strata-data" / "models"

    # 1. Qwen4 split GGUF + mmproj (downloaded by Strata)
    q4_dir = models / "qwen4-35b-a3b"
    q4_dir.mkdir(parents=True)
    (q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
    (q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
    (q4_dir / "mmproj-BF16.gguf").write_bytes(b"GGUF" + b"\x00" * 512)

    # 2. NemoChonk Maya-L split GGUF + vision mmproj (downloaded by Project Maya)
    nc_dir = models / "NemoChonk-Nano-95B-A7B-Preview" / "Maya-L"
    nc_vis = models / "NemoChonk-Nano-95B-A7B-Preview" / "vision"
    nc_dir.mkdir(parents=True)
    nc_vis.mkdir(parents=True)
    (nc_dir / "NemoChonk-Nano-95B-A7B-Preview-Maya-L-MXFP4-00001-of-00002.gguf").write_bytes(
        b"GGUF" + b"\x00" * 1024
    )
    (nc_dir / "NemoChonk-Nano-95B-A7B-Preview-Maya-L-MXFP4-00002-of-00002.gguf").write_bytes(
        b"GGUF" + b"\x00" * 1024
    )
    (nc_vis / "mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf").write_bytes(
        b"GGUF" + b"\x00" * 256
    )

    # 3. DeepSeek Maya-XS 5-part GGUF (downloaded by Project Maya)
    ds_dir = models / "DeepSeek-V4.1-Flash-1214-Maya-GGUF" / "Maya-XS"
    ds_dir.mkdir(parents=True)
    for idx in range(1, 6):
        (ds_dir / f"DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-0000{idx}-of-00005.gguf").write_bytes(
            b"GGUF" + b"\x00" * 1024
        )

    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: tmp_path / "no-extra")

    installed = strata_manager.installed_quants()
    assert "seppia-qwen4-35b-a3b-UD-Q4_K_XL" in installed
    assert "seppia-nemochonk-maya-l" in installed
    assert "seppia-deepseek-1214-maya-xs" in installed

    found_q4 = strata_manager.seppia_weights_on_disk("seppia-qwen4-35b-a3b-UD-Q4_K_XL")
    assert found_q4 is not None
    assert (
        found_q4["model_path"]
        == "/data/Strata-data/models/qwen4-35b-a3b/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
    )
    assert found_q4["mmproj_path"] == "/data/Strata-data/models/qwen4-35b-a3b/mmproj-BF16.gguf"

    # Incomplete split shard (missing part 2) must NOT be treated as installed.
    (q4_dir / "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    assert "seppia-qwen4-35b-a3b-UD-IQ4_XS" not in strata_manager.installed_quants()

    # Pure shared mirror without seppia-<tag>.json must be loadable but NOT deletable.
    _inst, _orph, _ram, _rt, _cfg, quants = strata_manager._collect_disk_and_quants_sync(
        desired=strata_manager.read_desired(),
        maya_installed=True,
        seppia_installed=True,
        active_dl_vid=None,
    )
    q4_row = next(q for q in quants if q["id"] == "seppia-qwen4-35b-a3b-UD-Q4_K_XL")
    assert q4_row["installed"] is True
    assert q4_row["loadable"] is True
    assert q4_row["deletable"] is False
    assert "общие веса" in (q4_row["delete_blocker"] or "").lower()


@pytest.mark.asyncio
async def test_delete_seppia_shared_config_preserves_shared_gguf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_root = tmp_path / "strata-data"
    q4_dir = data_root / "Strata-data" / "models" / "qwen4-35b-a3b"
    q4_dir.mkdir(parents=True)
    shard1 = q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
    shard2 = q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf"
    shard1.write_bytes(b"GGUF" + b"\x00" * 1024)
    shard2.write_bytes(b"GGUF" + b"\x00" * 1024)

    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: tmp_path / "no-extra")
    monkeypatch.setattr(seppia_lifecycle, "installer_variant", AsyncMock(return_value=None))

    cfg_path = strata_manager.ensure_seppia_config("seppia-qwen4-35b-a3b-UD-Q4_K_XL")
    assert cfg_path is not None and cfg_path.is_file()

    freed = await strata_manager.delete_quant("seppia-qwen4-35b-a3b-UD-Q4_K_XL")
    assert freed == 0.0
    assert not cfg_path.exists()
    # Shared GGUF weights owned with Strata MUST remain intact!
    assert shard1.is_file() and shard2.is_file()


def test_seppia_phase_distinguishes_loading_ready_and_unloaded():
    assert (
        strata_manager._phase(
            "running",
            {"status": "loading", "ok": True, "ready": False, "model": "qwen4-35b-a3b"},
            [],
        )
        == "loading"
    )
    assert (
        strata_manager._phase(
            "running",
            {"status": "ok", "ok": True, "ready": True, "model": "qwen4-35b-a3b"},
            [],
        )
        == "ready"
    )
    assert (
        strata_manager._phase(
            "running",
            {
                "status": "loading",
                "ok": True,
                "ready": False,
                "model": "qwen4-35b-a3b",
                "model_state": "unloaded",
            },
            [],
        )
        == "unloaded"
    )


def test_seppia_runtime_routing_and_catalog_key_engine(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gpu_runtime, "strata_engine", lambda: "seppia")
    assert gpu_runtime.engine_display_name() == "Seppia"
    assert gpu_runtime.is_embedded_strata("http://seppia:8080") is True
    assert model_registry.strata_catalog_key_engine("strata_seppia_qwen4_35b_a3b") == "seppia"
    assert model_registry.strata_catalog_key_engine("strata_glm53_flash") == "maya"
    assert model_registry.strata_catalog_key_engine("strata_qwen4_35b_a3b") == "strata"

    rewritten = provider_registry._maybe_rewrite_maya_url(
        provider_registry.ResolvedProvider(
            kind=ProviderKind.STRATA,
            base_url="http://strata:8080/v1",
            is_local=True,
        )
    )
    assert rewritten.base_url == "http://seppia:8080/v1"


def test_seppia_openai_params_map_thinking_budget_and_skip_loop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gpu_runtime, "strata_engine", lambda: "seppia")
    req = AIRequest(
        task=AITask.ENGINEERING_REASONING,
        messages=[ChatMessage(role="user", content="hi")],
        loop=True,
        metadata={"inference_params": {"reasoning_budget_tokens": 2048}},
    )
    assert openai_compatible._loop_params(req, "strata", "http://seppia:8080") == {}
    inf = openai_compatible._inference_params(req, provider_kind="strata")
    assert inf.get("thinking_budget_tokens") == 2048
    assert "reasoning_budget_tokens" not in inf


def test_seppia_settings_kv_and_drafter_choices():
    eff_q4 = strata_manager.effective_variant_settings("seppia-qwen4-35b-a3b-UD-Q4_K_XL")
    assert "seal2" in eff_q4["kv_type_choices"]
    assert "k8v4" not in eff_q4["kv_type_choices"]
    assert "hybrid" in eff_q4["drafting_choices"]
    assert eff_q4["vision_device_choices"] == ["auto", "dynamic", "resident"]

    eff_ik = strata_manager.effective_variant_settings("seppia-inkling-2-mini-UD-IQ4_XS")
    assert "k8v4" in eff_ik["kv_type_choices"]
    # Inkling-2 GGUF without DFlash2 sidecar defaults drafter to "none" (no BF16 embed for DSpark).
    assert eff_ik["drafting"] == "none"

    eff_ds = strata_manager.effective_variant_settings("seppia-deepseek-1214-maya-xs")
    assert eff_ds["kv_type_choices"] == ["fp8", "bf16"]


def test_gpu_lock_unload_seppia(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

    def _fake_urlopen(req_or_url, timeout=10):
        if isinstance(req_or_url, str):
            calls.append((req_or_url, {}))
            return _Resp(json.dumps({"status": "ok", "ready": True}).encode())
        calls.append((req_or_url.full_url, dict(req_or_url.header_items())))
        return _Resp(b'{"status":"ok","state":"unloaded"}')

    monkeypatch.setattr(gpu_lock.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(gpu_lock, "_strata_api_key", lambda: "secret-key")
    assert gpu_lock.unload_seppia() is True
    assert calls[0][0].endswith("/health")
    assert calls[1][0].endswith("/admin/models/unload")
    assert calls[1][1].get("X-admin-key") == "secret-key"


def test_seppia_dockerfiles_and_prebuilt_script_verify_sha256():
    assert "SHA256SUMS.txt" in seppia_lifecycle.BUILD_PREBUILT_SCRIPT
    assert "sha256sum" in seppia_lifecycle.BUILD_PREBUILT_SCRIPT
    assert "seppia --version" in seppia_lifecycle.BUILD_PREBUILT_SCRIPT
    src_df = seppia_lifecycle.render_source_dockerfile(
        devel_base="nvidia/cuda:13.0.0-devel-ubuntu24.04",
        runtime_base="nvidia/cuda:13.0.0-runtime-ubuntu24.04",
        version="0.8.2",
        commit="abc123",
        cuda_archs="86",
    )
    assert "seppia-src-ccache" in src_df
    assert '-DCMAKE_CUDA_ARCHITECTURES="86"' in src_df


@pytest.mark.asyncio
async def test_seppia_start_server_stops_strata_and_maya(monkeypatch: pytest.MonkeyPatch):
    stopped: list[str] = []
    started: list[str] = []

    monkeypatch.setattr(
        seppia_lifecycle,
        "find_container",
        AsyncMock(return_value={"Id": "seppia-1", "State": "exited"}),
    )
    monkeypatch.setattr(
        strata_manager,
        "_find_container",
        AsyncMock(return_value={"Id": "strata-1", "State": "running"}),
    )
    monkeypatch.setattr(
        strata_manager,
        "_container_action",
        AsyncMock(side_effect=lambda action, **kw: stopped.append(f"strata:{action}")),
    )
    from app.ai.providers import maya_lifecycle

    monkeypatch.setattr(
        maya_lifecycle,
        "stop_server",
        AsyncMock(side_effect=lambda: stopped.append("maya:stop")),
    )

    class _FakeDocker:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, path, **kw):
            started.append(path)
            resp = MagicMock()
            resp.status_code = 204
            resp.text = ""
            return resp

    monkeypatch.setattr(strata_manager, "_docker", lambda: _FakeDocker())
    await seppia_lifecycle.start_server()
    assert stopped == ["strata:stop", "maya:stop"]
    assert started == ["/containers/seppia-1/start"]
