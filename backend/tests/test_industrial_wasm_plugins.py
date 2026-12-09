"""Stage 2 tests: Built-in industrial Rust->WASM calculators, REST API, and `tech` capability."""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api.capability_router import capability_action_map, validate_capability_catalog
from app.api.wasm_plugins_api import router as wasm_plugins_router
from app.auth.jwt import _DEV_USER, get_current_user
from app.domain import industrial_wasm_pack as pack
from app.domain.industrial_wasm_pack import (
    PINNED_SHA256,
    UnknownWasmPluginError,
    WasmPluginInputError,
    list_industrial_plugins,
    run_industrial_plugin,
)
from app.domain.wasm_plugins import WasmPluginError


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(wasm_plugins_router, prefix="/api/wasm-plugins")
    app.dependency_overrides[get_current_user] = lambda: _DEV_USER
    return app


def test_list_industrial_plugins_all_available_and_pinned():
    plugins = list_industrial_plugins()
    assert len(plugins) == 4
    names = {p["name"] for p in plugins}
    assert names == {
        "gost_tolerance_fit",
        "cutting_regimes",
        "cnc_gcode_linter",
        "metal_blank_mass",
    }
    for p in plugins:
        assert p["available"] is True
        assert p["size_bytes"] > 10_000
        assert p["sha256"] == PINNED_SHA256[p["name"]]
        assert p["input_schema"]["type"] == "object"
        assert isinstance(p["example_input"], dict)


def test_gost_tolerance_fit_clearance_interference_transition_and_single_zones():
    res_clr = run_industrial_plugin(
        "gost_tolerance_fit",
        {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "g6"},
    )
    assert res_clr["ok"] is True
    assert res_clr["fuel_consumed"] > 0
    out_clr = res_clr["result"]
    assert out_clr["hole"]["ES_um"] == 25.0
    assert out_clr["hole"]["EI_um"] == 0.0
    assert out_clr["hole"]["max_mm"] == 50.025
    assert out_clr["hole"]["min_mm"] == 50.0
    assert out_clr["shaft"]["es_um"] == -9.0
    assert out_clr["shaft"]["ei_um"] == -25.0
    assert out_clr["fit"]["type"] == "clearance"
    assert out_clr["fit"]["type_ru"] == "с зазором"
    assert out_clr["fit"]["min_clearance_um"] == 9.0
    assert out_clr["fit"]["max_clearance_um"] == 50.0

    res_int = run_industrial_plugin(
        "gost_tolerance_fit",
        {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "p6"},
    )["result"]
    assert res_int["fit"]["type"] == "interference"
    assert res_int["fit"]["type_ru"] == "с натягом"
    assert res_int["fit"]["min_clearance_um"] == -42.0
    assert res_int["fit"]["max_clearance_um"] == -1.0

    res_trn = run_industrial_plugin(
        "gost_tolerance_fit",
        {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "k6"},
    )["result"]
    assert res_trn["fit"]["type"] == "transition"
    assert res_trn["fit"]["type_ru"] == "переходная"

    # Single-zone hole and shaft including extended letters (E/P/d/r/s)
    hole_only = run_industrial_plugin(
        "gost_tolerance_fit", {"nominal_mm": 100.0, "hole_zone": "P7"}
    )["result"]
    assert hole_only["hole"]["ES_um"] == -24.0
    assert hole_only["hole"]["EI_um"] == -59.0
    assert "shaft" not in hole_only
    assert "fit" not in hole_only

    shaft_only = run_industrial_plugin(
        "gost_tolerance_fit", {"nominal_mm": 75.0, "shaft_zone": "s6"}
    )["result"]
    assert shaft_only["shaft"]["ei_um"] == 59.0
    assert shaft_only["shaft"]["es_um"] == 78.0
    assert "hole" not in shaft_only

    with pytest.raises(WasmPluginInputError, match="1..500"):
        run_industrial_plugin("gost_tolerance_fit", {"nominal_mm": 750.0, "hole_zone": "H7"})


