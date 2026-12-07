"""Tests for Project Maya integration, Ornith support, and Strata bugfixes."""

from __future__ import annotations

import pytest

from app.ai.providers import maya_lifecycle, strata_lifecycle, strata_manager


def test_ornith_family_supported_and_entrypoint_prefix_matches():
    assert strata_manager.variant_supported("ornith-1.5-35b-a3b-Q4_K_M") is True
    assert strata_manager.variant_engine("ornith-1.5-35b-a3b-Q4_K_M") == "strata"
    assert strata_manager.catalog_key("ornith-1.5-35b-a3b-Q4_K_M") == "strata_ornith_1_5_35b_a3b"
    assert 'ornith) prefix="ornith-1.5-35b-a3b-" ;;' in strata_lifecycle.ENTRYPOINT_SCRIPT


def test_maya_families_present_without_duplicating_deepseek():
    assert strata_manager.variant_engine("deepseek-v4.1-flash-maya-xs") == "maya"
    assert strata_manager.variant_engine("glm-maya-xs") == "maya"
    assert strata_manager.variant_engine("minimax-maya-xs") == "maya"
    assert strata_manager.variant_supported("deepseek-v4.1-flash-maya-xs") is True
    assert strata_manager.catalog_key("deepseek-v4.1-flash-maya-xs") == "strata_deepseek_v4_1_flash"
    assert strata_manager.family_supports_vision("deepseek41") is True
    assert strata_manager.family_supports_vision("glm53_flash") is True
    assert strata_manager.family_supports_vision("minimax_m31") is False


