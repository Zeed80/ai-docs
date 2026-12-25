"""High-level entry point running the CAD digitization agent on a prepared drawing image."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
from PIL import Image

from app.ai.agent_config import (
    get_builtin_agent_config,
    thinking_enabled_for,
    thinking_level_for,
)
from app.ai.cad_agent.arbiter import ArbiterVerdict
from app.ai.cad_agent.build_tools import ensure_runtime_build
from app.ai.cad_agent.loop import run_cad_agent_loop
from app.ai.cad_agent.tools import CadToolRegistry, build_default_core_registry
from app.ai.cad_agent.trace import CadAgentTracer
from app.ai.cad_agent.workspace import CadAgentWorkspace, ViewEntry


@dataclass
class CadAgentBuildOutcome:
    """Outcome compatible with ``cad_digitize_bench.py`` and ``cad_trace.py``."""

    ok: bool
    refused: bool
    degraded: bool
    build_status: str
    reason: str = ""
    review_reasons: list[str] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    sheet_kind: str = "detail"
    candidate: Any = None
    artifacts: Any = None
    kernel_report: dict[str, Any] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    label_registry: list[dict[str, Any]] = field(default_factory=list)
    regions: list[dict[str, Any]] = field(default_factory=list)
    code: str = ""
    engine: str = "cad_api"
    turns: int = 0
    agent_trace: list[dict[str, Any]] = field(default_factory=list)
    methods_read: list[str] = field(default_factory=list)
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    operator_questions: list[dict[str, Any]] = field(default_factory=list)
    verdict: ArbiterVerdict | None = None
    workspace: CadAgentWorkspace | None = None


def _gray_to_png_bytes(gray: np.ndarray | bytes) -> tuple[bytes, int, int]:
    if isinstance(gray, (bytes, bytearray)):
        img = Image.open(io.BytesIO(gray)).convert("RGB")
        return bytes(gray), img.width, img.height
    arr = np.asarray(gray)
    if arr.ndim == 2:
        img = Image.fromarray(arr, mode="L").convert("RGB")
    else:
        img = Image.fromarray(arr).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), img.width, img.height


def seed_workspace_from_reading(
    ws: CadAgentWorkspace,
    precomputed_reading: Any | None,
) -> None:
    """Seed workspace passport, label registry, and initial views from Stage 1 cache."""
    if precomputed_reading is None:
        return
    from app.ai.cad_views.labels import parse_label

    passport = getattr(precomputed_reading, "passport", None)
    if isinstance(passport, dict) and passport:
        ws.seed_passport = dict(passport)

    raw_reg = getattr(precomputed_reading, "label_registry", None)
    reg_items = raw_reg.to_dict() if hasattr(raw_reg, "to_dict") else list(raw_reg or [])
    if reg_items:
        ws.label_registry = [dict(item) for item in reg_items if isinstance(item, dict)]
    else:
        extracted = list(getattr(precomputed_reading, "extracted_labels", []) or [])
        for idx, text in enumerate(extracted, start=1):
            t = str(text or "").strip()
            if not t:
                continue
            parsed = parse_label(t)
            ws.label_registry.append(
                {
                    "id": f"seed_{idx}",
                    "text": t,
                    "kind": parsed.kind,
                    "value": parsed.value,
                    "origin": "label",
                    "view_id": None,
                    "bbox_px": None,
                }
            )

    regions = list(getattr(precomputed_reading, "regions", []) or [])
    for idx, reg in enumerate(regions, start=1):
        if not isinstance(reg, dict):
            continue
        bbox = reg.get("bbox_px") or reg.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            ws.view_registry.append(
                ViewEntry(
                    view_id=str(reg.get("id") or f"v{idx}"),
                    bbox_px=[float(v) for v in bbox[:4]],
                    role=str(reg.get("role") or "unknown"),
                    has_hatch=bool(reg.get("has_hatch", False)),
                    label=str(reg.get("label") or ""),
                )
            )


async def run_cad_agent_pipeline(
    gray: np.ndarray | bytes,
    *,
    router: Any,
    budget_s: float | None = None,
    max_steps: int | None = None,
    precomputed_reading: Any | None = None,
    digitization_type: str | None = None,
    enable_visual_audit: bool = True,
    generation_id: str = "cad_agent_run",
    mode: Literal["3d", "2d"] = "3d",
    tool_protocol: Literal["native", "json"] | None = None,
    thinking: bool | None = None,
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None,
    registry: CadToolRegistry | None = None,
    tracer: CadAgentTracer | None = None,
    workspace: CadAgentWorkspace | None = None,
    on_checkpoint: Any | None = None,
    is_cancelled: Any | None = None,
) -> CadAgentBuildOutcome:
    """Run the full agentic CAD digitization loop and return a benchmark/product outcome."""
    _ = enable_visual_audit  # agent invokes verify.* / build.render autonomously
    png_bytes, w, h = _gray_to_png_bytes(gray)

    cfg = get_builtin_agent_config()
    eff_max_steps = int(max_steps if max_steps is not None else cfg.cad_agent_max_steps)
    eff_budget_s = float(budget_s if budget_s is not None else cfg.cad_agent_budget_s)
    eff_protocol: Literal["native", "json"] = tool_protocol or (
        "json" if cfg.cad_agent_tool_protocol == "json" else "native"
    )
    eff_thinking = thinking_enabled_for(cfg, "cad_agent") if thinking is None else thinking
    eff_level = thinking_level_for(cfg, "cad_agent") if thinking_level is None else thinking_level

    ws = workspace or CadAgentWorkspace(
        generation_id=generation_id,
        mode=mode,
        sheet_width_px=w,
        sheet_height_px=h,
        digitization_type=digitization_type,
        prepared_png=png_bytes,
    )
    if ws.prepared_png is None:
        ws.prepared_png = png_bytes
    if ws.sheet_width_px <= 0:
        ws.sheet_width_px = w
    if ws.sheet_height_px <= 0:
        ws.sheet_height_px = h
    if not ws.step_history and precomputed_reading is not None:
        seed_workspace_from_reading(ws, precomputed_reading)

    reg = registry or build_default_core_registry(router=router)
    run_res = await run_cad_agent_loop(
        ws,
        router=router,
        registry=reg,
        tracer=tracer,
        tool_protocol=eff_protocol,
        max_steps=eff_max_steps,
        budget_s=eff_budget_s,
        max_images=int(cfg.cad_agent_max_images),
        compact_every=int(cfg.cad_agent_compact_every),
        thinking=eff_thinking,
        thinking_level=eff_level,
        on_checkpoint=on_checkpoint,
        is_cancelled=is_cancelled,
    )

    verdict = run_res.verdict
    term = ws.terminal_action or {}
    refused = verdict.build_status == "refused"
    sheet_kind = "detail"
    if refused:
        code_ref = str(term.get("code") or "").upper()
        if code_ref == "ASSEMBLY":
            sheet_kind = "assembly"
        elif code_ref == "SCHEME":
            sheet_kind = "scheme"
        elif code_ref == "UNDERDETERMINED_SINGLE_VIEW":
            sheet_kind = "underdetermined"
        else:
            sheet_kind = "unreadable"

    candidate = None
    artifacts = None
    kernel_report: dict[str, Any] = {}
    build_code = ""
    build_engine = ws.active_engine

    if verdict.selected_build_id:
        rec, rt, _err = await ensure_runtime_build(ws, verdict.selected_build_id)
        if rec is not None:
            build_code = rec.code
            build_engine = rec.engine if rec.engine in ("cad_api", "cad_native") else "cad_api"
        if rt is not None:
            candidate = rt.get("candidate")
            artifacts = rt.get("artifacts")
            kernel_report = dict(rt.get("kernel_report") or {})

    ok = (
        not refused
        and verdict.build_status
        in ("built_verified", "preview_review_required", "built_unverified")
        and candidate is not None
        and artifacts is not None
    )
    labels = [
        str(e.get("text") or "").strip()
        for e in ws.label_registry
        if isinstance(e, dict) and str(e.get("text") or "").strip()
    ]
    regions = [v.to_dict() for v in ws.view_registry]

    return CadAgentBuildOutcome(
        ok=ok,
        refused=refused,
        degraded=verdict.degraded,
        build_status=verdict.build_status,
        reason=verdict.summary_ru,
        review_reasons=list(verdict.review_reasons),
        blockers=list(verdict.blockers),
        sheet_kind=sheet_kind,
        candidate=candidate,
        artifacts=artifacts,
        kernel_report=kernel_report,
        labels=labels,
        label_registry=list(ws.label_registry),
        regions=regions,
        code=build_code,
        engine=build_engine,
        turns=run_res.total_steps,
        agent_trace=list(run_res.trace),
        methods_read=list(ws.methods_read),
        assumptions=list(ws.assumptions),
        operator_questions=list(ws.operator_questions),
        verdict=verdict,
        workspace=ws,
    )
