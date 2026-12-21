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
    assert inst_cfg["context"] == 131072
    assert inst_cfg["vision"] is True
    assert inst_cfg["loop"] is True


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


def test_maya_discovery_marks_ling_and_qwen4_multimodal_without_forcing_text_only():
    from app.ai.providers.strata_catalog import load_bundled_catalog
    from app.ai.providers.strata_catalog_source import merge_maya_discovery

    base = load_bundled_catalog().model_copy(deep=True)
    payload = {
        "families": {
            "ling": {"model": "Ling-3.2-air", "shown": "Ling-3.2-Air"},
            "qwen4moe": {"model": "Qwen4-35B-A3B", "shown": "Qwen4-35B-A3B"},
            "minimax": {"model": "MiniMax-M3.1", "shown": "MiniMax-M3.1"},
            "ik2": {"model": "Inkling-2-Mini", "shown": "Inkling 2 Mini"},
        },
        "catalog": [
            {
                "id": "ling-3.2-air-maya-s",
                "family": "ling",
                "name": "Ling-3.2-air · Maya-S",
                "size_gb": 36.9,
                "note": "NVIDIA; one answer at a time",
                "by": "Maya",
            },
            {
                "id": "qwen4-fitq-4.0bpw",
                "family": "qwen4moe",
                "name": "Qwen4-35B-A3B · FITQ-4.0bpw",
                "size_gb": 30.2,
                "note": "FITQ format: its MTP layer and n-gram table are in the one model file",
                "by": "peasantsmith",
            },
            {
                "id": "minimax-maya-xs",
                "family": "minimax",
                "name": "MiniMax M3.1 · Maya-XS",
                "size_gb": 140.0,
                "note": "",
                "by": "Maya",
            },
            {
                "id": "inkling-2-mini-ud-q4_k_xl",
                "family": "ik2",
                "name": "Inkling 2 Mini · UD-Q4_K_XL",
                "size_gb": 18.7,
                "note": "text only; vision not built",
                "by": "unsloth",
            },
        ],
        "quants": [],
    }
    merged = merge_maya_discovery(base, payload, previous=base)
    by_id = {f.id: f for f in merged.families}
    assert "vision" in by_id["maya_ling"].capability["modalities"]
    assert "vision" in by_id["maya_qwen4"].capability["modalities"]
    assert "vision" not in by_id["minimax_m31"].capability["modalities"]
    assert "vision" not in by_id["maya_ik2"].capability["modalities"]


def test_merge_curated_bundled_upgrades_persisted_maya_ling_and_qwen4_vision():
    from app.ai.providers.strata_catalog import (
        StrataFamily,
        load_bundled_catalog,
        merge_curated_bundled,
    )

    prev = load_bundled_catalog().model_copy(deep=True)
    for fam_id, cat_key, served, profile in (
        ("maya_ling", "strata_maya_ling_3_2_air", "ling-3.2-air", "maya_ling"),
        ("maya_qwen4", "strata_maya_qwen4_35b_a3b", "qwen4-35b-a3b", "maya_qwen4"),
    ):
        prev.families.append(
            StrataFamily(
                id=fam_id,
                title=fam_id,
                about="persisted before fix",
                tag=f"{served}-",
                engine="maya",
                kind="maya",
                catalog_key=cat_key,
                served_name=served,
                runtime_profile=profile,
                setup_policy="default",
                disk_layout="maya_shared",
                upstream_present=True,
                origin="official",
                capability={
                    "status": "production",
                    "modalities": ["text", "tool_calling"],
                    "supports_tool_calling": True,
                    "local_only": True,
                },
            )
        )

    upgraded, counts = merge_curated_bundled(prev)
    assert counts["changed"] is True
    by_id = {f.id: f for f in upgraded.families}
    assert "vision" in by_id["maya_ling"].capability["modalities"]
    assert "vision" in by_id["maya_qwen4"].capability["modalities"]


def test_installed_settings_handles_mmproj_and_explicit_vision_off(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "_config_path",
        lambda vid: tmp_path / f"{vid}.json",
    )

    # Maya Ling with --mmproj -> vision=True
    (tmp_path / "maya-ling-on.json").write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ling",
                "args": [
                    "--serve",
                    "--gguf",
                    "/data/Strata-data/models/Ling-3.2-air/Ling-3.2-air-Maya-S-IQ2_XXS.gguf",
                    "--max-context",
                    "131072",
                    "--mmproj",
                    "/data/Strata-data/models/Ling-3.2-air/Ling-3.2-air-mmproj-BF16.gguf",
                ],
            }
        ),
        encoding="utf-8",
    )
    assert strata_manager.installed_settings("maya-ling-on") == {
        "context": 131072,
        "vision": True,
        "loop": None,
    }

    # Maya Ling without --mmproj -> vision=False
    (tmp_path / "maya-ling-off.json").write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ling",
                "args": ["--serve", "--max-context", "131072"],
            }
        ),
        encoding="utf-8",
    )
    assert strata_manager.installed_settings("maya-ling-off")["vision"] is False

    # Maya DS4 / Hy4 with explicit --vision off -> vision=False
    (tmp_path / "maya-ds4-off.json").write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ds4",
                "args": [
                    "--pack",
                    "/data/maya/packs/ds4",
                    "--max-context",
                    "65536",
                    "--vision",
                    "off",
                ],
            }
        ),
        encoding="utf-8",
    )
    assert strata_manager.installed_settings("maya-ds4-off")["vision"] is False

    # Strata with --vision <path> -> vision=True
    (tmp_path / "strata-ling-on.json").write_text(
        json.dumps(
            {
                "exe": "component:strata-ling32",
                "args": [
                    "--ctx",
                    "131072",
                    "--vision",
                    "/data/Strata-data/models/ling-3.2-air/Ling-3.2-Air-Vision.strata",
                ],
            }
        ),
        encoding="utf-8",
    )
    assert strata_manager.installed_settings("strata-ling-on") == {
        "context": 131072,
        "vision": True,
        "loop": None,
    }


def test_maya_entrypoint_honors_reinstall_and_refresh_and_valid_shell():
    import subprocess

    script = maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT
    assert '[ "${REINSTALL:-0}" = "1" ]' in script
    assert '[ "${REFRESH_MODEL_FILES:-0}" = "1" ]' in script
    assert "unset REINSTALL REFRESH_MODEL_FILES INSTALL_ONLY AIW_ENV_FILE DATA_DIR" in script
    subprocess.run(["sh", "-n", "-c", script], check=True)


@pytest.mark.asyncio
async def test_update_installed_maya_ling_restores_vision_unless_explicitly_off(
    tmp_path, monkeypatch
):
    import json

    from app.ai.providers import strata_catalog_store
    from app.ai.providers.strata_catalog import load_bundled_catalog
    from app.ai.providers.strata_catalog_source import merge_maya_discovery

    base = load_bundled_catalog().model_copy(deep=True)
    catalog = merge_maya_discovery(
        base,
        {
            "families": {"ling": {"model": "Ling-3.2-air", "shown": "Ling-3.2-Air"}},
            "catalog": [
                {
                    "id": "ling-3.2-air-maya-s",
                    "family": "ling",
                    "name": "Ling-3.2-air · Maya-S",
                    "size_gb": 36.9,
                    "note": "NVIDIA; one answer at a time",
                    "by": "Maya",
                }
            ],
            "quants": [],
        },
        previous=base,
    )
    monkeypatch.setattr(strata_catalog_store, "current_catalog", lambda: catalog)

    data_root = tmp_path / "data"
    extra_root = tmp_path / "extra"
    monkeypatch.setattr(strata_manager, "data_dir", lambda: data_root)
    monkeypatch.setattr(strata_manager, "extra_root", lambda: extra_root)
    monkeypatch.setattr(strata_manager, "extra_strata_data_dir", lambda: extra_root / "Strata-data")
    strata_manager.invalidate_status_cache()

    cfg_path = strata_manager._config_path("ling-3.2-air-maya-s")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ling",
                "args": ["--serve", "--max-context", "131072"],
                "installer": {"family": "ling", "ling_quant": "maya-s"},
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, str]] = []

    async def _no_installer():
        return None

    async def _fake_run(vid: str, env_file: str) -> None:
        calls.append((vid, env_file))

    monkeypatch.setattr(strata_lifecycle, "installer_variant", _no_installer)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", _no_installer)
    monkeypatch.setattr(maya_lifecycle, "run_installer", _fake_run)

    # Without explicit vision off: update_installed_strata restores VISION=yes
    await strata_manager.update_installed_strata("ling-3.2-air-maya-s")
    env_text = (data_root / strata_manager.INSTALL_ENV_FILE_NAME).read_text(encoding="utf-8")
    assert "VISION=yes" in env_text
    assert calls == [("ling-3.2-air-maya-s", "/data/aiw-install.env")]

    # With explicit installer.vision == "off": preserves VISION=no
    cfg_path.write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ling",
                "args": ["--serve", "--max-context", "131072"],
                "installer": {"family": "ling", "ling_quant": "maya-s", "vision": "off"},
            }
        ),
        encoding="utf-8",
    )
    await strata_manager.update_installed_strata("ling-3.2-air-maya-s")
    env_text_off = (data_root / strata_manager.INSTALL_ENV_FILE_NAME).read_text(encoding="utf-8")
    assert "VISION=no" in env_text_off


def test_capability_blocker_distinguishes_family_vision_vs_installed_vision(monkeypatch):
    from types import SimpleNamespace

    from app.api import providers_api as pa
    from app.api import strata_api

    cap = SimpleNamespace(
        capabilities_unknown=False,
        modalities={"text", "vision", "tool_calling"},
        supports_tool_calling=True,
    )
    monkeypatch.setattr(
        pa, "_registry", lambda: SimpleNamespace(models={"strata_maya_ling_3_2_air": cap})
    )
    assert strata_api._capability_blocker("strata_maya_ling_3_2_air", "vision", vision=True) is None
    msg = strata_api._capability_blocker("strata_maya_ling_3_2_air", "vision", vision=False)
    assert msg is not None
    assert "картинками" in msg
    assert "не подтвердила" not in msg
    assert "Обновить файлы" in msg