def test_shape_variant_size_returns_none_when_no_variant_files(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    family_dir = tmp_path / "Strata-data" / "models" / "inkling-2-mini"
    family_dir.mkdir(parents=True)
    # Only UD-Q4_K_XL exists; SQ-20 has zero matching files.
    (family_dir / "Inkling-2-Mini-UD-Q4_K_XL.gguf").write_bytes(b"x" * 1024)
    assert strata_manager._shape_variant_size_gb("inkling-2-mini-SQ-20") is None


@pytest.mark.asyncio
async def test_cleanup_partial_removes_leftover_files_only_when_uninstalled(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    leftover = tmp_path / "Strata-data" / "models" / "qwen36-UD-Q4_K_XL"
    leftover.mkdir(parents=True)
    (leftover / "mmproj-F16.gguf").write_bytes(b"0" * 2000)

    async def no_dl():
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_dl)

    freed = await strata_manager.cleanup_partial("qwen36-UD-Q4_K_XL")
    assert freed >= 0.0
    assert not leftover.exists()


def test_maya_config_and_pack_paths_isolated_on_shared_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    cfg = strata_manager._config_path("deepseek-v4.1-flash-maya-xs")
    pack = strata_manager._pack_dir("deepseek-v4.1-flash-maya-xs")
    assert cfg == tmp_path / "maya" / "configs" / "maya-deepseek-maya-xs.json"
    assert pack == tmp_path / "maya" / "packs" / "deepseek-maya-xs"
    assert strata_manager.models_dir() == tmp_path / "Strata-data" / "models"


def test_merge_curated_promotes_discovered_ornith_with_placeholder_setup_id():
    from app.ai.providers.strata_catalog import (
        StrataFamily,
        StrataVariant,
        load_bundled_catalog,
        merge_curated_bundled,
    )

    prev = load_bundled_catalog().model_copy(deep=True)
    prev.families = [
        f for f in prev.families if f.id not in {"ornith", "glm53_flash", "minimax_m31"}
    ]
    prev.variants = [
        v for v in prev.variants if v.family not in {"ornith", "glm53_flash", "minimax_m31"}
    ]
    prev.families.append(
        StrataFamily(
            id="ornith",
            title="Ornith-1.5-35B-A3B",
            about="discovered",
            tag="ornith-",
            kind="unknown",
            catalog_key="strata_discovered_ornith",
            served_name="unsupported-ornith",
            runtime_profile="unknown",
            setup_policy="unknown",
            disk_layout="unknown",
            upstream_present=True,
            origin="official",
            capability={},
        )
    )
    prev.variants.append(
        StrataVariant(
            id="ornith-Q4_K_M",
            setup_id="ornith-Q4_K_M",
            family="ornith",
            model="Q4_K_M",
            label="discovered",
            download_gb=21.7,
            experts_gb=20.2,
            ram_gb=22,
            upstream_present=True,
            origin="official",
        )
    )

    merged, counts = merge_curated_bundled(prev)
    assert counts["changed"] is True
    ornith_fam = next(f for f in merged.families if f.id == "ornith")
    assert ornith_fam.runtime_profile == "qwen36_own"
    ornith_q4 = [v for v in merged.variants if v.family == "ornith" and v.model == "Q4_K_M"]
    assert len(ornith_q4) == 1
    assert ornith_q4[0].setup_id == "ornith-1.5-35b-a3b-Q4_K_M"
    assert any(f.id == "glm53_flash" and f.engine == "maya" for f in merged.families)
    assert any(f.id == "minimax_m31" and f.engine == "maya" for f in merged.families)


def test_strata_entrypoint_exports_loop_and_drafting_for_qwen4():
    script = strata_lifecycle.ENTRYPOINT_SCRIPT
    assert 'export LOOP="${QWEN4_LOOP:-off}"' in script
    assert 'export DRAFTING="mtp"' in script
    assert "Qwen4-35B-A3B-Loop.safetensors" in script
    assert "loop_needs_setup=1" in script


def test_maya_qwen4moe_build_and_entrypoint_mapping():
    assert "maya-qwen4moe" in maya_lifecycle.BUILD_FROM_RELEASE
    assert "-DQ4_CUDA_ARCHITECTURES" in maya_lifecycle.BUILD_FROM_RELEASE
    assert 'maya_qwen4) MAYA_ENGINE="maya-qwen4moe" ;;' in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT
    assert 'maya_qwen) MAYA_ENGINE="maya" ;;' in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT


def test_loop_params_only_sent_when_supported_and_safe(monkeypatch):
    from app.ai import gpu_runtime
    from app.ai.providers.openai_compatible import _loop_params
    from app.ai.schemas import AIRequest, AITask

    req_on = AIRequest(task=AITask.CLASSIFICATION, prompt="hi", loop=True)
    req_off = AIRequest(task=AITask.CLASSIFICATION, prompt="hi", loop=False)
    req_none = AIRequest(task=AITask.CLASSIFICATION, prompt="hi", loop=None)

    assert _loop_params(req_on, "ollama", "http://ollama:11434") == {}
    assert _loop_params(req_none, "strata", "http://strata:8080") == {}

    monkeypatch.setattr(gpu_runtime, "is_embedded_strata", lambda url: "strata:8080" in (url or ""))
    monkeypatch.setattr(strata_manager, "loop_configured", lambda: False)
    assert _loop_params(req_on, "strata", "http://strata:8080") == {}

    monkeypatch.setattr(strata_manager, "loop_configured", lambda: True)
    assert _loop_params(req_on, "strata", "http://strata:8080") == {"loop_passes": 2}
    assert _loop_params(req_off, "strata", "http://strata:8080") == {"loop_passes": 1}

    # External Strata node is never blocked by embedded loop_configured()
    assert _loop_params(req_on, "strata", "http://192.168.1.50:8090") == {"loop_passes": 2}
    assert _loop_params(req_off, "strata", "http://192.168.1.50:8090") == {}


def test_external_strata_bypasses_local_gpu_owner_lock(monkeypatch):
    from app.ai import gpu_runtime

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda device_id=0: gpu_runtime.OLLAMA)
    monkeypatch.setattr(gpu_runtime, "strata_model", lambda: "qwen3.8-flash-next")

    # External Strata server is allowed even while local GPU belongs to Ollama
    gpu_runtime.check_call("strata", "http://192.168.1.50:8090", "qwen4-35b-a3b")

    # Embedded Strata is still guarded
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable):
        gpu_runtime.check_call("strata", "http://strata:8080", "qwen4-35b-a3b")


