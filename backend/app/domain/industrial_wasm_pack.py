"""Built-in and custom industrial Rust->WASM calculators executed inside the air-gapped `wasmi` sandbox."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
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
MAX_CUSTOM_WASM_BYTES = 4 * 1024 * 1024
CUSTOM_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
CUSTOM_PLUGIN_CATEGORIES = frozenset({"cnc_postprocessor", "calculator", "price_parser", "custom"})
WASM_MAGIC_HEADER = b"\x00asm\x01\x00\x00\x00"
_VERIFIED_WASM_CACHE: dict[tuple[str, int, int, str], bytes] = {}

PINNED_SHA256: dict[str, str] = {
    "gost_tolerance_fit": "a7b91a32ad920719f1d016514a18adeaa7bb11cb56964f21d7028afdb5ee12ef",
    "cutting_regimes": "0c5dfbb1975ad4489e6791360bb91ccae0a288d928e07bcfa20a6c74c6ee71c6",
    "cnc_gcode_linter": "ffa02fbc7196b1dd13a43aed8312d64c637777b1f6ac363f99979b5c7553fc35",
    "metal_blank_mass": "2a554bc83d51e2003ef6e91debb7c9670a7d0acc9d9e7cac85e531eb482349e7",
    "cnc_postprocessor": "5698034f06e910304c0d5d1e63636d9272d5aada8f03798eb641360013a82b4f",
}

INDUSTRIAL_PLUGINS: dict[str, dict[str, Any]] = {
    "gost_tolerance_fit": {
        "name": "gost_tolerance_fit",
        "category": "calculator",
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
        "category": "calculator",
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
        "category": "cnc_verifier",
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
        "category": "calculator",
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
    "cnc_postprocessor": {
        "name": "cnc_postprocessor",
        "category": "cnc_postprocessor",
        "title": "Постпроцессор ЧПУ (Fanuc / Siemens / Heidenhain / Балт-Систем)",
        "description": (
            "Детерминированная генерация управляющей программы ЧПУ из операций сверления, "
            "контурного фрезерования и торцевания под стойки Fanuc 0i-MF/31i, Sinumerik 840D, "
            "Heidenhain TNC 640 и Балт-Систем NC-210."
        ),
        "standard": "ISO 6983 / ГОСТ 20999 / диалекты стоек ЧПУ",
        "input_schema": {
            "type": "object",
            "properties": {
                "controller": {
                    "type": "string",
                    "enum": ["fanuc", "siemens_840d", "heidenhain_tnc", "baltsystem_nc210"],
                },
                "program_name": {"type": "string", "default": "0001"},
                "part_name": {"type": "string", "description": "Наименование / обозначение детали"},
                "work_offset": {"type": "string", "default": "G54"},
                "safe_z_mm": {"type": "number", "default": 25.0, "exclusiveMinimum": 0},
                "coolant": {"type": "boolean", "default": True},
                "operations": {
                    "type": "array",
                    "description": "Список операций (drilling | contour | facing)",
                },
            },
            "required": ["controller", "operations"],
        },
        "example_input": {
            "controller": "fanuc",
            "program_name": "1042",
            "part_name": "FLANGE_DN50",
            "work_offset": "G54",
            "safe_z_mm": 25.0,
            "coolant": True,
            "operations": [
                {
                    "kind": "facing",
                    "tool_number": 1,
                    "spindle_rpm": 2800,
                    "feed_mm_min": 600,
                    "depth_mm": 1.5,
                    "x0": 0.0,
                    "y0": 0.0,
                    "x1": 80.0,
                    "y1": 60.0,
                    "stepover_mm": 20.0,
                },
                {
                    "kind": "drilling",
                    "tool_number": 2,
                    "spindle_rpm": 1800,
                    "feed_mm_min": 180,
                    "depth_mm": 14.0,
                    "peck_mm": 4.0,
                    "retract_mm": 2.0,
                    "holes": [
                        {"x": 20.0, "y": 20.0},
                        {"x": 60.0, "y": 20.0},
                        {"x": 60.0, "y": 40.0},
                        {"x": 20.0, "y": 40.0},
                    ],
                },
            ],
        },
    },
}


class UnknownWasmPluginError(WasmPluginError, ValueError):
    """Raised when the requested WASM plugin name is unknown."""


class WasmPluginInputError(WasmPluginError, ValueError):
    """Raised when input payload or plugin metadata fails validation."""


def custom_wasm_plugins_dir() -> Path:
    """Return shared directory for custom uploaded `.wasm` modules and `registry.json`."""
    override = os.environ.get("WASM_CUSTOM_PLUGINS_DIR", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "data" / "wasm_plugins"


def _custom_registry_path() -> Path:
    return custom_wasm_plugins_dir() / "registry.json"


def _load_custom_registry() -> dict[str, dict[str, Any]]:
    reg_path = _custom_registry_path()
    if not reg_path.is_file():
        return {}
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    plugins = raw.get("plugins")
    if not isinstance(plugins, dict):
        return {}
    return {
        str(k): dict(v) for k, v in plugins.items() if isinstance(k, str) and isinstance(v, dict)
    }


def _save_custom_registry(plugins: dict[str, dict[str, Any]]) -> None:
    base_dir = custom_wasm_plugins_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    reg_path = base_dir / "registry.json"
    tmp_path = base_dir / f"registry.json.tmp.{os.getpid()}"
    payload = {
        "schema_version": 1,
        "updated_at": datetime.now(UTC).isoformat(),
        "plugins": plugins,
    }
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, reg_path)


def validate_custom_wasm_module(
    wasm_bytes: bytes,
    example_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify `.wasm` header, size cap, zero-WASI ABI, and dry-run execution in `wasmi`."""
    if not isinstance(wasm_bytes, (bytes, bytearray)) or len(wasm_bytes) < 8:
        raise WasmPluginInputError("WASM binary is empty or truncated (min 8 bytes)")
    raw = bytes(wasm_bytes)
    if len(raw) > MAX_CUSTOM_WASM_BYTES:
        raise WasmPluginInputError(
            f"WASM binary exceeds {MAX_CUSTOM_WASM_BYTES // (1024 * 1024)} MiB limit"
        )
    if not raw.startswith(WASM_MAGIC_HEADER):
        raise WasmPluginInputError("Invalid WebAssembly binary header (expected \\0asm v1)")

    probe_input: dict[str, Any] = {} if example_input is None else example_input
    if not isinstance(probe_input, dict):
        raise WasmPluginInputError("example_input must be a JSON object")

    digest = module_sha256(raw)
    exec_res = run_wasm_plugin(
        raw,
        probe_input,
        fuel_limit=DEFAULT_INDUSTRIAL_FUEL_LIMIT,
        max_memory_bytes=DEFAULT_INDUSTRIAL_MAX_MEMORY_BYTES,
        allowed_sha256={digest},
    )
    if not isinstance(exec_res.output, dict):
        raise WasmPluginInputError("WASM plugin dry-run returned non-object JSON output")

    return {
        "valid": True,
        "sha256": digest,
        "size_bytes": len(raw),
        "dry_run_output": exec_res.output,
        "fuel_consumed": exec_res.fuel_consumed,
        "duration_ms": exec_res.duration_ms,
    }