@pytest.mark.asyncio
async def test_maya_shares_host_port_8090_and_stops_peer_before_start(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.config import settings

    assert settings.strata_host_port == 8090
    assert settings.maya_host_port == 8090

    events: list[str] = []

    async def _fake_maya_find():
        return {"Id": "maya-1", "State": "exited"}

    async def _fake_strata_find():
        return {"Id": "strata-1", "State": "running"}

    async def _fake_strata_action(action: str, timeout: int = 30):
        events.append(f"strata:{action}")

    class _FakeDocker:
        async def post(self, path: str, timeout: float = 30.0):
            events.append(f"docker:post:{path}")
            return SimpleNamespace(status_code=204, text="")

    @asynccontextmanager
    async def _fake_docker():
        yield _FakeDocker()

    monkeypatch.setattr(maya_lifecycle, "find_container", _fake_maya_find)
    monkeypatch.setattr(strata_manager, "_find_container", _fake_strata_find)
    monkeypatch.setattr(strata_manager, "_container_action", _fake_strata_action)
    monkeypatch.setattr(strata_manager, "_docker", _fake_docker)

    await maya_lifecycle.start_server()
    assert events == ["strata:stop", "docker:post:/containers/maya-1/start"]


def test_maya_discovery_supports_nemochonk_and_unknown_future_family():
    from app.ai.providers.strata_catalog import load_bundled_catalog
    from app.ai.providers.strata_catalog_source import merge_maya_discovery

    base = load_bundled_catalog().model_copy(deep=True)
    payload = {
        "families": {
            "nemochonk": {"model": "NemoChonk-Nano-95B-A7B-Preview", "shown": "NemoChonk-Nano-95B"},
            "futuremoe": {"model": "FutureMoE-200B", "shown": "FutureMoE 200B"},
        },
        "catalog": [
            {
                "id": "nemochonk-maya-s",
                "family": "nemochonk",
                "name": "NemoChonk-Nano-95B · Maya-S",
                "size_gb": 43.2,
                "note": "reads pictures; one answer at a time",
                "by": "Maya",
                "recommended": True,
            },
            {
                "id": "nemochonk-maya-m",
                "family": "nemochonk",
                "name": "NemoChonk-Nano-95B · Maya-M",
                "size_gb": 48.0,
                "note": "reads pictures; one answer at a time",
                "by": "Maya",
            },
            {
                "id": "futuremoe-maya-s",
                "family": "futuremoe",
                "name": "FutureMoE 200B · Maya-S",
                "size_gb": 55.0,
                "note": "future family",
                "by": "Maya",
            },
        ],
        "quants": [],
        "model_defaults": {
            "nemochonk": {
                "sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
                "effort": "high",
            }
        },
        "family_default_contexts": {"nemochonk": 32768},
        "vision_families": ["nemochonk"],
    }

    merged = merge_maya_discovery(base, payload, previous=base)
    fam_by_id = {f.id: f for f in merged.families}
    var_by_id = {v.id: v for v in merged.variants}

    assert "maya_nemochonk" in fam_by_id
    assert fam_by_id["maya_nemochonk"].runtime_profile == "maya_nemochonk"
    assert "vision" in fam_by_id["maya_nemochonk"].capability["modalities"]
    assert "nemochonk-maya-s" in var_by_id
    assert "nemochonk-maya-m" in var_by_id
    s_var = var_by_id["nemochonk-maya-s"]
    assert s_var.recommended_context == 32768
    assert s_var.recommended_params is not None
    assert s_var.recommended_params["sampling"]["temperature"] == 1.0
    assert s_var.recommended_params["sampling"]["top_p"] == 1.0
    assert s_var.recommended_params["sampling"]["min_p"] == 0.005
    assert s_var.recommended_params["thinking_level"] == "high"
    assert s_var.recommended_params["parallel"] == 1
    assert s_var.recommended_params["vision"] is True
    assert s_var.recommended_params["recommended"] is True

    # Unknown future Maya family must not be dropped.
    assert "maya_futuremoe" in fam_by_id
    assert fam_by_id["maya_futuremoe"].runtime_profile == "maya_pack"
    assert "futuremoe-maya-s" in var_by_id


def test_parse_maya_quants_source_extracts_quants_and_defaults_via_ast():
    from app.ai.providers.strata_catalog_source import parse_maya_quants_source

    src = """
FAMILIES = ("nemochonk",)
MODEL = {"nemochonk": "NemoChonk-Nano-95B"}
SHOWN = {"nemochonk": "NemoChonk-Nano-95B-A7B-Preview"}
NEMOCHONK_QUANTS = (
    ("nemochonk", "maya-s", "Maya-S", "nemochonk-maya-s"),
    ("nemochonk", "maya-m", "Maya-M", "nemochonk-maya-m"),
)
MODEL_DEFAULTS = {
    "nemochonk": ({"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}, "high"),
}
QUANT_SAMPLING = {
    ("nemochonk", "maya-s"): {"temperature": 0.8, "top_p": 0.95},
}
QUANT_THINK_BUDGET = {
    ("nemochonk", "maya-s"): 4096,
}
"""
    parsed = parse_maya_quants_source(src)
    assert parsed is not None
    assert "nemochonk" in parsed["families"]
    assert parsed["model_defaults"]["nemochonk"]["effort"] == "high"
    assert parsed["model_defaults"]["nemochonk"]["sampling"]["min_p"] == 0.005
    assert parsed["quant_sampling"]["nemochonk::maya-s"]["temperature"] == 0.8
    assert parsed["quant_think_budget"]["nemochonk::maya-s"] == 4096
    ids = {q["setup_id"] for q in parsed["quants"]}
    assert ids == {"nemochonk-maya-s", "nemochonk-maya-m"}


def test_maya_build_script_and_entrypoint_support_nemochonk_and_valid_sh():
    import subprocess

    assert "pathlib.Path('/src/cmake')" in maya_lifecycle.BUILD_FROM_RELEASE
    assert "-DNC_CUDA_ARCHITECTURES" in maya_lifecycle.BUILD_FROM_RELEASE
    assert "maya_nemochonk)" in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT
    assert 'MAYA_ENGINE="maya-nemochonk"' in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT

    res = subprocess.run(
        ["sh", "-n"],
        input=maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.asyncio
async def test_install_strata_uses_variant_recommended_settings_not_desired(monkeypatch):
    from app.ai.providers import strata_lifecycle

    captured: dict = {}

    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            "test-var": {
                "family": "maya_nemochonk",
                "engine": "maya",
                "upstream_present": True,
                "available": True,
            }
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            "maya_nemochonk": {
                "available": True,
                "engine": "maya",
                "runtime_profile": "maya_nemochonk",
            }
        },
    )
    monkeypatch.setattr(strata_manager, "variant_supported", lambda vid: True)
    monkeypatch.setattr(strata_manager, "installed_quants", lambda: [])
    monkeypatch.setattr(
        strata_manager, "check_quant_fits_disk", lambda vid, storage="primary": None
    )
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "other-var", "context": 131072, "vision": False, "loop": True},
    )
    monkeypatch.setattr(
        strata_manager,
        "recommended_variant_settings",
        lambda vid: {"context": 32768, "vision": True, "loop": False, "parallel": 1},
    )
    monkeypatch.setattr(strata_manager, "context_choices", lambda vid: (8192, 32768, 131072))
    monkeypatch.setattr(strata_manager, "variant_engine", lambda vid: "maya")
    monkeypatch.setattr(strata_manager, "family_supports_loop", lambda fam: False)
    monkeypatch.setattr(strata_manager, "family_supports_vision", lambda fam: True)
    monkeypatch.setattr(strata_manager, "invalidate_status_cache", lambda: None)

    async def _none():
        return None

    async def _fake_maya_container():
        return {"Id": "maya-1", "State": "running"}

    def _fake_write_install_env(vid, context, vision, *, storage="primary", loop=None):
        captured.update(
            {"vid": vid, "context": context, "vision": vision, "loop": loop, "storage": storage}
        )
        return "/tmp/fake.env"

    async def _fake_run_installer(vid, env_file):
        captured["env_file"] = env_file

    monkeypatch.setattr(strata_lifecycle, "installer_variant", _none)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", _none)
    monkeypatch.setattr(maya_lifecycle, "find_container", _fake_maya_container)
    monkeypatch.setattr(strata_manager, "write_install_env", _fake_write_install_env)
    monkeypatch.setattr(maya_lifecycle, "run_installer", _fake_run_installer)

    vid = await strata_manager.install_strata("test-var")
    assert vid == "test-var"
    assert captured["context"] == 32768
    assert captured["vision"] is True


@pytest.mark.asyncio
async def test_apply_recommended_model_params_syncs_agent_config_and_routing(monkeypatch):
    from unittest.mock import AsyncMock

    from app.ai import agent_config, model_runtime_store, task_routing
    from app.ai.schemas import AITask
    from app.api import strata_api

    saved_cfg: dict = {}
    persisted_cfg: dict = {}
    saved_routing: dict = {}

    cfg = agent_config.BuiltinAgentConfig(
        provider="strata",
        orchestrator_provider="strata",
        worker_provider="strata",
        orchestrator_disable_thinking=True,
        worker_disable_thinking=True,
        orchestrator_thinking_level="low",
        disable_thinking=True,
        temperature=0.1,
    )

    monkeypatch.setattr(
        strata_manager,
        "apply_recommended_runtime_for_variant",
        lambda vid, loop_override=None: {
            "context": 32768,
            "vision": True,
            "loop": False,
            "parallel": 1,
            "sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
            "thinking_enabled": True,
            "thinking_level": "high",
            "thinking_levels": ["low", "medium", "high", "max"],
        },
    )
    monkeypatch.setattr(agent_config, "get_builtin_agent_config", lambda: cfg)

    def _fake_save_cfg(new_cfg):
        saved_cfg["val"] = new_cfg
        return new_cfg

    monkeypatch.setattr(agent_config, "save_builtin_agent_config", _fake_save_cfg)
    monkeypatch.setattr(
        model_runtime_store,
        "persist_agent_config",
        AsyncMock(side_effect=lambda db, config: persisted_cfg.update(config)),
    )
    monkeypatch.setattr(model_runtime_store, "persist_task_routing", AsyncMock())
    monkeypatch.setattr(model_runtime_store, "hydrate_runtime_cache", AsyncMock())
    monkeypatch.setattr(strata_api, "_is_strata_key", lambda k: bool(k and k.startswith("strata_")))
    monkeypatch.setattr(
        task_routing,
        "get_task_routing",
        lambda: {
            AITask.ENGINEERING_REASONING: task_routing.TaskRouting(
                task=AITask.ENGINEERING_REASONING,
                models=["strata_maya_nemochonk"],
                thinking_level="xhigh",
            )
        },
    )
    monkeypatch.setattr(
        task_routing,
        "save_task_routing",
        lambda task, routing: saved_routing.update({task: routing}),
    )

    db = AsyncMock()
    rec = await strata_api._apply_recommended_model_params(db, "nemochonk-maya-s")
    assert rec["thinking_level"] == "high"
    updated = saved_cfg["val"]
    assert updated.orchestrator_disable_thinking is None
    assert updated.worker_disable_thinking is None
    assert updated.orchestrator_thinking_level is None
    assert updated.disable_thinking is False
    assert updated.thinking_level == "high"
    assert updated.temperature == 1.0
    assert saved_routing[AITask.ENGINEERING_REASONING].thinking_level is None
    db.commit.assert_awaited_once()


def test_apply_strata_recommended_sampling_for_maya_and_ling32(monkeypatch):
    from app.ai.thinking_params import apply_strata_recommended_sampling

    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {"id": "nemochonk-maya-s"},
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {"nemochonk-maya-s": {"family": "maya_nemochonk"}},
    )
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            "maya_nemochonk": {
                "served_model": "nemochonk-nano-95b",
                "catalog_key": "strata_maya_nemochonk",
            }
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "recommended_variant_settings",
        lambda vid: {
            "engine": "maya",
            "sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
        },
    )

    payload = {"model": "nemochonk-nano-95b", "temperature": 0.1}
    apply_strata_recommended_sampling(payload, provider="strata", model="nemochonk-nano-95b")
    assert payload["temperature"] == 1.0
    assert payload["top_p"] == 1.0
    assert payload["min_p"] == 0.005

    # Respects explicit_temp and prefer_greedy
    greedy_payload = {"model": "nemochonk-nano-95b", "temperature": 0.0}
    apply_strata_recommended_sampling(
        greedy_payload, provider="strata", model="nemochonk-nano-95b", prefer_greedy=True
    )
    assert greedy_payload["temperature"] == 0.0
    assert "min_p" not in greedy_payload