def test_model_level_loop_settings_in_env_and_installed_config(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    assert strata_manager.family_supports_loop("qwen4-35b-a3b") is True
    assert strata_manager.family_supports_loop("qwen") is False

    lines_on = strata_manager._env_lines("qwen4-35b-a3b-UD-IQ4_XS", 131072, True, None, loop=True)
    assert "QWEN4_LOOP=on" in lines_on
    assert "PARALLEL=1" in lines_on
    lines_off = strata_manager._env_lines("qwen4-35b-a3b-UD-IQ4_XS", 131072, True, None, loop=False)
    assert "QWEN4_LOOP=off" in lines_off
    assert "PARALLEL=2" in lines_off

    strata_manager.write_desired(
        model="qwen4-35b-a3b-UD-IQ4_XS",
        context=131072,
        vision=True,
        reinstall=False,
        loop=True,
    )
    assert strata_manager.read_desired()["loop"] is True

    install_dir = tmp_path / "install"
    install_dir.mkdir(parents=True, exist_ok=True)
    cfg = install_dir / "strata-qwen4-35b-a3b-ud-iq4_xs.json"
    cfg.write_text(
        json.dumps(
            {
                "args": ["--max-context", "131072", "--vision", "--loop-adapter", "/x.safetensors"],
                "vision": True,
            }
        ),
        encoding="utf-8",
    )
    inst_cfg = strata_manager.installed_settings("qwen4-35b-a3b-UD-IQ4_XS")
    assert inst_cfg == {"context": 131072, "vision": True, "loop": True}


def test_maya_entrypoint_sets_agent_caching_defaults_and_keeps_engine_maya():
    script = maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT
    assert 'MAYA_GLM_PREFIX_CUT="${MAYA_GLM_PREFIX_CUT:-1}"' in script
    assert 'MAYA_DS4_SLOT_KEEP="${MAYA_DS4_SLOT_KEEP:-1}"' in script
    assert 'MAYA_GLM_SLOTS="${MAYA_GLM_SLOTS:-4}"' in script
    assert 'IK2_CHECKPOINTS="${IK2_CHECKPOINTS:-2048}"' in script
    assert "--engine maya" in script


def test_maya_builder_uses_dual_networks_when_docker_host_is_tcp(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setenv("DOCKER_HOST", "tcp://docker-socket-proxy:2375")
    created: list[dict] = []

    async def fake_by_role(_role):
        return None

    async def fake_image(_name):
        return None

    async def fake_ensure():
        return None

    async def fake_self():
        return {"Config": {"Labels": {"com.docker.compose.project": "infra"}}}

    async def fake_post(path, json_body=None, **params):
        if path == "/containers/create":
            created.append(json_body)
            return SimpleNamespace(status_code=201, text="", json=lambda: {"Id": "maya-b-1"})
        return SimpleNamespace(status_code=204, text="", json=lambda: {})

    monkeypatch.setattr(maya_lifecycle, "_by_role", fake_by_role)
    monkeypatch.setattr(maya_lifecycle, "watch", lambda: None)
    monkeypatch.setattr(strata_lifecycle, "_image", fake_image)
    monkeypatch.setattr(strata_lifecycle, "_ensure_builder_image", fake_ensure)
    monkeypatch.setattr(strata_lifecycle, "_self", fake_self)
    monkeypatch.setattr(strata_lifecycle, "_post", fake_post)

    asyncio.run(
        maya_lifecycle.start_build(version="1.1.94", commit="c" * 40, then="apply", archs="86")
    )
    assert len(created) == 1
    body = created[0]
    assert body["HostConfig"]["NetworkMode"] == "infra_app"
    assert set(body["NetworkingConfig"]["EndpointsConfig"]) == {
        "infra_app",
        "infra_docker_control",
    }


def test_maya_build_script_cleans_src_and_build_objects():
    assert "trap 'rm -rf /src' EXIT" in maya_lifecycle.BUILD_FROM_RELEASE
    assert "rm -rf /build /llama.cpp/build" in maya_lifecycle.BUILD_FROM_RELEASE


def test_maya_prune_old_images_keeps_active_version_and_current(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    deleted: list[str] = []

    async def fake_find():
        return {
            "Id": "maya-c-1",
            "Image": "ai-workspace/project-maya:current",
            "ImageID": "sha256:v1193",
            "Labels": {maya_lifecycle.LABEL_VERSION: "1.1.93"},
        }

    async def fake_image(ref):
        if ref == "ai-workspace/project-maya:current":
            return {"Id": "sha256:v1193", "Config": {"Labels": {}}}
        return None

    async def fake_get(path, **params):
        if path == "/images/json":
            return SimpleNamespace(
                status_code=200,
                json=lambda: [
                    {"Id": "sha256:v1185", "RepoTags": ["ai-workspace/project-maya:1.1.85"]},
                    {"Id": "sha256:v1191", "RepoTags": ["ai-workspace/project-maya:1.1.91"]},
                    {
                        "Id": "sha256:v1193",
                        "RepoTags": [
                            "ai-workspace/project-maya:1.1.93",
                            "ai-workspace/project-maya:current",
                        ],
                    },
                ],
            )
        return SimpleNamespace(status_code=200, json=lambda: [])

    async def fake_delete(path, **params):
        deleted.append(path)
        return SimpleNamespace(status_code=200, json=lambda: [])

    monkeypatch.setattr(maya_lifecycle, "find_container", fake_find)
    monkeypatch.setattr(strata_lifecycle, "_image", fake_image)
    monkeypatch.setattr(strata_lifecycle, "_get", fake_get)
    monkeypatch.setattr(strata_lifecycle, "_delete", fake_delete)

    removed = asyncio.run(maya_lifecycle._prune_old_images())
    assert removed == [
        "ai-workspace/project-maya:1.1.85",
        "ai-workspace/project-maya:1.1.91",
    ]
    assert "/images/ai-workspace/project-maya:1.1.93" not in deleted
    assert "/images/ai-workspace/project-maya:current" not in deleted