def register_custom_industrial_plugin(
    *,
    name: str,
    title: str,
    description: str,
    wasm_bytes: bytes,
    category: str = "custom",
    standard: str = "",
    input_schema: dict[str, Any] | None = None,
    example_input: dict[str, Any] | None = None,
    created_by: str = "",
) -> dict[str, Any]:
    """Validate, SHA-256-pin, and persist a custom `.wasm` plugin in shared `/app/data/wasm_plugins`."""
    clean_name = (name or "").strip().lower()
    if not CUSTOM_PLUGIN_NAME_RE.match(clean_name):
        raise WasmPluginInputError(
            "Plugin name must match ^[a-z][a-z0-9_]{2,63}$ (lowercase Latin, digits, underscores)"
        )
    if clean_name in INDUSTRIAL_PLUGINS:
        raise WasmPluginInputError(f"Cannot override built-in plugin '{clean_name}'")

    clean_title = (title or "").strip()
    if not clean_title:
        raise WasmPluginInputError("Plugin title is required")

    clean_category = (category or "custom").strip().lower()
    if clean_category not in CUSTOM_PLUGIN_CATEGORIES:
        raise WasmPluginInputError(
            f"Unsupported category '{clean_category}'. Allowed: {sorted(CUSTOM_PLUGIN_CATEGORIES)}"
        )

    schema_obj = (
        input_schema if isinstance(input_schema, dict) else {"type": "object", "properties": {}}
    )
    example_obj = example_input if isinstance(example_input, dict) else {}

    validation = validate_custom_wasm_module(wasm_bytes, example_obj)
    digest = validation["sha256"]

    base_dir = custom_wasm_plugins_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    wasm_path = base_dir / f"{digest}.wasm"
    if not wasm_path.is_file():
        tmp_wasm = base_dir / f"{digest}.wasm.tmp.{os.getpid()}"
        tmp_wasm.write_bytes(bytes(wasm_bytes))
        os.replace(tmp_wasm, wasm_path)

    registry = _load_custom_registry()
    previous = registry.get(clean_name)
    now_iso = datetime.now(UTC).isoformat()
    entry = {
        "name": clean_name,
        "source": "custom",
        "category": clean_category,
        "title": clean_title,
        "description": (description or "").strip(),
        "standard": (standard or "Пользовательский WASM-модуль").strip(),
        "input_schema": schema_obj,
        "example_input": example_obj,
        "pinned_sha256": digest,
        "size_bytes": len(wasm_bytes),
        "created_at": now_iso,
        "created_by": (created_by or "").strip(),
    }
    registry[clean_name] = entry
    _save_custom_registry(registry)

    # Remove replaced unreferenced .wasm blob if name was updated with a new binary
    if previous:
        old_sha = str(previous.get("pinned_sha256") or "")
        if old_sha and old_sha != digest:
            still_used = any(
                str(item.get("pinned_sha256") or "") == old_sha for item in registry.values()
            )
            if not still_used:
                old_file = base_dir / f"{old_sha}.wasm"
                if old_file.is_file():
                    old_file.unlink(missing_ok=True)

    return {
        **entry,
        "sha256": digest,
        "available": True,
        "dry_run_output": validation["dry_run_output"],
        "fuel_consumed": validation["fuel_consumed"],
        "duration_ms": validation["duration_ms"],
    }


