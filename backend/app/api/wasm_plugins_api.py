"""REST API for built-in deterministic industrial Rust->WASM calculators."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth.jwt import get_current_user
from app.domain.industrial_wasm_pack import (
    UnknownWasmPluginError,
    WasmPluginInputError,
    list_industrial_plugins,
    run_industrial_plugin,
)
from app.domain.wasm_plugins import WasmPluginError

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("")
async def get_wasm_plugins() -> dict[str, Any]:
    """List all built-in industrial WASM calculators with SHA-256 digests and input schemas."""
    plugins = list_industrial_plugins()
    return {"plugins": plugins, "total": len(plugins)}


@router.post("/run")
async def execute_industrial_wasm_plugin(
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Run a pinned industrial WASM calculator inside the air-gapped `wasmi` sandbox.

    Supports both ``{"plugin": "<name>", "input": {...}}`` and flat capability-style
    bodies ``{"plugin": "<name>", ...fields...}``.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")

    plugin = body.get("plugin")
    if not isinstance(plugin, str) or not plugin.strip():
        raise HTTPException(status_code=422, detail="Field 'plugin' is required")

    raw_input = body.get("input")
    if raw_input is not None:
        if not isinstance(raw_input, dict):
            raise HTTPException(status_code=422, detail="Field 'input' must be an object")
        plugin_input = dict(raw_input)
    else:
        plugin_input = {k: v for k, v in body.items() if k not in {"plugin", "input"}}

    try:
        return run_industrial_plugin(plugin.strip(), plugin_input)
    except (UnknownWasmPluginError, WasmPluginInputError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WasmPluginError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
