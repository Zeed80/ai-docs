"""Unit tests for multi-disk model storage, Strata disk move, and SSD telemetry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.ai import gpu_manager, storage_disks
from app.ai.providers import llamacpp_manager, strata_manager


def test_storage_disks_fails_closed_when_extra_same_device(tmp_path: Path, monkeypatch):
    primary = tmp_path / "primary"
    extra = tmp_path / "extra"
    primary.mkdir()
    extra.mkdir()
    monkeypatch.setenv("EXTRA_MODELS_MOUNT", str(extra))
    monkeypatch.delenv("AIW_ALLOW_SAME_DEV_EXTRA", raising=False)

    assert storage_disks.is_extra_disk_mounted(primary) is False
    disks = storage_disks.list_storage_disks(primary)
    assert [d["id"] for d in disks] == ["primary", "extra"]
    assert disks[0]["available"] is True
    assert disks[1]["available"] is False
    assert disks[1]["free_gb"] is None
    with pytest.raises(ValueError, match="не смонтирован"):
        storage_disks.require_extra_disk(primary)


def test_storage_disks_available_when_allowed_in_tests(tmp_path: Path, monkeypatch):
    primary = tmp_path / "primary"
    extra = tmp_path / "extra"
    primary.mkdir()
    extra.mkdir()
    monkeypatch.setenv("EXTRA_MODELS_MOUNT", str(extra))
    monkeypatch.setenv("AIW_ALLOW_SAME_DEV_EXTRA", "1")

    assert storage_disks.is_extra_disk_mounted(primary) is True
    disks = storage_disks.list_storage_disks(primary)
    assert disks[1]["available"] is True
    assert disks[1]["free_gb"] is not None
    assert storage_disks.require_extra_disk(primary) == extra


def test_read_ssd_telemetry_filters_dead_mn5236_and_sorts_by_pci(tmp_path: Path):
    # Dead MN-5236 at -273.15 C (0 Kelvin) must be skipped
    h0 = tmp_path / "hwmon0"
    (h0 / "device").mkdir(parents=True)
    (h0 / "name").write_text("nvme\n")
    (h0 / "device" / "model").write_text("MN-5236\n")
    (h0 / "device" / "address").write_text("0000:0f:00.0\n")
    (h0 / "temp1_input").write_text("-273150\n")

    # Healthy WD Black SN7100 with 3 sensors
    h1 = tmp_path / "hwmon1"
    (h1 / "device").mkdir(parents=True)
    (h1 / "name").write_text("nvme\n")
    (h1 / "device" / "model").write_text("WD_BLACK SN7100 2TB                     \n")
    (h1 / "device" / "address").write_text("0000:02:00.0\n")
    (h1 / "temp1_input").write_text("34850\n")
    (h1 / "temp2_input").write_text("41200\n")
    (h1 / "temp3_input").write_text("35900\n")

    # Healthy second drive at higher PCI address
    h2 = tmp_path / "hwmon2"
    (h2 / "device").mkdir(parents=True)
    (h2 / "name").write_text("nvme\n")
    (h2 / "device" / "model").write_text("Samsung SSD 990 PRO 2TB\n")
    (h2 / "device" / "address").write_text("0000:0e:00.0\n")
    (h2 / "temp1_input").write_text("42000\n")

    # Non-SSD hwmon sensor must be ignored
    h3 = tmp_path / "hwmon3"
    h3.mkdir()
    (h3 / "name").write_text("k10temp\n")
    (h3 / "temp1_input").write_text("50000\n")

    ssds = gpu_manager.read_ssd_telemetry(tmp_path)
    assert len(ssds) == 2
    assert ssds[0].id == "0000:02:00.0"
    assert ssds[0].label == "WD"
    assert ssds[0].temp_c == 34.9
    assert ssds[0].temp_controller_c == 41.2
    assert ssds[0].temp_nand_c == 35.9
    assert ssds[1].id == "0000:0e:00.0"
    assert ssds[1].label == "Samsung"
    assert ssds[1].temp_c == 42.0


@pytest.mark.asyncio
async def test_llamacpp_extra_disk_path_list_and_delete(tmp_path: Path, monkeypatch):
    primary = tmp_path / "llamacpp-primary"
    extra_mount = tmp_path / "scratch-nvme"
    extra_lc = extra_mount / "llamacpp"
    primary.mkdir()
    extra_lc.mkdir(parents=True)

    monkeypatch.setattr(llamacpp_manager, "_MODELS_DIR", primary)
    monkeypatch.setattr(llamacpp_manager, "_load_config", lambda: {"model": ""})
    monkeypatch.setenv("EXTRA_MODELS_MOUNT", str(extra_mount))
    monkeypatch.setenv("AIW_ALLOW_SAME_DEV_EXTRA", "1")

    p_file = primary / "a-primary.gguf"
    e_file = extra_lc / "b-extra.gguf"
    p_file.write_bytes(b"1234")
    e_file.write_bytes(b"12345678")

    assert llamacpp_manager._backend_to_server_path(str(p_file)) == "/models/a-primary.gguf"
    assert llamacpp_manager._backend_to_server_path(str(e_file)) == str(e_file)

    models = await llamacpp_manager.list_gguf_models()
    by_name = {m.name: m for m in models}
    assert by_name["a-primary.gguf"].storage_disk == "primary"
    assert by_name["b-extra.gguf"].storage_disk == "extra"

    res = await llamacpp_manager.delete_gguf_model("b-extra.gguf")
    assert res == {"deleted": "b-extra.gguf"}
    assert not e_file.exists()
    assert p_file.exists()


@pytest.mark.asyncio
async def test_strata_move_quant_disk_preserves_shared_files(tmp_path: Path, monkeypatch):
    data = tmp_path / "strata-data"
    extra_mount = tmp_path / "scratch-nvme"
    (data / "install").mkdir(parents=True)
    (data / "Strata-data" / "models" / "qwen4-35b-a3b").mkdir(parents=True)
    (data / "Strata-data" / "packs" / "qwen4-35b-a3b-ud-iq4_xs").mkdir(parents=True)
    extra_mount.mkdir()

    monkeypatch.setenv("STRATA_DATA_DIR", str(data))
    monkeypatch.setenv("EXTRA_MODELS_MOUNT", str(extra_mount))
    monkeypatch.setenv("AIW_ALLOW_SAME_DEV_EXTRA", "1")

    # Mock docker & installer checks (no active server / installer)
    from app.ai.providers import maya_lifecycle, strata_lifecycle

    async def _none(*_a, **_kw):
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", _none)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", _none)
    monkeypatch.setattr(strata_manager, "_find_container", _none)
    monkeypatch.setattr(maya_lifecycle, "find_container", _none)

    # Create exclusive model + pack files for qwen4-35b-a3b-UD-IQ4_XS and a shared mmproj
    trunk = data / "Strata-data" / "models" / "qwen4-35b-a3b" / "trunk40-UD-IQ4_XS.gguf"
    trunk_done = trunk.with_name(trunk.name + ".done")
    shared_mmproj = data / "Strata-data" / "models" / "qwen4-35b-a3b" / "mmproj-BF16.gguf"
    pack_file = data / "Strata-data" / "packs" / "qwen4-35b-a3b-ud-iq4_xs" / "experts.bin"
    trunk.write_bytes(b"trunk-bytes")
    trunk_done.write_text("ok")
    shared_mmproj.write_bytes(b"mmproj-bytes")
    pack_file.write_bytes(b"pack-bytes")

    vid = "qwen4-35b-a3b-UD-IQ4_XS"
    other_vid = "qwen4-35b-a3b-UD-Q4_K_XL"
    if vid not in strata_manager.QUANTS or other_vid not in strata_manager.QUANTS:
        pytest.skip("Qwen4 variants not present in current catalog")

    cfg_path = strata_manager._config_path(vid)
    cfg_path.write_text(
        json.dumps(
            {
                "args": [
                    "--pack",
                    "/data/Strata-data/packs/qwen4-35b-a3b-ud-iq4_xs",
                    "--native",
                    "/data/Strata-data/models/qwen4-35b-a3b/trunk40-UD-IQ4_XS.gguf",
                ],
                "vision": {
                    "mmproj": "/data/Strata-data/models/qwen4-35b-a3b/mmproj-BF16.gguf",
                },
            }
        ),
        encoding="utf-8",
    )
    # Second installed variant still references shared_mmproj on primary
    other_cfg = strata_manager._config_path(other_vid)
    other_cfg.write_text(
        json.dumps(
            {
                "args": ["--native", "/data/Strata-data/models/qwen4-35b-a3b/other.gguf"],
                "vision": {
                    "mmproj": "/data/Strata-data/models/qwen4-35b-a3b/mmproj-BF16.gguf",
                },
            }
        ),
        encoding="utf-8",
    )

    assert strata_manager.quant_storage_disk(vid) == "primary"

    # Move primary -> extra
    res = await strata_manager.move_quant_disk(vid, "extra")
    assert res["storage_disk"] == "extra"
    assert strata_manager.quant_storage_disk(vid) == "extra"

    extra_trunk = (
        extra_mount
        / "strata"
        / "Strata-data"
        / "models"
        / "qwen4-35b-a3b"
        / "trunk40-UD-IQ4_XS.gguf"
    )
    extra_mmproj = (
        extra_mount / "strata" / "Strata-data" / "models" / "qwen4-35b-a3b" / "mmproj-BF16.gguf"
    )
    extra_pack = (
        extra_mount / "strata" / "Strata-data" / "packs" / "qwen4-35b-a3b-ud-iq4_xs" / "experts.bin"
    )
    assert extra_trunk.is_file()
    assert extra_trunk.with_name(extra_trunk.name + ".done").is_file()
    assert extra_pack.is_file()
    assert extra_mmproj.is_file()
    # Exclusive files removed from primary, shared mmproj preserved for other_vid!
    assert not trunk.exists()
    assert not pack_file.exists()
    assert shared_mmproj.is_file()

    # Move extra -> primary
    res_back = await strata_manager.move_quant_disk(vid, "primary")
    assert res_back["storage_disk"] == "primary"
    assert strata_manager.quant_storage_disk(vid) == "primary"
    assert trunk.is_file()
    assert pack_file.is_file()
    assert not extra_trunk.exists()
