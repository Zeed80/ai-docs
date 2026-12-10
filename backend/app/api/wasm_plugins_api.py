"""REST API for built-in and custom deterministic industrial Rust->WASM calculators."""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth.jwt import get_current_user, require_role
from app.auth.models import UserInfo, UserRole
from app.domain.industrial_wasm_pack import (
    UnknownWasmPluginError,
    WasmPluginInputError,
    delete_custom_industrial_plugin,
    list_industrial_plugins,
    register_custom_industrial_plugin,
    run_industrial_plugin,
    validate_custom_wasm_module,
)
from app.domain.wasm_plugins import WasmPluginError

router = APIRouter(dependencies=[Depends(get_current_user)])


class ValidateWasmRequest(BaseModel):
    wasm_base64: str = Field(..., min_length=8)
    example_input: dict[str, Any] | None = None


class RegisterCustomWasmRequest(BaseModel):
    name: str = Field(..., min_length=3, max_length=64)
    title: str = Field(..., min_length=1, max_length=160)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="custom", max_length=32)
    standard: str = Field(default="", max_length=160)
    wasm_base64: str = Field(..., min_length=8)
    input_schema: dict[str, Any] | None = None
    example_input: dict[str, Any] | None = None


def _decode_wasm_base64(encoded: str) -> bytes:
    cleaned = encoded.strip()
    if "," in cleaned and cleaned.lower().startswith("data:"):
        cleaned = cleaned.split(",", 1)[1]
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid base64 WASM payload: {exc}") from exc


@router.get("")
async def get_wasm_plugins() -> dict[str, Any]:
    """List built-in and custom industrial WASM modules with SHA-256 digests and schemas."""
    plugins = list_industrial_plugins()
    builtin_count = sum(1 for p in plugins if p.get("source") == "builtin")
    custom_count = sum(1 for p in plugins if p.get("source") == "custom")
    return {
        "plugins": plugins,
        "total": len(plugins),
        "builtin_count": builtin_count,
        "custom_count": custom_count,
    }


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


@router.post("/validate")
async def validate_custom_wasm_plugin(
    req: ValidateWasmRequest,
    _admin: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict[str, Any]:
    """Dry-run validate a `.wasm` binary inside `wasmi` without persisting it."""
    wasm_bytes = _decode_wasm_base64(req.wasm_base64)
    try:
        return validate_custom_wasm_module(wasm_bytes, req.example_input)
    except (WasmPluginInputError, WasmPluginError) as exc:
        return {
            "valid": False,
            "error": str(exc),
            "size_bytes": len(wasm_bytes),
        }


@router.post("/custom")
async def create_custom_wasm_plugin(
    req: RegisterCustomWasmRequest,
    admin: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict[str, Any]:
    """Validate, SHA-256-pin, and register a custom `.wasm` plugin for UI and agent use."""
    wasm_bytes = _decode_wasm_base64(req.wasm_base64)
    try:
        plugin = register_custom_industrial_plugin(
            name=req.name,
            title=req.title,
            description=req.description,
            wasm_bytes=wasm_bytes,
            category=req.category,
            standard=req.standard,
            input_schema=req.input_schema,
            example_input=req.example_input,
            created_by=admin.email or admin.sub,
        )
    except WasmPluginInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WasmPluginError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "plugin": plugin}


@router.delete("/custom/{plugin_name}")
async def remove_custom_wasm_plugin(
    plugin_name: str,
    _admin: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict[str, Any]:
    """Delete a custom `.wasm` plugin and prune its unreferenced binary."""
    try:
        deleted = delete_custom_industrial_plugin(plugin_name)
    except WasmPluginInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Custom plugin '{plugin_name}' not found")
    return {"ok": True, "deleted": plugin_name}


@router.post("/{plugin_name}/run")
async def execute_named_wasm_plugin(
    plugin_name: str,
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """Convenience route: run a named industrial WASM plugin with input payload."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")
    raw_input = body.get("input")
    plugin_input = dict(raw_input) if isinstance(raw_input, dict) else dict(body)
    try:
        return run_industrial_plugin(plugin_name.strip(), plugin_input)
    except (UnknownWasmPluginError, WasmPluginInputError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WasmPluginError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