def test_cutting_regimes_milling_turning_drilling_and_power_warning():
    mill = run_industrial_plugin(
        "cutting_regimes",
        {
            "operation": "milling",
            "iso_group": "P",
            "tool_diameter_mm": 12.0,
            "teeth": 4,
            "ap_mm": 3.0,
            "ae_mm": 6.0,
            "machine_max_rpm": 12000,
            "machine_power_kw": 15.0,
        },
    )["result"]
    assert mill["ok"] is True
    assert mill["spindle_rpm"] == 4775
    assert mill["feed_mm_rev"] == pytest.approx(0.32, abs=1e-3)
    assert mill["cutting_power_kw"] > 0
    assert mill["spindle_torque_nm"] > 0
    assert mill["warnings"] == []

    overload = run_industrial_plugin(
        "cutting_regimes",
        {
            "operation": "milling",
            "iso_group": "P",
            "tool_diameter_mm": 20.0,
            "vc_m_min": 220.0,
            "fz_mm": 0.12,
            "teeth": 4,
            "ap_mm": 10.0,
            "ae_mm": 15.0,
            "machine_max_rpm": 10000,
            "machine_power_kw": 2.5,
        },
    )["result"]
    assert overload["power_utilization_pct"] > 100.0
    assert any("overload" in w.lower() for w in overload["warnings"])

    turn = run_industrial_plugin(
        "cutting_regimes",
        {"operation": "turning", "iso_group": "M", "tool_diameter_mm": 60.0, "ap_mm": 2.0},
    )["result"]
    assert turn["operation"] == "turning"
    assert turn["mrr_cm3_min"] > 0

    drill = run_industrial_plugin(
        "cutting_regimes",
        {"operation": "drilling", "iso_group": "N", "tool_diameter_mm": 10.0},
    )["result"]
    assert drill["operation"] == "drilling"
    assert drill["spindle_rpm"] > 0


def test_cnc_gcode_linter_valid_and_error_detection():
    valid_gcode = (
        "%\nO1001\nG90 G54\nT01 M06\nM03 S3000\n"
        "G00 X0 Y0 Z10\nG01 Z-2 F200\nG01 X50 Y20\nG00 Z10\nM05\nM30\n"
    )
    ok_res = run_industrial_plugin("cnc_gcode_linter", {"gcode": valid_gcode, "safe_z_mm": 0.0})[
        "result"
    ]
    assert ok_res["valid"] is True
    assert ok_res["errors"] == []
    assert ok_res["warnings"] == []
    assert ok_res["tools_used"] == ["T01"]
    assert ok_res["bounding_box_mm"] == {
        "x_min": 0.0,
        "x_max": 50.0,
        "y_min": 0.0,
        "y_max": 20.0,
        "z_min": -2.0,
        "z_max": 10.0,
    }
    assert ok_res["estimated_cutting_time_sec"] > 0

    bad_gcode = "G90\nT02 M06\nG00 X0 Y0 Z5\nG00 Z-3.0\nG01 X40\n"
    bad_res = run_industrial_plugin("cnc_gcode_linter", {"gcode": bad_gcode, "safe_z_mm": 0.0})[
        "result"
    ]
    assert bad_res["valid"] is False
    err_codes = {e["code"] for e in bad_res["errors"]}
    warn_codes = {w["code"] for w in bad_res["warnings"]}
    assert {"RAPID_PLUNGE", "SPINDLE_OFF_CUT", "MISSING_FEEDRATE"} <= err_codes
    assert "MISSING_PROGRAM_END" in warn_codes


def test_large_3000_line_cnc_gcode_program_succeeds():
    gcode = "\n".join(
        ["O2026", "G90 G54 G17", "T01 M06", "S3200 M03", "G00 X0 Y0 Z10."]
        + [f"G01 X{i * 0.5:.2f} Y{(i % 20) * 1.2:.2f} Z-2.5 F450" for i in range(1, 3000)]
        + ["G00 Z50.", "M05", "M30"]
    )
    out = run_industrial_plugin("cnc_gcode_linter", {"gcode": gcode, "safe_z_mm": 0.0})
    assert out["ok"] is True
    assert out["result"]["valid"] is True
    assert out["result"]["line_count"] >= 3000