def test_maya_dirs_size_gb_reads_installed_config_gguf_paths(tmp_path, monkeypatch):
    gguf = tmp_path / "models" / "Ling-3.2-air" / "model.gguf"
    mmproj = tmp_path / "models" / "Ling-3.2-air" / "mmproj.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"\0" * (1024 * 1024 * 100))  # 100 MiB -> 0.1 GB
    mmproj.write_bytes(b"\0" * (1024 * 1024 * 50))  # 50 MiB -> 0.15 GB -> rounds to 0.2 GB

    monkeypatch.setattr(
        strata_manager,
        "_installed_config",
        lambda model: {
            "args": [
                "--serve",
                "--gguf",
                str(gguf),
                "--mmproj",
                str(mmproj),
            ]
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "_container_to_backend_path",
        lambda p: __import__("pathlib").Path(p),
    )

    size_gb = strata_manager._maya_dirs_size_gb("ling-3.2-air-maya-l")
    assert size_gb is not None
    assert size_gb >= 0.1


def test_nemochonk_gpu_vision_sets_reserve_gb_and_omits_vision_cpu(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "_vram_gb", lambda: 24.0)
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            "nemochonk-maya-l": {
                "family": "maya_nemochonk",
                "engine": "maya",
                "setup_id": "nemochonk-maya-l",
                "recommended_params": {
                    "context": 32768,
                    "vision": True,
                    "sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
                    "thinking_level": "high",
                    "vision_device": "gpu",
                },
            }
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            "maya_nemochonk": {
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_nemochonk",
                "served_model": "nemochonk-nano-95b",
                "catalog_key": "strata_maya_nemochonk",
                "capability": {
                    "modalities": ["text", "vision", "tool_calling"],
                    "thinking_enabled": True,
                    "thinking_levels": ["low", "medium", "high", "max"],
                    "thinking_level_default": "high",
                },
            }
        },
    )
    monkeypatch.setattr(strata_manager, "variant_supported", lambda vid: True)
    monkeypatch.setattr(strata_manager, "installed_quants", lambda: ["nemochonk-maya-l"])
    monkeypatch.setattr(
        strata_manager,
        "read_desired",
        lambda: {
            "id": "nemochonk-maya-l",
            "known": True,
            "context": 262144,
            "vision": True,
            "loop": False,
        },
    )
    cfg_path = tmp_path / "maya" / "configs" / "maya-nemochonk-maya-l.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-nemochonk",
                "args": [
                    "--serve",
                    "--backend",
                    "cuda",
                    "--model",
                    "/data/model.gguf",
                    "--max-context",
                    "262144",
                    "--kv",
                    "f16",
                    "--drafting",
                    "off",
                    "--mmproj",
                    "/data/mmproj.gguf",
                ],
                "installer": {"family": "nemochonk"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(strata_manager, "_config_path", lambda vid: cfg_path)
    monkeypatch.setattr(strata_manager, "invalidate_status_cache", lambda: None)

    rt = strata_manager.read_runtime()
    args = strata_manager._config_args(rt, "nemochonk-maya-l")
    assert args["--vision-cpu"] is None
    assert args["--reserve-gb"] == "2.5"

    # Persist custom per-model overrides (temperature, top_p, min_p, thinking_budget, kv_type, reserve)
    eff = strata_manager.write_variant_override(
        "nemochonk-maya-l",
        temperature=0.65,
        top_p=0.92,
        min_p=0.01,
        thinking_level="max",
        thinking_budget=16384,
        vram_reserve_gb=3.0,
        kv_type="q8",
        drafting="lookup",
    )
    assert eff["sampling"]["temperature"] == 0.65
    assert eff["sampling"]["top_p"] == 0.92
    assert eff["sampling"]["min_p"] == 0.01
    assert eff["thinking_level"] == "max"
    assert eff["thinking_budget"] == 16384
    assert eff["vram_reserve_gb"] == 3.0
    assert eff["kv_type"] == "q8"
    assert eff["drafting"] == "lookup"

    changed = strata_manager.apply_runtime_keys()
    assert changed == ["nemochonk-maya-l"]
    disk_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert disk_cfg["sampling"] == {"temperature": 0.65, "top_p": 0.92, "min_p": 0.01}
    assert disk_cfg["reasoning_effort"] == "max"
    assert disk_cfg["thinking_budget"] == 16384
    assert disk_cfg["installer"]["thinking_budget_set"] is True
    assert "--vision-cpu" not in disk_cfg["args"]
    assert disk_cfg["args"][disk_cfg["args"].index("--reserve-gb") + 1] == "3"
    assert disk_cfg["args"][disk_cfg["args"].index("--kv") + 1] == "q8"
    assert disk_cfg["args"][disk_cfg["args"].index("--drafting") + 1] == "lookup"

    # Switching vision_device to cpu adds --vision-cpu
    strata_manager.write_variant_override(
        "nemochonk-maya-l", vision_device="cpu", vram_reserve_gb=0.0
    )
    strata_manager.apply_runtime_keys()
    disk_cfg_cpu = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "--vision-cpu" in disk_cfg_cpu["args"]

    # Reset restores GPU vision with 2.5 GiB reserve and default sampling
    strata_manager.write_variant_override("nemochonk-maya-l", reset=True)
    strata_manager.apply_runtime_keys()
    disk_cfg_reset = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "--vision-cpu" not in disk_cfg_reset["args"]
    assert disk_cfg_reset["args"][disk_cfg_reset["args"].index("--reserve-gb") + 1] == "2.5"
    assert disk_cfg_reset["sampling"]["temperature"] == 1.0


def test_apply_strata_recommended_sampling_honors_user_low_temperature_override(monkeypatch):
    from app.ai.thinking_params import apply_strata_recommended_sampling

    monkeypatch.setattr(strata_manager, "read_desired", lambda: {"id": "nemochonk-maya-l"})
    monkeypatch.setattr(
        strata_manager, "QUANTS", {"nemochonk-maya-l": {"family": "maya_nemochonk"}}
    )
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            "maya_nemochonk": {
                "served_model": "nemochonk-nano-95b",
                "catalog_key": "strata_maya_nemochonk",
            }
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "effective_variant_settings",
        lambda vid: {
            "engine": "maya",
            "sampling": {"temperature": 0.2, "top_p": 0.9, "min_p": 0.01},
            "user_temperature_set": True,
        },
    )

    payload = {"model": "nemochonk-nano-95b", "temperature": 1.0}
    apply_strata_recommended_sampling(payload, provider="strata", model="nemochonk-nano-95b")
    assert payload["temperature"] == 0.2
    assert payload["top_p"] == 0.9
    assert payload["min_p"] == 0.01


def test_collapse_log_text_handles_maya_cr_progress_and_truncated_tail():
    raw = (
        "\x1b[32mDownloading NemoChonk-Nano-95B-A7B-Preview into\x1b[0m\r\n"
        "  /data/Strata-data/models/NemoChonk-Nano-95B-A7B-Preview/Maya-M (45.9 GB)\r\n"
        "  NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf: 10.00 / 44.44 GB (22%)\r"
        "  NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf: 35.36 / 44.44 GB (80%)\r"
        "  NemoCho\r\n"
        "  mmproj-F16.gguf: 1.50 / 1.50 GB (100%)\r\n"
    )
    lines = strata_manager._collapse_log_text(raw, 10)
    assert lines == [
        "Downloading NemoChonk-Nano-95B-A7B-Preview into",
        "  /data/Strata-data/models/NemoChonk-Nano-95B-A7B-Preview/Maya-M (45.9 GB)",
        "  NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf: 35.36 / 44.44 GB (80%)",
        "  mmproj-F16.gguf: 1.50 / 1.50 GB (100%)",
    ]
    assert strata_manager._collapse_log_text(raw, 2) == lines[-2:]


