"""Built-in industrial Rust->WASM calculators executed inside the air-gapped `wasmi` sandbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.domain.wasm_plugins import (
    WasmPluginError,
    module_sha256,
    run_wasm_plugin,
)

WASM_PACK_DIR = Path(__file__).resolve().parent / "wasm_pack"
DEFAULT_INDUSTRIAL_FUEL_LIMIT = 250_000_000
DEFAULT_INDUSTRIAL_MAX_MEMORY_BYTES = 32 * 1024 * 1024
_VERIFIED_WASM_CACHE: dict[tuple[str, int, int, str], bytes] = {}

PINNED_SHA256: dict[str, str] = {
    "gost_tolerance_fit": "a7b91a32ad920719f1d016514a18adeaa7bb11cb56964f21d7028afdb5ee12ef",
    "cutting_regimes": "0c5dfbb1975ad4489e6791360bb91ccae0a288d928e07bcfa20a6c74c6ee71c6",
    "cnc_gcode_linter": "ffa02fbc7196b1dd13a43aed8312d64c637777b1f6ac363f99979b5c7553fc35",
    "metal_blank_mass": "2a554bc83d51e2003ef6e91debb7c9670a7d0acc9d9e7cac85e531eb482349e7",
}

INDUSTRIAL_PLUGINS: dict[str, dict[str, Any]] = {
    "gost_tolerance_fit": {
        "name": "gost_tolerance_fit",
        "title": "ГОСТ 25346 / ISO 286 — допуски и посадки",
        "description": (
            "Детерминированный расчёт предельных отклонений отверстий (H, JS, K, M, N, P, F, G, E) "
            "и валов (h, g, f, e, d, js, k, m, n, p, r, s) для 1..500 мм, IT5..IT14, а также типа посадки."
        ),
        "standard": "ГОСТ 25346-2013 / ISO 286-1",
        "input_schema": {
            "type": "object",
            "properties": {
                "nominal_mm": {"type": "number", "minimum": 1.0, "maximum": 500.0},
                "hole_zone": {"type": "string", "description": "Напр. H7, JS7, K7, F8"},
                "shaft_zone": {"type": "string", "description": "Напр. g6, h6, k6, p6"},
            },
            "required": ["nominal_mm"],
        },
        "example_input": {"nominal_mm": 50.0, "hole_zone": "H7", "shaft_zone": "g6"},
    },
    "cutting_regimes": {
        "name": "cutting_regimes",
        "title": "Режимы резания и мощность шпинделя",
        "description": (
            "Расчёт оборотов шпинделя, минутной подачи, MRR, потребляемой мощности резания и крутящего "
            "момента по группам материалов ISO 513 (P/M/K/N/S/H) для точения, фрезерования и сверления."
        ),
        "standard": "ISO 513 / методика Kienzle",
        "input_schema": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["milling", "turning", "drilling"]},
                "iso_group": {"type": "string", "enum": ["P", "M", "K", "N", "S", "H"]},
                "tool_diameter_mm": {"type": "number", "exclusiveMinimum": 0},
                "vc_m_min": {"type": "number"},
                "fz_mm": {"type": "number"},
                "fn_mm_rev": {"type": "number"},
                "teeth": {"type": "integer", "minimum": 1},
                "ap_mm": {"type": "number"},
                "ae_mm": {"type": "number"},
                "machine_max_rpm": {"type": "number"},
                "machine_power_kw": {"type": "number"},
            },
            "required": ["operation", "iso_group", "tool_diameter_mm"],
        },
        "example_input": {
            "operation": "milling",
            "iso_group": "P",
            "tool_diameter_mm": 12.0,
            "teeth": 4,
            "ap_mm": 3.0,
            "ae_mm": 6.0,
            "machine_max_rpm": 12000,
            "machine_power_kw": 15.0,
        },
    },
    "cnc_gcode_linter": {
        "name": "cnc_gcode_linter",
        "title": "Верификатор УП ЧПУ (G-code linter)",
        "description": (
            "Статический разбор G-code (Fanuc/Siemens/Haas/BaltSystem): проверка врезания на G00, "
            "резания без M03/M04 или без F > 0, наличия M30/M02, используемых инструментов, габаритов и времени."
        ),
        "standard": "ISO 6983 / ГОСТ 20999",
        "input_schema": {
            "type": "object",
            "properties": {
                "gcode": {"type": "string"},
                "safe_z_mm": {"type": "number", "default": 0.0},
            },
            "required": ["gcode"],
        },
        "example_input": {
            "gcode": "G90 G54\nT01 M06\nM03 S3000\nG00 X0 Y0 Z10\nG01 Z-2 F200\nG01 X50\nG00 Z10\nM05\nM30\n",
            "safe_z_mm": 0.0,
        },
    },
    "metal_blank_mass": {
        "name": "metal_blank_mass",
        "title": "Масса заготовки, стружки и КИМ по ГОСТ",
        "description": (
            "Расчёт объёма, массы заготовки на деталь и партию, массы стружки и коэффициента "
            "использования материала (КИМ) для круга, трубы, листа и шестигранника."
        ),
        "standard": "ГОСТ прокат / нормирование расхода металла",
        "input_schema": {
            "type": "object",
            "properties": {
                "shape": {"type": "string", "enum": ["round_bar", "tube", "plate", "hex"]},
                "material": {
                    "type": "string",
                    "description": "steel_45 | 40x | 12x18n10t | d16t | br_azh9_4 | sch20 | vt6",
                },
                "density_g_cm3": {"type": "number"},
                "diameter_mm": {"type": "number"},
                "inner_diameter_mm": {"type": "number"},
                "width_mm": {"type": "number"},
                "thickness_mm": {"type": "number"},
                "hex_s_mm": {"type": "number"},
                "length_mm": {"type": "number"},
                "allowance_length_mm": {"type": "number", "default": 5.0},
                "part_net_mass_kg": {"type": "number"},
                "batch_qty": {"type": "integer", "minimum": 1, "default": 1},
            },
            "required": ["shape", "material", "length_mm"],
        },
        "example_input": {
            "shape": "round_bar",
            "material": "steel_45",
            "diameter_mm": 50.0,
            "length_mm": 120.0,
            "allowance_length_mm": 5.0,
            "part_net_mass_kg": 1.45,
            "batch_qty": 10,
        },
    },
}


class UnknownWasmPluginError(WasmPluginError, ValueError):
    """Raised when the requested built-in WASM plugin name is unknown."""


class WasmPluginInputError(WasmPluginError, ValueError):
    """Raised when input payload fails validation inside a WASM plugin."""


def list_industrial_plugins() -> list[dict[str, Any]]:
    """Return metadata, pinned SHA-256 digests, and schemas for all built-in WASM plugins."""
    items: list[dict[str, Any]] = []
    for name, meta in INDUSTRIAL_PLUGINS.items():
        wasm_path = WASM_PACK_DIR / f"{name}.wasm"
        pinned = PINNED_SHA256[name]
        if wasm_path.is_file():
            raw = wasm_path.read_bytes()
            actual_sha = module_sha256(raw)
            size_bytes = len(raw)
            available = actual_sha == pinned
        else:
            actual_sha = ""
            size_bytes = 0
            available = False
        items.append(
            {
                **meta,
                "sha256": actual_sha,
                "pinned_sha256": pinned,
                "size_bytes": size_bytes,
                "available": available,
            }
        )
    return items


def run_industrial_plugin(plugin_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Verify pinned SHA-256 and execute a built-in industrial WASM plugin in `wasmi`."""
    if plugin_name not in INDUSTRIAL_PLUGINS:
        available = ", ".join(sorted(INDUSTRIAL_PLUGINS))
        raise UnknownWasmPluginError(
            f"Unknown industrial WASM plugin '{plugin_name}'. Available: {available}"
        )
    if not isinstance(payload, dict):
        raise WasmPluginInputError("Plugin input must be a JSON object")

    wasm_path = WASM_PACK_DIR / f"{plugin_name}.wasm"
    if not wasm_path.is_file():
        raise WasmPluginError(f"wasm_binary_missing:{plugin_name}:{wasm_path}")

    expected_sha = PINNED_SHA256[plugin_name]
    st = wasm_path.stat()
    cache_key = (str(wasm_path), st.st_mtime_ns, st.st_size, expected_sha)
    wasm_bytes = _VERIFIED_WASM_CACHE.get(cache_key)
    if wasm_bytes is None:
        wasm_bytes = wasm_path.read_bytes()
        actual_sha = module_sha256(wasm_bytes)
        if actual_sha != expected_sha:
            raise WasmPluginError(
                f"wasm_sha256_mismatch:{plugin_name}:expected={expected_sha}:actual={actual_sha}"
            )
        _VERIFIED_WASM_CACHE[cache_key] = wasm_bytes

    exec_res = run_wasm_plugin(
        wasm_bytes,
        payload,
        fuel_limit=DEFAULT_INDUSTRIAL_FUEL_LIMIT,
        max_memory_bytes=DEFAULT_INDUSTRIAL_MAX_MEMORY_BYTES,
        allowed_sha256={expected_sha},
    )

    output = exec_res.output
    if not isinstance(output, dict):
        raise WasmPluginInputError("Plugin returned non-object JSON output")
    if not output.get("ok", False):
        raise WasmPluginInputError(str(output.get("error") or "invalid_plugin_input"))

    return {
        "plugin": plugin_name,
        "ok": True,
        "result": output,
        "fuel_consumed": exec_res.fuel_consumed,
        "elapsed_ms": exec_res.duration_ms,
        "plugin_sha256": exec_res.module_sha256,
    }
