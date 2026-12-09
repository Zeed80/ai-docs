"""Deterministic air-gapped WebAssembly industrial plugin runner (Package R3b).

Executes `.wasm` plugins (CNC postprocessors, tolerance/cutting-speed calculators,
custom supplier price parsers) via the Rust `wasmi` sandbox inside `aidocs_fastcore`
with strict CPU fuel metering, linear memory caps, optional SHA-256 allowlist
enforcement, and zero WASI filesystem/network syscalls.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

DEFAULT_FUEL_LIMIT = 50_000_000
MAX_FUEL_LIMIT = 500_000_000
DEFAULT_MAX_MEMORY_BYTES = 16 * 1024 * 1024
MAX_MEMORY_BYTES = 64 * 1024 * 1024


class WasmPluginError(RuntimeError):
    """Raised when a WASM plugin fails verification or traps in the sandbox."""


@dataclass(frozen=True)
class WasmPluginResult:
    output: Any
    fuel_consumed: int
    duration_ms: float
    module_sha256: str


def module_sha256(wasm_bytes: bytes) -> str:
    return hashlib.sha256(wasm_bytes).hexdigest()


def compile_wat(wat_source: str) -> bytes:
    """Compile WebAssembly Text Format (`.wat`) to binary `.wasm` bytes."""
    import aidocs_fastcore

    try:
        return bytes(aidocs_fastcore.compile_wat_to_wasm(wat_source))
    except ValueError as exc:
        raise WasmPluginError(str(exc)) from exc


def run_wasm_plugin(
    wasm_bytes: bytes,
    payload: Any,
    *,
    fuel_limit: int = DEFAULT_FUEL_LIMIT,
    max_memory_bytes: int = DEFAULT_MAX_MEMORY_BYTES,
    allowed_sha256: set[str] | frozenset[str] | None = None,
) -> WasmPluginResult:
    """Verify and execute a `.wasm` plugin inside the air-gapped `wasmi` host."""
    import aidocs_fastcore

    digest = module_sha256(wasm_bytes)
    if allowed_sha256 is not None and digest not in allowed_sha256:
        raise WasmPluginError(f"wasm_module_not_allowlisted:{digest}")

    capped_fuel = max(1, min(int(fuel_limit), MAX_FUEL_LIMIT))
    capped_mem = max(65536, min(int(max_memory_bytes), MAX_MEMORY_BYTES))
    input_json = json.dumps(payload, ensure_ascii=False)

    t0 = time.perf_counter()
    try:
        raw = aidocs_fastcore.execute_wasm_plugin(
            wasm_bytes,
            input_json,
            capped_fuel,
            capped_mem,
        )
    except RuntimeError as exc:
        raise WasmPluginError(str(exc)) from exc
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    parsed = json.loads(raw)
    return WasmPluginResult(
        output=parsed.get("output"),
        fuel_consumed=int(parsed.get("fuel_consumed", 0)),
        duration_ms=elapsed_ms,
        module_sha256=digest,
    )