def test_maya_dirs_size_gb_finds_nemochonk_part_and_isolates_ling_and_qwen4(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **strata_manager.QUANTS,
            "nemochonk-maya-m": {"family": "maya_nemochonk", "model": "maya-m"},
            "ling-maya-s": {"family": "maya_ling", "model": "maya-s"},
            "ling-maya-m": {"family": "maya_ling", "model": "maya-m"},
            "qwen4-maya-iq4": {"family": "maya_qwen4", "model": "IQ4_XS"},
            "qwen4-maya-q8": {"family": "maya_qwen4", "model": "Q8_0"},
        },
    )

    def _sparse(path, size_bytes: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as fh:
            fh.truncate(size_bytes)

    models = tmp_path / "Strata-data" / "models"
    _sparse(
        models / "NemoChonk-Nano-95B-A7B-Preview" / "Maya-M" / "NemoChonk-Maya-M.gguf.part",
        1_200_000_000,
    )
    _sparse(models / "Ling-3.2-air" / "Ling-3.2-air-Maya-S.gguf", 400_000_000)
    _sparse(models / "Ling-3.2-air" / "Ling-3.2-air-Maya-M.gguf.part", 900_000_000)
    _sparse(models / "Ling-3.2-air" / "mmproj-F16.gguf", 300_000_000)

    _sparse(models / "Qwen4-35B-A3B" / "Qwen4-35B-A3B-IQ4_XS.gguf.part", 700_000_000)
    _sparse(models / "Qwen4-35B-A3B" / "Qwen4-35B-A3B-Q8_0.gguf", 1_500_000_000)
    _sparse(models / "Qwen4-35B-A3B" / "mmproj-BF16.gguf", 200_000_000)

    assert strata_manager._maya_dirs_size_gb("nemochonk-maya-m", include_shared=False) == 1.2
    assert strata_manager._maya_dirs_size_gb("ling-maya-s", include_shared=False) == 0.4
    assert strata_manager._maya_dirs_size_gb("ling-maya-m", include_shared=False) == 0.9
    assert strata_manager._maya_dirs_size_gb("qwen4-maya-iq4", include_shared=False) == 0.7
    assert strata_manager._maya_dirs_size_gb("qwen4-maya-q8", include_shared=False) == 1.5


@pytest.mark.asyncio
async def test_maya_installer_status_reports_progress_metrics_and_clean_logs(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **strata_manager.QUANTS,
            "nemochonk-maya-m": {
                "family": "maya_nemochonk",
                "model": "maya-m",
                "download_gb": 45.9,
                "disk_need_gb": 45.9,
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **strata_manager.FAMILIES,
            "maya_nemochonk": {
                "runtime_profile": "maya_nemochonk",
                "kind": "maya",
                "engine": "maya",
            },
        },
    )
    target = (
        tmp_path
        / "Strata-data"
        / "models"
        / "NemoChonk-Nano-95B-A7B-Preview"
        / "Maya-M"
        / "NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf.part"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as fh:
        fh.truncate(37_000_000_000)

    started_at = (datetime.now(UTC) - timedelta(seconds=1000)).isoformat().replace("+00:00", "Z")
    log_lines = [f"line-{i}" for i in range(20)] + [
        "The model is 45.9 GB",
        "curl -C - -L -o /data/Strata-data/models/NemoChonk-Nano-95B-A7B-Preview/Maya-M/NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf https://example.test/m.gguf",
        "  NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf: 37.00 / 44.44 GB (80%)",
    ]

    async def fake_by_role(_role):
        return {"Id": "maya-inst-1", "Labels": {maya_lifecycle.LABEL_VARIANT: "nemochonk-maya-m"}}

    async def fake_inspect(_cid):
        return {"State": {"Running": True, "StartedAt": started_at, "ExitCode": 0}}

    async def fake_log_tail(lines=60, container_id=None):
        assert lines == 120
        assert container_id == "maya-inst-1"
        return log_lines

    monkeypatch.setattr(maya_lifecycle, "_by_role", fake_by_role)
    monkeypatch.setattr(strata_lifecycle, "_inspect", fake_inspect)
    monkeypatch.setattr(strata_manager, "log_tail", fake_log_tail)
    strata_manager._INSTALLER_SPEED_STATE.pop("maya:maya-inst-1", None)

    clock = {"t": 1000.0}
    monkeypatch.setattr(strata_manager.time, "monotonic", lambda: clock["t"])

    st = await maya_lifecycle.installer_status()
    assert st is not None
    assert st["variant"] == "nemochonk-maya-m"
    assert st["engine"] == "maya"
    assert st["stage"] == "downloading"
    assert st["substage"] == "downloading"
    assert st["size_on_disk_gb"] == 37.0
    assert st["disk_need_gb"] == 45.9
    assert st["progress_pct"] == 80.6
    # First poll of a resumed >0.5 GB file withholds unmeasured speed until bytes advance.
    assert st["speed_mb_s"] is None
    assert st["eta_s"] is None
    assert len(st["log_tail"]) == 14
    assert (
        st["log_tail"][-1] == "  NemoChonk-Nano-95B-A7B-Preview-Maya-M.gguf: 37.00 / 44.44 GB (80%)"
    )

    # Advance file size & monotonic clock to observe real delta speed and ETA.
    with target.open("wb") as fh:
        fh.truncate(37_100_000_000)
    clock["t"] = 1002.0
    st2 = await maya_lifecycle.installer_status()
    assert st2 is not None
    assert st2["speed_mb_s"] is not None and st2["speed_mb_s"] > 30.0
    assert st2["eta_s"] is not None and st2["eta_s"] > 0


@pytest.mark.asyncio
async def test_maya_installer_status_falls_back_to_log_progress_when_files_absent(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    started_at = (datetime.now(UTC) - timedelta(seconds=500)).isoformat().replace("+00:00", "Z")
    log_lines = [
        "The model is 45.9 GB",
        "Downloading into",
        "  /data/Strata-data/models/Unknown-Model/Maya-M (45.9 GB)",
        "  Unknown-Model-Maya-M.gguf: 18.00 / 44.44 GB (40%)",
    ]

    async def fake_by_role(_role):
        return {"Id": "maya-inst-2", "Labels": {maya_lifecycle.LABEL_VARIANT: "unknown-maya-m"}}

    async def fake_inspect(_cid):
        return {"State": {"Running": True, "StartedAt": started_at, "ExitCode": 0}}

    async def fake_log_tail(lines=60, container_id=None):
        return log_lines

    monkeypatch.setattr(maya_lifecycle, "_by_role", fake_by_role)
    monkeypatch.setattr(strata_lifecycle, "_inspect", fake_inspect)
    monkeypatch.setattr(strata_manager, "log_tail", fake_log_tail)
    strata_manager._INSTALLER_SPEED_STATE.pop("maya:maya-inst-2", None)

    clock = {"t": 2000.0}
    monkeypatch.setattr(strata_manager.time, "monotonic", lambda: clock["t"])

    st = await maya_lifecycle.installer_status()
    assert st is not None
    assert st["engine"] == "maya"
    assert st["stage"] == "downloading"
    assert st["substage"] == "downloading"
    assert st["size_on_disk_gb"] == 18.0
    assert st["disk_need_gb"] == 45.9
    assert st["progress_pct"] == 39.2
    assert st["speed_mb_s"] is None

    log_lines[-1] = "  Unknown-Model-Maya-M.gguf: 18.20 / 44.44 GB (41%)"
    clock["t"] = 2005.0
    st2 = await maya_lifecycle.installer_status()
    assert st2 is not None
    assert st2["speed_mb_s"] is not None and st2["speed_mb_s"] > 0
    assert st2["eta_s"] is not None and st2["eta_s"] > 0


@pytest.mark.asyncio
async def test_maya_log_parser_detects_verifying_and_configuring_substages(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    parsed_verify = maya_lifecycle._parse_maya_installer_log(
        [
            "  Model-Maya-M.gguf: 44.44 / 44.44 GB (100%)",
            "Checking SHA256 checksum for Model-Maya-M.gguf...",
        ]
    )
    assert parsed_verify["substage"] == "verifying"

    parsed_cfg = maya_lifecycle._parse_maya_installer_log(
        [
            "Checking SHA256 checksum for Model-Maya-M.gguf...",
            "=== Step 7: Writing Maya config ===",
        ]
    )
    assert parsed_cfg["substage"] == "configuring"

    # installer_status() clears speed_mb_s and eta_s during verifying/configuring.
    started_at = (datetime.now(UTC) - timedelta(seconds=200)).isoformat().replace("+00:00", "Z")
    current_logs = [
        "The model is 45.9 GB",
        "  Model-Maya-M.gguf: 44.44 / 44.44 GB (100%)",
        "Verifying sha256...",
    ]

    async def fake_by_role(_role):
        return {"Id": "maya-inst-sub", "Labels": {maya_lifecycle.LABEL_VARIANT: "unknown-maya-m"}}

    async def fake_inspect(_cid):
        return {"State": {"Running": True, "StartedAt": started_at, "ExitCode": 0}}

    async def fake_log_tail(lines=60, container_id=None):
        return current_logs

    monkeypatch.setattr(maya_lifecycle, "_by_role", fake_by_role)
    monkeypatch.setattr(strata_lifecycle, "_inspect", fake_inspect)
    monkeypatch.setattr(strata_manager, "log_tail", fake_log_tail)
    strata_manager._INSTALLER_SPEED_STATE.pop("maya:maya-inst-sub", None)

    st = await maya_lifecycle.installer_status()
    assert st is not None
    assert st["substage"] == "verifying"
    assert st["speed_mb_s"] is None
    assert st["eta_s"] is None


def test_installer_progress_metrics_resumed_download_uses_delta_speed(monkeypatch):
    from datetime import UTC, datetime, timedelta

    sample_key = "test:resume-delta"
    strata_manager._INSTALLER_SPEED_STATE.pop(sample_key, None)

    clock = {"t": 100.0}
    monkeypatch.setattr(strata_manager.time, "monotonic", lambda: clock["t"])

    started_at = (datetime.now(UTC) - timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
    # Resuming a 35 GB file 2s after container start must NOT report ~17,500 MB/s spike.
    m1 = strata_manager.installer_progress_metrics(35.0, 45.0, started_at, sample_key=sample_key)
    assert m1["progress_pct"] == 77.8
    assert m1["speed_mb_s"] is None
    assert m1["eta_s"] is None

    # After 10s and +0.5 GB, real delta speed = 50 MB/s and ETA = (45 - 35.5)*1000 / 50 = 190s.
    clock["t"] = 110.0
    m2 = strata_manager.installer_progress_metrics(35.5, 45.0, started_at, sample_key=sample_key)
    assert m2["speed_mb_s"] == 50.0
    assert m2["eta_s"] == 190


def test_maya_dockerfile_curl_injection_is_idempotent():
    df = (
        "FROM nvidia/cuda:13.0.0-devel-ubuntu24.04 AS builder\n"
        "RUN apt-get update && apt-get install -y cmake\n"
        "FROM nvidia/cuda:13.0.0-runtime-ubuntu24.04\n"
        "COPY --from=builder /out/bin /usr/local/bin\n"
        'ENTRYPOINT ["/entrypoint.sh"]\n'
    )
    patched = maya_lifecycle._ensure_curl_in_dockerfile(df)
    assert "apt-get install -y --no-install-recommends curl" in patched
    assert patched.index("apt-get install -y --no-install-recommends curl") < patched.index(
        "ENTRYPOINT"
    )
    assert maya_lifecycle._ensure_curl_in_dockerfile(patched) == patched

    df_with_curl = (
        "FROM nvidia/cuda:13.0.0-runtime-ubuntu24.04\n"
        "RUN apt-get update && apt-get install -y curl\n"
        'CMD ["maya"]\n'
    )
    assert maya_lifecycle._ensure_curl_in_dockerfile(df_with_curl) == df_with_curl


def test_summarize_maya_telemetry_and_parse_loading_info():
    summary = strata_manager._summarize_engine_telemetry(
        {"service": "maya", "uptime_s": 125},
        {
            "engine": {
                "maya_version": "0.3.0",
                "engine_kind": "maya-nc",
                "backend": "cuda",
                "kv": "q8",
                "expert_slots": 48,
                "ram_slots": 80,
                "experts": 128,
                "vision": True,
                "kv_cap": 32,
            },
            "live": {"state": "idle"},
        },
    )
    assert summary == {
        "service": "maya",
        "engine_kind": "maya-nc",
        "backend": "cuda",
        "kv": "q8",
        "gpu_experts": 48,
        "ram_experts": 80,
        "total_experts": 128,
        "vision": True,
        "state": "idle",
        "uptime_s": 125,
        "kv_cap": 32,
    }

    info_layers = strata_manager._parse_loading_info(
        ["Loading model weights...", "Loaded 24 / 48 layers into VRAM"], "maya"
    )
    assert info_layers == {
        "stage_label": "Загрузка весов в VRAM/ОЗУ…",
        "progress_pct": 50.0,
        "engine": "maya",
    }

    info_kv = strata_manager._parse_loading_info(["Allocating KV cache buffers (32K)..."], "strata")
    assert info_kv["stage_label"] == "Подготовка KV-кэша и буферов…"
    assert info_kv["engine"] == "strata"

    info_vision = strata_manager._parse_loading_info(["Loading vision mmproj projector..."], "maya")
    assert info_vision["stage_label"] == "Инициализация vision-модуля…"

    info_api = strata_manager._parse_loading_info(
        ["Uvicorn running on http://0.0.0.0:8080"], "maya"
    )
    assert info_api["stage_label"] == "Запуск HTTP API…"


def test_nemochonk_shape_reserves_vram_for_gpu_vision_and_respects_cpu_mode(monkeypatch, tmp_path):
    vid = "nemochonk-Compact"
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "_vram_gb", lambda: 24.0)
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            "nemochonk": {
                "id": "nemochonk",
                "title": "NemoChonk",
                "engine": "strata",
                "kind": "shape",
                "runtime_profile": "nemochonk_shape",
                "capability": {
                    "modalities": ["text", "vision"],
                    "thinking_levels": ["low", "high"],
                },
            }
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {vid: {"id": vid, "family": "nemochonk", "model": "Compact", "ram_gb": 32}},
    )
    monkeypatch.setattr(strata_manager, "family_supports_vision", lambda _fam: True)
    monkeypatch.setattr(
        strata_manager,
        "_family_capability",
        lambda _fam: {"modalities": ["text", "vision"], "thinking_levels": ["low", "high"]},
    )
    monkeypatch.setattr(strata_manager, "_installed_config", lambda _v: {})

    runtime = {**strata_manager.DEFAULT_RUNTIME, "variant_overrides": {}}
    rec = strata_manager.recommended_variant_settings(vid)
    assert rec["vision_device"] == "gpu"
    assert rec["vram_reserve_gb"] == 4.0

    eff = strata_manager.effective_variant_settings(vid, runtime)
    assert eff["vision_device"] == "gpu"
    assert eff["vision_device_choices"] == ["gpu", "cpu"]
    assert eff["vram_reserve_gb"] == 4.0

    keys = strata_manager._config_keys(runtime, vid)
    assert keys["nemochonk_vision_device"] == "gpu"
    assert keys["vram_reserve_mib"] == 4096
    assert keys["ui_reserve_applied"] is None
    args = strata_manager._config_args(runtime, vid)
    assert args["--vram-reserve-mib"] is None

    # Switching vision to CPU drops the automatic VRAM reserve unless user sets one explicitly.
    cpu_runtime = {
        **runtime,
        "variant_overrides": {vid: {"vision_device": "cpu"}},
    }
    cpu_keys = strata_manager._config_keys(cpu_runtime, vid)
    assert cpu_keys["nemochonk_vision_device"] == "cpu"
    assert cpu_keys["vram_reserve_mib"] is None

    cpu_ovr_runtime = {
        **runtime,
        "variant_overrides": {vid: {"vision_device": "cpu", "vram_reserve_gb": 1.5}},
    }
    cpu_ovr_keys = strata_manager._config_keys(cpu_ovr_runtime, vid)
    assert cpu_ovr_keys["nemochonk_vision_device"] == "cpu"
    assert cpu_ovr_keys["vram_reserve_mib"] == 1536
    assert strata_manager._config_args(cpu_ovr_runtime, vid)["--vram-reserve-mib"] is None

    # ui_reserve_applied matching vram_reserve_mib must be ignored (treated as unconfigured).
    monkeypatch.setattr(
        strata_manager,
        "_installed_config",
        lambda _v: {
            "args": ["--vision", "/data/Vision.strata", "--vision-mode", "gpu"],
            "vram_reserve_mib": 128,
            "ui_reserve_applied": 128,
        },
    )
    assert strata_manager.effective_variant_settings(vid, runtime)["vram_reserve_gb"] == 4.0
    assert (
        strata_manager.default_nemochonk_vram_reserve_gb(True, "gpu", profile="nemochonk_shape")
        == 4.0
    )
    assert strata_manager.default_nemochonk_vram_reserve_gb(True, "gpu") == 2.5


def test_strata_nemochonk_and_flash_next_expose_drafting_and_kv_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "_vram_gb", lambda: 24.0)
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "nemochonk": {
                "id": "nemochonk",
                "title": "NemoChonk",
                "engine": "strata",
                "kind": "shape",
                "runtime_profile": "nemochonk_shape",
                "capability": {
                    "modalities": ["text", "vision"],
                    "thinking_levels": ["low", "high"],
                },
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "nemochonk-Compact": {
                "id": "nemochonk-Compact",
                "family": "nemochonk",
                "model": "Compact",
                "ram_gb": 32,
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "_installed_config",
        lambda vid: (
            {
                "args": [
                    "--model",
                    "/data/Strata-data/models/nemochonk/Compact.strata",
                    "--kv",
                    "q8_0",
                ]
            }
            if vid == "nemochonk-Compact"
            else {"args": ["--kv", "int8"]}
        ),
    )

    # 1. Strata NemoChonk exposes DMTP-5 (off/mtp) and f16/q8/q4 KV cache.
    nc_vid = "nemochonk-Compact"
    nc_eff = strata_manager.effective_variant_settings(nc_vid, dict(strata_manager.DEFAULT_RUNTIME))
    assert nc_eff["supports_kv_type"] is True
    assert nc_eff["kv_type_choices"] == ["f16", "q8", "q4"]
    assert nc_eff["kv_type"] == "q8"
    assert nc_eff["drafting_choices"] == ["off", "mtp"]
    assert nc_eff["drafting"] == "off"

    # When DMTP5 shard exists on disk, _config_keys wires nemochonk_dmtp5.
    dmtp5 = tmp_path / "Strata-data" / "models" / "nemochonk" / strata_manager.NEMOCHONK_DMTP5_FILE
    dmtp5.parent.mkdir(parents=True, exist_ok=True)
    dmtp5.write_bytes(b"dmtp5")
    assert (
        strata_manager._nemochonk_dmtp5_container_path(nc_vid)
        == f"/data/Strata-data/models/nemochonk/{strata_manager.NEMOCHONK_DMTP5_FILE}"
    )

    nc_ovr_rt = {
        **strata_manager.DEFAULT_RUNTIME,
        "variant_overrides": {nc_vid: {"drafting": "mtp", "kv_type": "q4"}},
    }
    nc_keys = strata_manager._config_keys(nc_ovr_rt, nc_vid)
    assert nc_keys["drafting"] == "mtp"
    assert (
        nc_keys["nemochonk_dmtp5"]
        == f"/data/Strata-data/models/nemochonk/{strata_manager.NEMOCHONK_DMTP5_FILE}"
    )
    assert strata_manager._config_args(nc_ovr_rt, nc_vid)["--kv"] == "q4_0"

    # Disabling drafting removes nemochonk_dmtp5.
    nc_off_rt = {
        **strata_manager.DEFAULT_RUNTIME,
        "variant_overrides": {nc_vid: {"drafting": "off", "kv_type": "f16"}},
    }
    nc_off_keys = strata_manager._config_keys(nc_off_rt, nc_vid)
    assert nc_off_keys["drafting"] == "off"
    assert nc_off_keys["nemochonk_dmtp5"] is None
    assert strata_manager._config_args(nc_off_rt, nc_vid)["--kv"] == "bf16"

    # _env_lines emits NEMOCHONK_MTP=on/off matching override.
    strata_manager.write_variant_override(nc_vid, drafting="mtp")
    assert "NEMOCHONK_MTP=on" in strata_manager._env_lines(nc_vid, 65536, True, None)
    strata_manager.write_variant_override(nc_vid, drafting="off")
    assert "NEMOCHONK_MTP=off" in strata_manager._env_lines(nc_vid, 65536, True, None)

    # 2. Flash-Next (swift-IQ3_XXS) exposes auto/mtp/dflash2/off and f16/q8 KV cache.
    fn_vid = "swift-IQ3_XXS"
    fn_eff = strata_manager.effective_variant_settings(fn_vid, dict(strata_manager.DEFAULT_RUNTIME))
    assert fn_eff["supports_kv_type"] is True
    assert fn_eff["kv_type_choices"] == ["f16", "q8"]
    assert fn_eff["kv_type"] == "q8"
    assert fn_eff["drafting_choices"] == ["auto", "mtp", "dflash2", "off"]
    assert fn_eff["drafting"] == "auto"

    fn_ovr_rt = {
        **strata_manager.DEFAULT_RUNTIME,
        "variant_overrides": {fn_vid: {"drafting": "dflash2", "kv_type": "f16"}},
    }
    fn_keys = strata_manager._config_keys(fn_ovr_rt, fn_vid)
    assert fn_keys["drafting"] == "dflash2"
    assert fn_keys["mtp"] is None
    assert strata_manager._config_args(fn_ovr_rt, fn_vid)["--kv"] == "fp16"

    fn_off_rt = {
        **strata_manager.DEFAULT_RUNTIME,
        "variant_overrides": {fn_vid: {"drafting": "off"}},
    }
    fn_off_keys = strata_manager._config_keys(fn_off_rt, fn_vid)
    assert fn_off_keys["drafting"] == "off"
    assert fn_off_keys["mtp"] is False

    # 3. Default _config_args never emits --kv without an explicit override.
    assert "--kv" not in strata_manager._config_args(dict(strata_manager.DEFAULT_RUNTIME), fn_vid)

    # 4. Qwen4 Strata syncs qwen4_mtp_mode when drafting override is saved.
    q4_eff = strata_manager.write_variant_override("qwen4-35b-a3b-UD-Q4_K_XL", drafting="off")
    assert q4_eff["drafting"] == "off"
    assert strata_manager.read_runtime()["qwen4_mtp_mode"] == "off"

    # 5. Entrypoint script handles NEMOCHONK_MTP and is synced with docker-compose.
    assert 'elif [ "$FAMILY" = "nemochonk" ]; then' in strata_lifecycle.ENTRYPOINT_SCRIPT
    assert "NEMOCHONK_MTP" in strata_lifecycle.ENTRYPOINT_SCRIPT


def _setup_maya_nemochonk_fixture(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "maya_nemochonk": {
                "id": "maya_nemochonk",
                "title": "NemoChonk Nano 95B-A7B (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_nemochonk",
                "capability": {"modalities": ["text", "vision"]},
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "nemochonk-maya-l": {
                "id": "nemochonk-maya-l",
                "setup_id": "nemochonk-maya-l",
                "family": "maya_nemochonk",
                "model": "maya-l",
                "engine": "maya",
                "download_gb": 56.0,
                "ram_gb": 36.0,
            },
            "nemochonk-maya-m": {
                "id": "nemochonk-maya-m",
                "setup_id": "nemochonk-maya-m",
                "family": "maya_nemochonk",
                "model": "maya-m",
                "engine": "maya",
                "download_gb": 45.9,
                "ram_gb": 29.8,
            },
        },
    )

    async def no_dl():
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_dl)

    family_dir = tmp_path / "Strata-data" / "models" / "NemoChonk-Nano-95B-A7B-Preview"
    maya_l_dir = family_dir / "Maya-L"
    maya_m_dir = family_dir / "Maya-M"
    vision_dir = family_dir / "vision"
    tok_dir = family_dir / "maya-nemochonk" / "tokenizer"
    for d in (maya_l_dir, maya_m_dir, vision_dir, tok_dir):
        d.mkdir(parents=True, exist_ok=True)
    (maya_l_dir / "NemoChonk-Maya-L-00001-of-00002.gguf").write_bytes(b"L" * 1000)
    (maya_l_dir / "NemoChonk-Maya-L-00002-of-00002.gguf").write_bytes(b"L" * 1000)
    (maya_m_dir / "NemoChonk-Maya-M-00001-of-00002.gguf").write_bytes(b"M" * 2000)
    (maya_m_dir / "NemoChonk-Maya-M-00002-of-00002.gguf").write_bytes(b"M" * 2000)
    (maya_m_dir / "NemoChonk-Maya-M-00001-of-00002.gguf.done").write_bytes(b"ok")
    (maya_m_dir / "NemoChonk-Maya-M-00001-of-00002.gguf.nc_eprof").write_bytes(b"prof")
    (vision_dir / "mmproj-BF16.gguf").write_bytes(b"V" * 500)
    (tok_dir / "tokenizer.json").write_text("{}", encoding="utf-8")

    cfg_dir = tmp_path / "maya" / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    c_root = "/data/Strata-data/models/NemoChonk-Nano-95B-A7B-Preview"
    l_cfg = {
        "args": [
            "--model",
            f"{c_root}/Maya-L/NemoChonk-Maya-L-00001-of-00002.gguf",
            "--mmproj",
            f"{c_root}/vision/mmproj-BF16.gguf",
        ],
        "tokenizer": f"{c_root}/maya-nemochonk/tokenizer",
        "installer": {"model_dir": c_root},
    }
    m_cfg = {
        "args": [
            "--model",
            f"{c_root}/Maya-M/NemoChonk-Maya-M-00001-of-00002.gguf",
            "--mmproj",
            f"{c_root}/vision/mmproj-BF16.gguf",
        ],
        "tokenizer": f"{c_root}/maya-nemochonk/tokenizer",
        "installer": {"model_dir": c_root},
    }
    (cfg_dir / "maya-nemochonk-maya-l.json").write_text(json.dumps(l_cfg), encoding="utf-8")
    (cfg_dir / "maya-nemochonk-maya-m.json").write_text(json.dumps(m_cfg), encoding="utf-8")
    (tmp_path / "maya" / "packs" / "nemochonk-maya-l").mkdir(parents=True, exist_ok=True)
    (tmp_path / "maya" / "packs" / "nemochonk-maya-m").mkdir(parents=True, exist_ok=True)
    return family_dir, maya_l_dir, maya_m_dir, vision_dir, tok_dir, cfg_dir


@pytest.mark.asyncio
async def test_delete_maya_variant_removes_own_tier_dir_while_keeping_sibling_and_shared(
    tmp_path, monkeypatch
):
    family_dir, maya_l_dir, maya_m_dir, vision_dir, tok_dir, cfg_dir = (
        _setup_maya_nemochonk_fixture(tmp_path, monkeypatch)
    )

    await strata_manager.delete_quant("nemochonk-maya-m")

    assert not maya_m_dir.exists()
    assert not (cfg_dir / "maya-nemochonk-maya-m.json").exists()
    assert not (tmp_path / "maya" / "packs" / "nemochonk-maya-m").exists()
    assert maya_l_dir.exists()
    assert vision_dir.exists()
    assert tok_dir.exists()
    assert (cfg_dir / "maya-nemochonk-maya-l.json").exists()
    assert strata_manager._size_on_disk_gb("nemochonk-maya-m", include_shared=False) is None

    # Deleting the last remaining variant removes the entire shared family directory.
    await strata_manager.delete_quant("nemochonk-maya-l")
    assert not family_dir.exists()
    assert not (cfg_dir / "maya-nemochonk-maya-l.json").exists()


@pytest.mark.asyncio
async def test_cleanup_partial_removes_maya_tier_dir_without_touching_installed_sibling(
    tmp_path, monkeypatch
):
    _family_dir, maya_l_dir, maya_m_dir, vision_dir, tok_dir, cfg_dir = (
        _setup_maya_nemochonk_fixture(tmp_path, monkeypatch)
    )
    # Simulate an uninstalled leftover: remove config and pack dir while keeping Maya-M weights.
    (cfg_dir / "maya-nemochonk-maya-m.json").unlink()
    assert "nemochonk-maya-m" not in strata_manager.installed_quants()
    assert maya_m_dir.exists()

    freed = await strata_manager.cleanup_partial("nemochonk-maya-m")
    assert freed >= 0.0
    assert not maya_m_dir.exists()
    assert maya_l_dir.exists()
    assert vision_dir.exists()
    assert tok_dir.exists()
    assert (cfg_dir / "maya-nemochonk-maya-l.json").exists()
    assert strata_manager._size_on_disk_gb("nemochonk-maya-m", include_shared=False) is None


@pytest.mark.asyncio
async def test_future_maya_family_tier_cleanup_and_solo_shared_orphan_removal(
    tmp_path, monkeypatch
):
    """A brand-new future Maya family NOT in _MAYA_OWN_DIRS is handled cleanly:
    partial_on_disk_gb matches cleanup_partial targets, sibling stays intact, and
    cleaning the solo interrupted download also removes orphaned shared family dirs."""
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "maya_kimi": {
                "id": "maya_kimi",
                "title": "Kimi K3 (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_pack",
                "capability": {"modalities": ["text", "vision"]},
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "kimi-k3-maya-l": {
                "id": "kimi-k3-maya-l",
                "setup_id": "kimi-k3-maya-l",
                "family": "maya_kimi",
                "model": "maya-l",
                "engine": "maya",
                "model_group": "Kimi K3",
                "download_gb": 50.0,
                "ram_gb": 32.0,
            },
            "kimi-k3-maya-m": {
                "id": "kimi-k3-maya-m",
                "setup_id": "kimi-k3-maya-m",
                "family": "maya_kimi",
                "model": "maya-m",
                "engine": "maya",
                "model_group": "Kimi K3",
                "download_gb": 40.0,
                "ram_gb": 28.0,
            },
        },
    )

    async def no_dl():
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_dl)

    fam_dir = tmp_path / "Strata-data" / "models" / "Kimi-K3"
    tier_l = fam_dir / "Maya-L"
    tier_m = fam_dir / "Maya-M"
    vis = fam_dir / "vision"
    for d in (tier_l, tier_m, vis):
        d.mkdir(parents=True, exist_ok=True)
    (tier_l / "Kimi-K3-Maya-L.gguf").write_bytes(b"L" * 2_000_000)
    (tier_m / "Kimi-K3-Maya-M.gguf.part").write_bytes(b"M" * 3_000_000)
    (vis / "mmproj.gguf").write_bytes(b"V" * 1_000_000)

    cfg_dir = tmp_path / "maya" / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    c_root = "/data/Strata-data/models/Kimi-K3"
    (cfg_dir / "maya-kimi-k3-maya-l.json").write_text(
        json.dumps(
            {
                "args": [
                    "--model",
                    f"{c_root}/Maya-L/Kimi-K3-Maya-L.gguf",
                    "--mmproj",
                    f"{c_root}/vision/mmproj.gguf",
                ],
                "installer": {"model_dir": c_root},
            }
        ),
        encoding="utf-8",
    )

    # Invariant: partial size matches what cleanup_partial removes while sibling stays intact.
    assert (
        strata_manager._size_on_disk_gb(
            "kimi-k3-maya-m", include_shared=False, exclude_installed_refs=True
        )
        is not None
    )
    await strata_manager.cleanup_partial("kimi-k3-maya-m")
    assert not tier_m.exists()
    assert tier_l.exists()
    assert vis.exists()
    assert (
        strata_manager._size_on_disk_gb(
            "kimi-k3-maya-m", include_shared=False, exclude_installed_refs=True
        )
        is None
    )

    # Now simulate solo interrupted download of Maya-L (no config) + orphaned vision folder.
    (cfg_dir / "maya-kimi-k3-maya-l.json").unlink()
    assert "kimi-k3-maya-l" not in strata_manager.installed_quants()
    await strata_manager.cleanup_partial("kimi-k3-maya-l")
    assert not fam_dir.exists()
    assert (
        strata_manager._size_on_disk_gb(
            "kimi-k3-maya-l", include_shared=False, exclude_installed_refs=True
        )
        is None
    )