def test_metal_blank_mass_round_bar_tube_plate_hex_and_kim_warning():
    bar = run_industrial_plugin(
        "metal_blank_mass",
        {
            "shape": "round_bar",
            "material": "steel_45",
            "diameter_mm": 60.0,
            "length_mm": 200.0,
            "allowance_length_mm": 5.0,
            "part_net_mass_kg": 1.2,
            "batch_qty": 10,
        },
    )["result"]
    assert bar["density_g_cm3"] == 7.85
    assert bar["blank_mass_kg"] == pytest.approx(4.55, abs=0.01)
    assert bar["batch_total_mass_kg"] == pytest.approx(45.5, abs=0.05)
    assert bar["chip_mass_kg"] == pytest.approx(3.35, abs=0.01)
    assert bar["kim"] < 0.3
    assert bar["kim_warning"] is not None

    tube = run_industrial_plugin(
        "metal_blank_mass",
        {
            "shape": "tube",
            "material": "12x18n10t",
            "diameter_mm": 60.0,
            "inner_diameter_mm": 40.0,
            "length_mm": 100.0,
            "allowance_length_mm": 0.0,
            "part_net_mass_kg": 0.9,
        },
    )["result"]
    assert tube["density_g_cm3"] == 7.9
    assert tube["blank_mass_kg"] < 1.5
    assert tube["kim"] > 0.6
    assert tube["kim_warning"] is None

    plate = run_industrial_plugin(
        "metal_blank_mass",
        {
            "shape": "plate",
            "material": "d16t",
            "width_mm": 100.0,
            "thickness_mm": 20.0,
            "length_mm": 150.0,
            "allowance_length_mm": 0.0,
        },
    )["result"]
    assert plate["density_g_cm3"] == 2.78
    assert plate["volume_cm3"] == pytest.approx(300.0, abs=0.01)

    hex_bar = run_industrial_plugin(
        "metal_blank_mass",
        {
            "shape": "hex",
            "material": "40x",
            "hex_s_mm": 24.0,
            "length_mm": 100.0,
            "allowance_length_mm": 0.0,
        },
    )["result"]
    assert hex_bar["density_g_cm3"] == 7.82
    assert hex_bar["blank_mass_kg"] > 0


def test_sha256_tamper_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in PINNED_SHA256:
        shutil.copy2(pack.WASM_PACK_DIR / f"{name}.wasm", tmp_path / f"{name}.wasm")

    tampered = tmp_path / "gost_tolerance_fit.wasm"
    raw = bytearray(tampered.read_bytes())
    raw[-1] ^= 0xFF
    tampered.write_bytes(bytes(raw))

    monkeypatch.setattr(pack, "WASM_PACK_DIR", tmp_path)
    with pytest.raises(WasmPluginError, match="wasm_sha256_mismatch"):
        run_industrial_plugin(
            "gost_tolerance_fit",
            {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "g6"},
        )


def test_unknown_plugin_raises():
    with pytest.raises(UnknownWasmPluginError, match="Unknown industrial WASM plugin"):
        run_industrial_plugin("nonexistent_calc", {})


@pytest.mark.asyncio
async def test_wasm_plugins_rest_api_endpoints_and_422():
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_list = await client.get("/api/wasm-plugins")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["total"] == 4
        assert len(body["plugins"]) == 4

        # Nested {"plugin": ..., "input": {...}}
        r_run = await client.post(
            "/api/wasm-plugins/run",
            json={
                "plugin": "gost_tolerance_fit",
                "input": {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "g6"},
            },
        )
        assert r_run.status_code == 200
        data = r_run.json()
        assert data["ok"] is True
        assert data["plugin"] == "gost_tolerance_fit"
        assert data["result"]["fit"]["type"] == "clearance"
        assert data["plugin_sha256"] == PINNED_SHA256["gost_tolerance_fit"]

        # Flat capability-style payload (top-level keys without `input`)
        r_flat = await client.post(
            "/api/wasm-plugins/run",
            json={
                "plugin": "metal_blank_mass",
                "shape": "round_bar",
                "material": "steel_45",
                "diameter_mm": 40.0,
                "length_mm": 100.0,
            },
        )
        assert r_flat.status_code == 200
        assert r_flat.json()["result"]["ok"] is True

        # Unknown plugin -> 422
        r_unknown = await client.post(
            "/api/wasm-plugins/run",
            json={"plugin": "no_such_plugin", "input": {}},
        )
        assert r_unknown.status_code == 422

        # Invalid plugin input -> 422
        r_bad = await client.post(
            "/api/wasm-plugins/run",
            json={"plugin": "gost_tolerance_fit", "input": {"nominal_mm": -10}},
        )
        assert r_bad.status_code == 422


def test_capability_catalog_and_main_mount():
    assert validate_capability_catalog() == []
    tech_actions = set(capability_action_map()["tech"])
    assert {"wasm_plugin_list", "wasm_plugin_run"} <= tech_actions

    from app.main import app

    openapi_paths = app.openapi()["paths"]
    assert "/api/wasm-plugins" in openapi_paths
    assert "/api/wasm-plugins/run" in openapi_paths
