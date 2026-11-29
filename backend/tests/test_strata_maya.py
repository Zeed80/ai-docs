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