@pytest.mark.asyncio
async def test_strata_official_delete_sweeps_non_shape_leftovers_and_backups(tmp_path, monkeypatch):
    """If Strata 0.2 remove_official_variant misses a non-shape model dir or pack dir
    (or leaves .prev/.bak-* artifacts), the universal post-delete sweep removes them."""
    import json

    from app.ai.providers import strata_catalog_source

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "aiw.env").write_text("FAMILY=qwen\nMODEL=IQ2_XS\n")
    inst_dir = tmp_path / "install"
    inst_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = inst_dir / "strata-swift-iq3_xxs.json"
    cfg_path.write_text(
        json.dumps(
            {
                "args": [
                    "--pack",
                    "/data/packs/swift-iq3_xxs",
                    "--native",
                    "/data/models/swift-IQ3_XXS/Swift-00001-of-00002.gguf",
                ]
            }
        ),
        encoding="utf-8",
    )
    (inst_dir / "strata-swift-iq3_xxs.json.bak").write_text("{}")
    (inst_dir / "strata-swift-iq3_xxs.json.prev").write_text("{}")
    (inst_dir / "strata-swift-iq3_xxs.json.bak-20261220").write_text("{}")
    (inst_dir / "run-swift-iq3_xxs.sh").write_text("#!/bin/sh\n")

    model_dir = tmp_path / "Strata-data" / "models" / "swift-IQ3_XXS"
    pack_dir = tmp_path / "Strata-data" / "packs" / "swift-iq3_xxs"
    model_dir.mkdir(parents=True, exist_ok=True)
    pack_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "Swift-00001-of-00002.gguf").write_bytes(b"s" * 2_000_000)
    (pack_dir / "meta.json").write_text("{}")

    async def fake_version():
        return {"version": "0.2.35"}

    async def no_dl():
        return None

    async def incomplete_remove(variant):
        # Simulate upstream remover only unlinking the main config file.
        cfg_path.unlink(missing_ok=True)
        return {"plan": {"model": variant["setup_id"].lower(), "gb": 0.0}, "failed": []}

    monkeypatch.setattr(strata_lifecycle, "server_version", fake_version)
    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(strata_catalog_source, "remove_official_variant", incomplete_remove)

    # Verify legacy /data/models/ and /data/packs/ mapping resolves to Strata-data/.
    assert strata_manager._container_to_backend_path("/data/models/swift-IQ3_XXS") == model_dir
    assert strata_manager._container_to_backend_path("/data/packs/swift-iq3_xxs") == pack_dir

    await strata_manager.delete_quant("swift-IQ3_XXS")
    assert not model_dir.exists()
    assert not pack_dir.exists()
    assert not (inst_dir / "strata-swift-iq3_xxs.json.bak").exists()
    assert not (inst_dir / "strata-swift-iq3_xxs.json.prev").exists()
    assert not (inst_dir / "strata-swift-iq3_xxs.json.bak-20261220").exists()
    assert not (inst_dir / "run-swift-iq3_xxs.sh").exists()
    assert (
        strata_manager._size_on_disk_gb(
            "swift-IQ3_XXS", include_shared=False, exclude_installed_refs=True
        )
        is None
    )