def delete_custom_industrial_plugin(plugin_name: str) -> bool:
    """Delete a custom `.wasm` plugin from the registry and prune its unreferenced blob."""
    clean_name = (plugin_name or "").strip().lower()
    if clean_name in INDUSTRIAL_PLUGINS:
        raise WasmPluginInputError(f"Cannot delete built-in plugin '{clean_name}'")
    registry = _load_custom_registry()
    removed = registry.pop(clean_name, None)
    if removed is None:
        return False
    _save_custom_registry(registry)

    old_sha = str(removed.get("pinned_sha256") or "")
    if old_sha:
        still_used = any(
            str(item.get("pinned_sha256") or "") == old_sha for item in registry.values()
        )
        if not still_used:
            blob_path = custom_wasm_plugins_dir() / f"{old_sha}.wasm"
            if blob_path.is_file():
                blob_path.unlink(missing_ok=True)
    return True


def list_industrial_plugins() -> list[dict[str, Any]]:
    """Return metadata, pinned SHA-256 digests, and schemas for built-in and custom WASM plugins."""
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
                "source": "builtin",
                "sha256": actual_sha,
                "pinned_sha256": pinned,
                "size_bytes": size_bytes,
                "available": available,
            }
        )

    custom_reg = _load_custom_registry()
    base_dir = custom_wasm_plugins_dir()
    for name in sorted(custom_reg):
        if name in INDUSTRIAL_PLUGINS:
            continue
        meta = custom_reg[name]
        pinned = str(meta.get("pinned_sha256") or "")
        wasm_path = base_dir / f"{pinned}.wasm" if pinned else base_dir / "__missing__.wasm"
        if pinned and wasm_path.is_file():
            raw = wasm_path.read_bytes()
            actual_sha = module_sha256(raw)
            size_bytes = len(raw)
            available = actual_sha == pinned
        else:
            actual_sha = ""
            size_bytes = int(meta.get("size_bytes") or 0)
            available = False
        items.append(
            {
                **meta,
                "name": name,
                "source": "custom",
                "category": str(meta.get("category") or "custom"),
                "sha256": actual_sha,
                "pinned_sha256": pinned,
                "size_bytes": size_bytes,
                "available": available,
            }
        )
    return items


def run_industrial_plugin(plugin_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Verify pinned SHA-256 and execute a built-in or custom industrial WASM plugin in `wasmi`."""
    if not isinstance(payload, dict):
        raise WasmPluginInputError("Plugin input must be a JSON object")

    source: str
    if plugin_name in INDUSTRIAL_PLUGINS:
        source = "builtin"
        wasm_path = WASM_PACK_DIR / f"{plugin_name}.wasm"
        expected_sha = PINNED_SHA256[plugin_name]
    else:
        custom_reg = _load_custom_registry()
        meta = custom_reg.get(plugin_name)
        if meta is None:
            available = ", ".join(sorted([*INDUSTRIAL_PLUGINS.keys(), *custom_reg.keys()]))
            raise UnknownWasmPluginError(
                f"Unknown industrial WASM plugin '{plugin_name}'. Available: {available}"
            )
        source = "custom"
        expected_sha = str(meta.get("pinned_sha256") or "")
        if not expected_sha:
            raise WasmPluginError(f"wasm_sha256_missing:{plugin_name}")
        wasm_path = custom_wasm_plugins_dir() / f"{expected_sha}.wasm"

    if not wasm_path.is_file():
        raise WasmPluginError(f"wasm_binary_missing:{plugin_name}:{wasm_path}")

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
    if source == "builtin" and not output.get("ok", False):
        raise WasmPluginInputError(str(output.get("error") or "invalid_plugin_input"))
    if source == "custom" and output.get("ok") is False:
        raise WasmPluginInputError(str(output.get("error") or "invalid_plugin_input"))

    return {
        "plugin": plugin_name,
        "source": source,
        "ok": True,
        "result": output,
        "fuel_consumed": exec_res.fuel_consumed,
        "elapsed_ms": exec_res.duration_ms,
        "plugin_sha256": exec_res.module_sha256,
    }