@pytest.mark.asyncio
async def test_maya_delete_keeps_config_when_weight_removal_hits_permission_error(
    tmp_path, monkeypatch
):
    """Weights must be deleted before config so a PermissionError never creates a ghost."""
    from pathlib import Path

    _family_dir, _maya_l_dir, maya_m_dir, _vision_dir, _tok_dir, cfg_dir = (
        _setup_maya_nemochonk_fixture(tmp_path, monkeypatch)
    )
    orig_rmtree = strata_manager.shutil.rmtree

    def fail_on_maya_m(path, *args, **kwargs):
        if Path(path) == maya_m_dir:
            raise PermissionError("denied")
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(strata_manager.shutil, "rmtree", fail_on_maya_m)

    with pytest.raises(strata_manager.StrataError, match="Нет прав"):
        await strata_manager.delete_quant("nemochonk-maya-m")
    assert (cfg_dir / "maya-nemochonk-maya-m.json").exists()
    assert maya_m_dir.exists()


def test_per_model_parallel_override_supports_custom_counts_for_strata_and_maya(
    tmp_path, monkeypatch
):
    """Any integer 1..parallel_max(vid) can be saved per model on both Strata and Maya."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "nemochonk": {
                "id": "nemochonk",
                "title": "NemoChonk",
                "engine": "strata",
                "kind": "shape",
                "runtime_profile": "nemochonk_shape",
                "capability": {"modalities": ["text", "vision"]},
            },
            "maya_nemochonk": {
                "id": "maya_nemochonk",
                "title": "NemoChonk (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_nemochonk",
                "capability": {"modalities": ["text", "vision"]},
            },
            "maya_qwen4": {
                "id": "maya_qwen4",
                "title": "Qwen4-35B-A3B (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_qwen4",
                "capability": {"modalities": ["text"]},
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "nemochonk-Compact": {
                "id": "nemochonk-Compact",
                "family": "nemochonk",
                "model": "Compact",
                "ram_gb": 32,
            },
            "nemochonk-maya-l": {
                "id": "nemochonk-maya-l",
                "family": "maya_nemochonk",
                "model": "maya-l",
                "engine": "maya",
                "ram_gb": 36,
            },
            "qwen4-35b-a3b-maya-m": {
                "id": "qwen4-35b-a3b-maya-m",
                "family": "maya_qwen4",
                "model": "maya-m",
                "engine": "maya",
                "ram_gb": 22,
            },
        },
    )

    # 1. Strata multi-slot (swift-IQ3_XXS): custom parallel=3 propagates to config_keys & env.
    eff = strata_manager.write_variant_override("swift-IQ3_XXS", parallel=3)
    assert eff["parallel"] == 3
    assert eff["parallel_max"] == 8
    assert eff["parallel_choices"] == [1, 2, 4, 8]
    rt = strata_manager.read_runtime()
    assert strata_manager._config_keys(rt, "swift-IQ3_XXS")["parallel"] == 3
    assert "PARALLEL=3" in strata_manager._env_lines("swift-IQ3_XXS", 65536, True, None)
    with pytest.raises(strata_manager.StrataError, match="от 1 до 8"):
        strata_manager.write_variant_override("swift-IQ3_XXS", parallel=9)

    # 2. Strata single-slot (nemochonk-Compact): rejects parallel=2.
    assert strata_manager.parallel_max("nemochonk-Compact") == 1
    with pytest.raises(strata_manager.StrataError, match="только 1"):
        strata_manager.write_variant_override("nemochonk-Compact", parallel=2)

    # 3. Maya multi-slot (glm-maya-xs): custom parallel=3 emits --parallel 3; 1 removes it.
    eff_glm = strata_manager.write_variant_override("glm-maya-xs", parallel=3)
    assert eff_glm["parallel"] == 3
    assert eff_glm["parallel_max"] == 8
    assert (
        strata_manager._config_args(strata_manager.read_runtime(), "glm-maya-xs")["--parallel"]
        == "3"
    )
    strata_manager.write_variant_override("glm-maya-xs", parallel=1)
    assert (
        strata_manager._config_args(strata_manager.read_runtime(), "glm-maya-xs")["--parallel"]
        is None
    )

    # 4. Maya single-slot (nemochonk-maya-l): rejects parallel=2.
    assert strata_manager.parallel_max("nemochonk-maya-l") == 1
    with pytest.raises(strata_manager.StrataError, match="только 1"):
        strata_manager.write_variant_override("nemochonk-maya-l", parallel=2)

    # 5. Qwen4 .strata build (Balanced): supports continuous batching 1..64.
    eff_q4 = strata_manager.write_variant_override("qwen4-35b-a3b-Balanced", parallel=12)
    assert eff_q4["parallel"] == 12
    assert eff_q4["parallel_max"] == 64
    assert eff_q4["parallel_choices"] == [1, 2, 4, 8, 16, 32, 64]
    assert (
        strata_manager._config_keys(strata_manager.read_runtime(), "qwen4-35b-a3b-Balanced")[
            "parallel"
        ]
        == 12
    )

    # 6. Maya Qwen4-35B-A3B (maya_qwen4): supports --parallel up to 8.
    eff_mq4 = strata_manager.write_variant_override("qwen4-35b-a3b-maya-m", parallel=4)
    assert eff_mq4["parallel"] == 4
    assert eff_mq4["parallel_max"] == 8
    assert (
        strata_manager._config_args(strata_manager.read_runtime(), "qwen4-35b-a3b-maya-m")[
            "--parallel"
        ]
        == "4"
    )


def test_dynamic_catalog_parallel_max_automatically_unlocks_nemochonk_and_emits_maya_flag(
    tmp_path, monkeypatch
):
    """When dynamic catalog probe sets parallel_max > 1 on NemoChonk, both Strata and
    Maya unlock custom parallel counts and Maya automatically emits --parallel."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "nemochonk": {
                "id": "nemochonk",
                "title": "NemoChonk",
                "engine": "strata",
                "kind": "shape",
                "runtime_profile": "nemochonk_shape",
                "parallel_max": 6,
                "parallel_choices": [1, 2, 4, 6],
                "capability": {"modalities": ["text", "vision"]},
            },
            "maya_nemochonk": {
                "id": "maya_nemochonk",
                "title": "NemoChonk (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_nemochonk",
                "parallel_max": 6,
                "parallel_choices": [1, 2, 4, 6],
                "capability": {"modalities": ["text", "vision"]},
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "nemochonk-Compact": {
                "id": "nemochonk-Compact",
                "family": "nemochonk",
                "model": "Compact",
                "ram_gb": 32,
            },
            "nemochonk-maya-l": {
                "id": "nemochonk-maya-l",
                "family": "maya_nemochonk",
                "model": "maya-l",
                "engine": "maya",
                "ram_gb": 36,
            },
        },
    )

    assert strata_manager.parallel_max("nemochonk-maya-l") == 6
    assert strata_manager.parallel_choices("nemochonk-maya-l") == (1, 2, 4, 6)
    eff_m = strata_manager.write_variant_override("nemochonk-maya-l", parallel=5)
    assert eff_m["parallel"] == 5
    assert (
        strata_manager._config_args(strata_manager.read_runtime(), "nemochonk-maya-l")["--parallel"]
        == "5"
    )

    assert strata_manager.parallel_max("nemochonk-Compact") == 6
    eff_s = strata_manager.write_variant_override("nemochonk-Compact", parallel=3)
    assert eff_s["parallel"] == 3
    assert (
        strata_manager._config_keys(strata_manager.read_runtime(), "nemochonk-Compact")["parallel"]
        == 3
    )


def test_maintenance_backup_cleanup_automation_flags_and_file_update_detection(
    tmp_path, monkeypatch
):
    """Covers Packages B & C:
    - stale orphan .bak/.prev files removed while installed backups stay untouched;
    - automation runtime flags persist cleanly;
    - inspect_installed_file_updates flags missing DMTP-5 and newer engine image only
      after the grace window and resets once mark_model_files_refreshed is called;
    - generic Maya _config_args emits --kv/--reserve-gb from dynamic capabilities."""
    import json
    import os
    import time

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "FAMILIES",
        {
            **dict(strata_manager.FAMILIES),
            "nemochonk": {
                "id": "nemochonk",
                "title": "NemoChonk",
                "engine": "strata",
                "kind": "shape",
                "runtime_profile": "nemochonk_shape",
                "capability": {"modalities": ["text", "vision"]},
            },
            "maya_hy4": {
                "id": "maya_hy4",
                "title": "Hy4-Flash (Project Maya)",
                "engine": "maya",
                "kind": "maya",
                "runtime_profile": "maya_pack",
                "kv_type_choices": ["f16", "q8"],
                "supports_vram_reserve": True,
                "capability": {"modalities": ["text"]},
            },
        },
    )
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **dict(strata_manager.QUANTS),
            "nemochonk-Compact": {
                "id": "nemochonk-Compact",
                "setup_id": "nemochonk-Compact",
                "family": "nemochonk",
                "model": "Compact",
                "ram_gb": 32,
            },
            "hy4-flash-maya-s": {
                "id": "hy4-flash-maya-s",
                "setup_id": "hy4-flash-maya-s",
                "family": "maya_hy4",
                "model": "maya-s",
                "engine": "maya",
                "ram_gb": 48,
            },
        },
    )

    inst_dir = tmp_path / "install"
    maya_dir = tmp_path / "maya" / "configs"
    inst_dir.mkdir(parents=True, exist_ok=True)
    maya_dir.mkdir(parents=True, exist_ok=True)
    cfg_nc = inst_dir / "strata-nemochonk-compact.json"
    cfg_nc.write_text(json.dumps({"args": []}), encoding="utf-8")
    old_ts = time.time() - 7200
    os.utime(cfg_nc, (old_ts, old_ts))

    (inst_dir / "strata-nemochonk-compact.json.bak").write_text("{}")  # installed -> keep
    (maya_dir / "maya-deepseek-maya-xs.json.prev").write_text("{}")  # orphan -> delete
    (inst_dir / "strata-old-model.json.bak-20261201").write_text("{}")  # orphan -> delete

    removed = strata_manager.cleanup_stale_orphan_backups()
    assert removed == 2
    assert (inst_dir / "strata-nemochonk-compact.json.bak").exists()
    assert not (maya_dir / "maya-deepseek-maya-xs.json.prev").exists()
    assert not (inst_dir / "strata-old-model.json.bak-20261201").exists()

    # Automation flags persist.
    rt = strata_manager.write_runtime(
        auto_refresh_catalog=False,
        auto_update_engines=True,
        auto_update_model_files=True,
    )
    assert rt["auto_refresh_catalog"] is False
    assert rt["auto_update_engines"] is True
    assert rt["auto_update_model_files"] is True

    # Missing DMTP-5 flagged when user requested drafting=mtp on nemochonk_shape.
    strata_manager.write_variant_override("nemochonk-Compact", drafting="mtp")
    upd = strata_manager.inspect_installed_file_updates(
        strata_ver="0.2.36", strata_image_ts=time.time()
    )
    assert upd["nemochonk-Compact"]["update_available"] is True
    assert "DMTP-5" in upd["nemochonk-Compact"]["reason"]

    # After switching drafting off, newer engine image triggers refresh recommendation.
    strata_manager.write_variant_override("nemochonk-Compact", drafting="off")
    upd2 = strata_manager.inspect_installed_file_updates(
        strata_ver="0.2.36", strata_image_ts=time.time()
    )
    assert upd2["nemochonk-Compact"]["update_available"] is True
    assert "Обновился движок" in upd2["nemochonk-Compact"]["reason"]

    # Once refreshed for strata:0.2.36, flag clears.
    strata_manager.mark_model_files_refreshed("nemochonk-Compact", "strata:0.2.36")
    upd3 = strata_manager.inspect_installed_file_updates(
        strata_ver="0.2.36", strata_image_ts=time.time()
    )
    assert upd3["nemochonk-Compact"]["update_available"] is False

    # Generic Maya _config_args emits --kv and --reserve-gb from dynamic capabilities.
    strata_manager.write_variant_override("hy4-flash-maya-s", kv_type="q8", vram_reserve_gb=2.5)
    hy4_args = strata_manager._config_args(strata_manager.read_runtime(), "hy4-flash-maya-s")
    assert hy4_args["--kv"] == "int8"
    assert hy4_args["--reserve-gb"] == "2.5"


async def test_bulk_update_queue_handles_failed_and_cancelled_installers_and_image_created(
    tmp_path, monkeypatch
):
    from app.ai.providers import maya_lifecycle, strata_lifecycle
    from app.tasks import strata_maintenance

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))

    # 1. server_version() propagates Docker image Created timestamp for both engines.
    async def fake_image(_image_id: str) -> dict:
        return {
            "Created": "2026-12-20T05:08:58Z",
            "Config": {
                "Labels": {
                    strata_lifecycle.LABEL_VERSION: "0.2.35",
                    maya_lifecycle.LABEL_VERSION: "1.2.32",
                }
            },
        }

    monkeypatch.setattr(strata_lifecycle, "_image", fake_image)
    sv = await strata_lifecycle.server_version(
        {"Id": "s1", "ImageID": "sha256:s", "Image": "ai-workspace/strata:0.2.35"}
    )
    mv = await maya_lifecycle.server_version(
        {"Id": "m1", "ImageID": "sha256:m", "Image": "ai-workspace/project-maya:current"}
    )
    assert sv["created"] == "2026-12-20T05:08:58Z"
    assert mv["created"] == "2026-12-20T05:08:58Z"

    # 2. Failed sidecar installer records item in failed[] (not completed[]) and skips mark_refreshed.
    class _FakeRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}
            self.lists: dict[str, list[str]] = {}

        def get(self, k: str):
            return self.kv.get(k)

        def set(self, k: str, v: str, ex: int | None = None):
            self.kv[k] = v

        def delete(self, k: str):
            self.kv.pop(k, None)
            self.lists.pop(k, None)

        def lrange(self, k: str, start: int, end: int):
            items = self.lists.get(k, [])
            return items[start:] if end == -1 else items[start : end + 1]

        def lpop(self, k: str):
            items = self.lists.get(k, [])
            return items.pop(0) if items else None

    fake_r = _FakeRedis()
    fake_r.lists[strata_manager._UPDATE_ALL_QUEUE_KEY] = ["swift-IQ3_XXS"]
    monkeypatch.setattr("app.utils.redis_client.get_sync_redis", lambda: fake_r)

    async def fake_sleep(_s: float) -> None:
        return None

    async def fake_update_installed(_vid: str) -> str:
        return _vid

    stopped: list[str] = []

    async def fake_stop_installer() -> None:
        stopped.append("stopped")

    async def fake_failed_status() -> dict:
        return {"variant": "swift-IQ3_XXS", "stage": "failed", "exit_code": 1}

    monkeypatch.setattr(strata_maintenance.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(strata_manager, "update_installed_strata", fake_update_installed)
    monkeypatch.setattr(strata_lifecycle, "installer_status", fake_failed_status)
    monkeypatch.setattr(strata_lifecycle, "stop_installer", fake_stop_installer)

    res = await strata_maintenance._run_update_all_queue_async()
    assert res["completed"] == []
    assert len(res["failed"]) == 1
    assert res["failed"][0]["id"] == "swift-IQ3_XXS"
    assert "exit 1" in res["failed"][0]["error"]
    assert stopped == ["stopped"]
    assert "swift-IQ3_XXS" not in (
        strata_manager.read_runtime().get("model_refreshed_revision") or {}
    )

    # 3. Cancelled queue mid-download stops without marking active item completed or refreshed.
    fake_r.lists[strata_manager._UPDATE_ALL_QUEUE_KEY] = ["swift-IQ3_XXS"]
    fake_r.delete(strata_manager._UPDATE_ALL_STATE_KEY)

    async def fake_sleep_and_cancel(_s: float) -> None:
        fake_r.set(strata_manager._UPDATE_ALL_CANCEL_KEY, "1")

    async def fake_running_status() -> dict:
        return {"variant": "swift-IQ3_XXS", "stage": "downloading"}

    monkeypatch.setattr(strata_maintenance.asyncio, "sleep", fake_sleep_and_cancel)
    monkeypatch.setattr(strata_lifecycle, "installer_status", fake_running_status)

    res_cancel = await strata_maintenance._run_update_all_queue_async()
    assert res_cancel["running"] is False
    assert res_cancel["completed"] == []
    assert res_cancel["failed"] == []
    assert "swift-IQ3_XXS" not in (
        strata_manager.read_runtime().get("model_refreshed_revision") or {}
    )


def test_strata_nemochonk_vision_grid_patch_expands_3_placeholders_to_4092_tokens(tmp_path):
    import importlib.util

    from PIL import Image

    from app.ai.providers import strata_lifecycle

    script = strata_lifecycle.ENTRYPOINT_SCRIPT
    marker_start = "patch_nemochonk_vision() {\n"
    i0 = script.index(marker_start)
    py_start = script.index("\"$PY\" - <<'PY'\n", i0) + len("\"$PY\" - <<'PY'\n")
    py_end = script.index("\nPY\n}", py_start)
    snippet = script[py_start:py_end]

    serve_dir = tmp_path / "serve"
    serve_dir.mkdir()
    server_py = serve_dir / "server.py"
    dialect_py = serve_dir / "nemochonk_dialect.py"
    server_py.write_text(
        "            else:\n                self.embeddings.hy4 = written\n            images = []\n",
        encoding="utf-8",
    )
    dialect_py.write_text(
        "def pinned_template(text):\n    return text.replace(_SETTINGS_OLD, _SETTINGS_NEW)\n",
        encoding="utf-8",
    )

    patched_snippet = snippet.replace("/opt/strata/terminal/serve", str(serve_dir))
    exec(compile(patched_snippet, "<patch_nemochonk_vision>", "exec"), {})
    once_server = server_py.read_text(encoding="utf-8")
    once_dialect = dialect_py.read_text(encoding="utf-8")
    assert "_aiw_nemochonk_vision.expand_image_ids(ids, written)" in once_server
    assert "_aiw_nemochonk_vision.patch_template(" in once_dialect

    # Idempotent on second execution.
    exec(compile(patched_snippet, "<patch_nemochonk_vision>", "exec"), {})
    assert server_py.read_text(encoding="utf-8") == once_server
    assert dialect_py.read_text(encoding="utf-8") == once_dialect

    spec = importlib.util.spec_from_file_location(
        "_aiw_nemochonk_vision", serve_dir / "_aiw_nemochonk_vision.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    img_paths = []
    for idx in range(3):
        p = tmp_path / f"img_{idx}.png"
        Image.new("RGB", (1232, 868), (idx * 80, 100, 150)).save(p)
        img_paths.append(str(p))

    expanded = mod.expand_image_ids([1, 3, 10, 10, 10, 4], img_paths)
    assert expanded.count(10) == 4092  # 3 * (44 * 31)
    assert expanded.count(12) == 3 * 30  # [IMG_BREAK]
    assert expanded.count(13) == 3  # [IMG_END]
    assert mod.expand_image_ids(expanded, img_paths) == expanded

    sample_tpl = (
        '{%- elif part["type"] == "text" -%}\n'
        '                    {{- part["text"] -}}\n'
        '{%- elif msg["role"] == "tool" -%}\n'
        '        {{- "[TOOL_RESULTS]" -}}\n'
        '        {%- if msg["content"] is string -%}\n'
        '            {{- msg["content"] -}}\n'
        "        {%- else -%}\n"
        '            {{- msg["content"] | tojson -}}\n'
        "        {%- endif -%}\n"
        '        {{- "[/TOOL_RESULTS]" -}}\n'
    )
    patched_tpl = mod.patch_template(sample_tpl)
    assert patched_tpl.count('{{- "[IMG]" -}}') == 2
    assert 'msg["content"] is sequence' in patched_tpl


def test_every_catalog_variant_roundtrips_through_write_and_read_desired(tmp_path, monkeypatch):
    """All variants (incl. deepseek-1214-maya-xs, cyber-frost, ornith-*, etc. where
    FAMILIES[fam]['tag'] + model != vid) must resolve cleanly via resolve_variant and
    read_desired without falling back to known=False / engine='strata'."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "check_vram_fit", lambda *a, **kw: None)
    for vid, q in list(strata_manager.QUANTS.items()):
        if not strata_manager.variant_supported(vid):
            continue
        assert strata_manager.resolve_variant(None, vid) == vid
        assert strata_manager.resolve_variant(q["family"], q["model"]) == vid
        ctx = strata_manager.context_choices(vid)[0]
        strata_manager.write_desired(model=vid, context=ctx, vision=True, reinstall=False)
        desired = strata_manager.read_desired()
        assert desired["id"] == vid, f"mismatch for {vid}: {desired}"
        assert desired["known"] is True, f"unknown for {vid}: {desired}"
        assert desired["engine"] == strata_manager.variant_engine(vid)


def test_phase_honors_maya_unloaded_flag():
    assert strata_manager._phase("running", {"status": "ok", "unloaded": True}, []) == "unloaded"
    assert strata_manager._phase("running", {"status": "ok", "unloaded": False}, []) == "ready"
    assert strata_manager._phase("running", {"status": "ok", "loaded": False}, []) == "unloaded"


@pytest.mark.asyncio
async def test_restart_if_running_starts_stopped_maya_when_gpu_is_owned(tmp_path, monkeypatch):
    """When owner=='strata' and both containers are stopped (down_while_owner),
    restart_if_running must start Project Maya for deepseek-1214-maya-xs."""
    from app.ai import gpu_runtime

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "check_vram_fit", lambda *a, **kw: None)
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **strata_manager.QUANTS,
            "deepseek-1214-maya-xs": {
                "id": "deepseek-1214-maya-xs",
                "setup_id": "deepseek-1214-maya-xs",
                "family": "deepseek41",
                "model": "deepseek-1214-maya-xs",
                "ram_gb": 96.0,
                "engine": "maya",
            },
        },
    )
    strata_manager.write_desired(
        model="deepseek-1214-maya-xs", context=65536, vision=True, reinstall=False
    )
    assert strata_manager.read_desired()["id"] == "deepseek-1214-maya-xs"
    assert strata_manager.read_desired()["engine"] == "maya"

    started: list[str] = []

    async def _find_strata():
        return {"Id": "s1", "State": "exited"}

    async def _find_maya():
        return {"Id": "m1", "State": "exited"}

    async def _start_maya():
        started.append("maya")

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: gpu_runtime.STRATA)
    monkeypatch.setattr(strata_manager, "_find_container", _find_strata)
    monkeypatch.setattr(maya_lifecycle, "find_container", _find_maya)
    monkeypatch.setattr(maya_lifecycle, "start_server", _start_maya)

    ok = await strata_manager.restart_if_running()
    assert ok is True
    assert started == ["maya"]


def test_maya_ds4_and_mm3_controls_fast_context_and_calibration_preservation(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "check_vram_fit", lambda *a, **kw: None)
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **strata_manager.QUANTS,
            "deepseek-1214-maya-xs": {
                "id": "deepseek-1214-maya-xs",
                "setup_id": "deepseek-1214-maya-xs",
                "family": "deepseek41",
                "model": "deepseek-1214-maya-xs",
                "ram_gb": 96.0,
                "engine": "maya",
            },
        },
    )

    cfg_dir = tmp_path / "maya" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "maya-deepseek-1214-maya-xs.json").write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ds4",
                "args": ["--pack", "/p", "--max-context", "65536", "--dspark", "none"],
            }
        ),
        encoding="utf-8",
    )
    strata_manager.write_desired(
        model="deepseek-1214-maya-xs", context=262144, vision=True, reinstall=False
    )

    eff = strata_manager.effective_variant_settings("deepseek-1214-maya-xs")
    assert eff["supports_kv_type"] is False  # native MLA FP4
    assert eff["supports_vram_reserve"] is True
    assert eff["drafting_choices"] == ["auto", "dspark", "lookup", "dspark+lookup", "off"]
    assert eff["drafting"] == "off"

    strata_manager.write_variant_override(
        "deepseek-1214-maya-xs", drafting="dspark+lookup", vram_reserve_gb=1.5
    )
    args = strata_manager._config_args(strata_manager.read_runtime(), "deepseek-1214-maya-xs")
    assert args["--dspark"] == "on"
    assert args["--suffix-draft"] == "3"
    assert args["--reserve-mib"] == "1536"
    assert args["--max-context"] == "262144"

    # MiniMax M3.1 exposes FP16/Q8/Q4 KV cache and DSpark drafting.
    mm3_eff = strata_manager.effective_variant_settings("minimax-maya-xs")
    assert mm3_eff["kv_type_choices"] == ["f16", "q8", "q4"]
    assert mm3_eff["supports_vram_reserve"] is True
    assert mm3_eff["drafting_choices"] == ["auto", "dspark", "lookup", "dspark+lookup", "off"]
    strata_manager.write_variant_override("minimax-maya-xs", kv_type="q4", drafting="dspark")
    mm3_args = strata_manager._config_args(strata_manager.read_runtime(), "minimax-maya-xs")
    assert mm3_args["--kv-cache"] == "fp4"
    assert mm3_args["--dspark"] == "on"

    # MAYA_ENTRYPOINT_SCRIPT preserves existing speed_calibration across setup passes.
    assert "speed_calibration" in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT
    assert '"--drafting"' in maya_lifecycle.MAYA_ENTRYPOINT_SCRIPT

    # Loading stage parser distinguishes speed calibration and weight loading from KV cache warmup.
    cal_info = strata_manager._parse_loading_info(
        ["Speed calibration: the DSpark drafter or none?", "[1/2] warming up - one short answer"],
        "maya",
    )
    assert "Калибровка скорости" in cal_info["stage_label"]
    wt_info = strata_manager._parse_loading_info(
        ["17:36:42 [maya] starting the engine: reading the model's weights ..."], "maya"
    )
    assert "Загрузка весов" in wt_info["stage_label"]


@pytest.mark.asyncio
async def test_delete_quant_removes_legacy_only_config_on_strata_02_and_orphaned_mmproj(
    tmp_path, monkeypatch
):
    """A Strata 0.1 config in config/ without install/ must delete locally on Strata 0.2+."""
    import json

    from app.ai.providers import strata_catalog_source, strata_lifecycle

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_desired(model="IQ2_XS", context=65536, vision=True, reinstall=False)
    cfg_dir = tmp_path / "config"
    models_dir = tmp_path / "Strata-data" / "models"
    mtp_dir = tmp_path / "Strata-data" / "mtp" / "rt"
    cfg_dir.mkdir(parents=True)
    models_dir.mkdir(parents=True)
    mtp_dir.mkdir(parents=True)

    mmproj = models_dir / "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf"
    mmproj_done = models_dir / "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf.done"
    mmproj.write_bytes(b"v" * 2_000_000)
    mmproj_done.write_text("ok", encoding="utf-8")
    (mtp_dir / "draft.bin").write_bytes(b"m" * 1000)

    legacy_cfg = cfg_dir / "strata-swift-iq3_xxs.json"
    legacy_cfg.write_text(
        json.dumps(
            {
                "exe": "/opt/strata/engine/strata",
                "args": [
                    "--pack",
                    "/data/packs/swift-iq3_xxs",
                    "--mtp",
                    "/data/mtp/rt",
                ],
                "vision": {"mmproj": "/data/models/mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf"},
            }
        ),
        encoding="utf-8",
    )

    async def fake_version():
        return {"version": "0.2.36"}

    async def no_dl():
        return None

    async def fail_official(variant):
        raise strata_catalog_source.StrataCatalogSourceError(
            f"no installed model {variant['setup_id']!r}"
        )

    monkeypatch.setattr(strata_lifecycle, "server_version", fake_version)
    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(strata_catalog_source, "remove_official_variant", fail_official)

    assert "swift-IQ3_XXS" in strata_manager.installed_quants()
    await strata_manager.delete_quant("swift-IQ3_XXS")
    assert "swift-IQ3_XXS" not in strata_manager.installed_quants()
    assert not legacy_cfg.exists()
    assert not mmproj.exists()
    assert not mmproj_done.exists()
    # Shared cross-family MTP directory must never be touched.
    assert (mtp_dir / "draft.bin").exists()


@pytest.mark.asyncio
async def test_delete_quant_unlinks_coexisting_legacy_config_after_official_02_remove(
    tmp_path, monkeypatch
):
    """If both install/ and legacy config/ exist, official 0.2 removal must also clear legacy."""
    import json

    from app.ai.providers import strata_catalog_source, strata_lifecycle

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_desired(model="IQ2_XS", context=65536, vision=True, reinstall=False)
    inst_dir = tmp_path / "install"
    cfg_dir = tmp_path / "config"
    models_dir = tmp_path / "Strata-data" / "models"
    inst_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)
    models_dir.mkdir(parents=True)

    mmproj = models_dir / "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf"
    mmproj.write_bytes(b"v" * 2_000_000)

    cfg_body = json.dumps(
        {
            "exe": "component:strata-engine",
            "args": ["--pack", "/data/Strata-data/packs/swift-iq3_xxs"],
            "vision": {
                "mmproj": "/data/Strata-data/models/mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf"
            },
        }
    )
    inst_cfg = inst_dir / "strata-swift-iq3_xxs.json"
    legacy_cfg = cfg_dir / "strata-swift-iq3_xxs.json"
    inst_cfg.write_text(cfg_body, encoding="utf-8")
    legacy_cfg.write_text(cfg_body, encoding="utf-8")

    async def fake_version():
        return {"version": "0.2.36"}

    async def no_dl():
        return None

    async def official_remove(variant):
        inst_cfg.unlink(missing_ok=True)
        return {"plan": {"model": variant["setup_id"].lower(), "gb": 0.0}, "failed": []}

    monkeypatch.setattr(strata_lifecycle, "server_version", fake_version)
    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(strata_catalog_source, "remove_official_variant", official_remove)

    await strata_manager.delete_quant("swift-IQ3_XXS")
    assert not inst_cfg.exists()
    assert not legacy_cfg.exists()
    assert not mmproj.exists()
    assert "swift-IQ3_XXS" not in strata_manager.installed_quants()


def test_maya_deepseek_1214_size_on_disk_counts_tier_shards_not_just_pack_subdir(
    tmp_path, monkeypatch
):
    """DeepSeek-1214 Maya-XS stores GGUF shards in installer.model_dir, not only --pack subdir."""
    import json

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        strata_manager,
        "QUANTS",
        {
            **strata_manager.QUANTS,
            "deepseek-1214-maya-xs": {
                "id": "deepseek-1214-maya-xs",
                "setup_id": "deepseek-1214-maya-xs",
                "family": "deepseek41",
                "model": "deepseek-1214-maya-xs",
                "label": "Maya-XS",
                "download_gb": 278.1,
                "ram_gb": 96.0,
                "engine": "maya",
            },
        },
    )
    tier_dir = (
        tmp_path / "Strata-data" / "models" / "DeepSeek-V4.1-Flash-1214-Maya-GGUF" / "Maya-XS"
    )
    pack_dir = tier_dir / "maya-ds4"
    pack_dir.mkdir(parents=True)
    (pack_dir / "sources.json").write_text("{}", encoding="utf-8")
    shard = tier_dir / "DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-00001-of-00005.gguf"
    with shard.open("wb") as handle:
        handle.truncate(200_000_000)

    cfg_dir = tmp_path / "maya" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "maya-deepseek-1214-maya-xs.json").write_text(
        json.dumps(
            {
                "exe": "/opt/maya/build/maya-ds4",
                "args": [
                    "--pack",
                    "/data/Strata-data/models/DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-XS/maya-ds4",
                ],
                "installer": {
                    "model_dir": "/data/Strata-data/models/DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-XS"
                },
            }
        ),
        encoding="utf-8",
    )

    size_gb = strata_manager._size_on_disk_gb("deepseek-1214-maya-xs")
    assert size_gb is not None and size_gb >= 0.2
