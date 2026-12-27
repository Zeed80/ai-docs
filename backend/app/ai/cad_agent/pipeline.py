"""High-level entry point running the CAD digitization agent on a prepared drawing image."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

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
        max_output_tokens=int(cfg.cad_agent_max_output_tokens),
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


@dataclass
class CadAgent2dOutcome:
    """Outcome of the P8 2D ESKD redraw agent (`cad_agent_2d`)."""

    ok: bool
    refused: bool
    degraded: bool
    build_status: str
    reason: str
    ir: Any
    guard: Any = None
    review_reasons: list[str] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    turns: int = 0
    agent_trace: list[dict[str, Any]] = field(default_factory=list)
    methods_read: list[str] = field(default_factory=list)
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    operator_questions: list[dict[str, Any]] = field(default_factory=list)
    verdict: ArbiterVerdict | None = None
    workspace: CadAgentWorkspace | None = None
    blueprint: dict[str, Any] = field(default_factory=dict)
    vlm_texts: int = 0

    def summary_dict(self) -> dict[str, Any]:
        g = self.guard
        return {
            "method": "cad_agent_2d",
            "ok": self.ok,
            "build_status": self.build_status,
            "reason": self.reason,
            "entities_total": len(getattr(self.ir, "entities", []) or []),
            "recall_4px": round(float(getattr(g, "recall_4px", 0.0)), 4) if g else 0.0,
            "precision_4px": round(float(getattr(g, "precision_4px", 0.0)), 4) if g else 0.0,
            "drift_med_px": round(float(getattr(g, "drift_med_px", 0.0)), 2) if g else 0.0,
            "turns": self.turns,
            "methods_read": list(self.methods_read),
            "vlm_texts": self.vlm_texts,
            "engineer_blueprint": dict(self.blueprint),
        }


async def run_cad_agent_2d_pipeline(
    content: bytes,
    *,
    raw_svg_bytes: bytes | None,
    router: Any,
    budget_s: float | None = None,
    max_steps: int | None = None,
    generation_id: str = "cad_agent_2d_run",
    digitization_type: str | None = None,
    tool_protocol: Literal["native", "json"] | None = None,
    thinking: bool | None = None,
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None,
    registry: CadToolRegistry | None = None,
    tracer: CadAgentTracer | None = None,
    workspace: CadAgentWorkspace | None = None,
    precomputed_reading: Any | None = None,
    on_checkpoint: Any | None = None,
    is_cancelled: Any | None = None,
) -> CadAgent2dOutcome:
    """Run the P8 2D ESKD redraw agent over Unlimited-SVG candidates (zero GPU thrashing)."""
    import cv2

    from app.ai.cad_agent.ir_2d_tools import ensure_working_ir
    from app.ai.cad_agent.perception import detect_sheet_views, resolve_sheet_px_per_mm
    from app.ai.cad_agent.tools import build_default_2d_registry
    from app.ai.cad_flat.engineer_constructor import (
        SheetBlueprint,
        cleanse_and_populate_title_block,
        read_sheet_blueprint,
        recover_missed_zones_and_labels,
    )
    from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster
    from app.ai.cad_flat.layer_separation import detect_raster_text_regions
    from app.ai.cad_flat.pipeline import _clean_sheet_for_svg
    from app.ai.cad_flat.raster_guard import apply_raster_guard
    from app.ai.cad_flat.svg_to_ir import svg_to_cad_ir
    from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
    from app.ai.cad_ir.schema import TextEntity
    from app.ai.cad_ir.svg_render import render_ir_to_svg
    from app.ai.cad_views.labels import parse_label

    dec = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    h, w = (int(dec.shape[0]), int(dec.shape[1])) if dec is not None else (1000, 1400)
    cleaned = (_clean_sheet_for_svg(dec) if dec is not None else content) or content

    cfg = get_builtin_agent_config()
    eff_max_steps = int(
        max_steps if max_steps is not None else min(int(cfg.cad_agent_max_steps), 60)
    )
    eff_budget_s = float(
        budget_s if budget_s is not None else min(float(cfg.cad_agent_budget_s or 1800), 1800.0)
    )
    eff_protocol: Literal["native", "json"] = tool_protocol or (
        "json" if cfg.cad_agent_tool_protocol == "json" else "native"
    )
    eff_thinking = thinking_enabled_for(cfg, "cad_agent") if thinking is None else thinking
    eff_level = thinking_level_for(cfg, "cad_agent") if thinking_level is None else thinking_level

    ws = workspace or CadAgentWorkspace(
        generation_id=generation_id,
        mode="2d",
        sheet_width_px=w,
        sheet_height_px=h,
        digitization_type=digitization_type,
        prepared_png=content,
        cleaned_sheet_png=cleaned,
    )
    ws.mode = "2d"
    if ws.prepared_png is None:
        ws.prepared_png = content
    if ws.cleaned_sheet_png is None:
        ws.cleaned_sheet_png = cleaned

    blueprint = SheetBlueprint()
    vlm_texts = 0
    if not ws.step_history and ws.working_ir is None and ws.working_ir_json is None:
        if raw_svg_bytes:
            cand_ir = svg_to_cad_ir(
                raw_svg_bytes,
                image_width=w,
                image_height=h,
                generation_id=generation_id,
            )
            existing_texts = [e for e in cand_ir.entities if isinstance(e, TextEntity)]
            raster_texts = detect_raster_text_regions(cleaned, existing_texts)
            if raster_texts:
                cand_ir.entities.extend(raster_texts)
            try:
                blueprint = await read_sheet_blueprint(cleaned)
                vlm_texts = await refine_flat_texts_with_vlm(cand_ir, cleaned)
            except Exception as exc:  # noqa: BLE001 — degrade cleanly in offline/mock tests
                logger.warning("cad_agent_2d: blueprint/vlm text refine failed: %s", exc)
            try:
                refine_geometry_against_raster(
                    cand_ir,
                    cleaned,
                    sheet_class=blueprint.sheet_class,
                    run_coordinator=False,
                )
                cleanse_and_populate_title_block(cand_ir, blueprint)
                await recover_missed_zones_and_labels(cand_ir, cleaned, blueprint)
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_agent_2d: geometry refine / recovery failed: %s", exc)
            ws.candidate_ir = cand_ir
            ws.working_ir = cand_ir.model_copy(deep=True)
            ws.seed_passport = blueprint.as_dict()
        else:
            ensure_working_ir(ws)
            ws.candidate_ir = ws.working_ir.model_copy(deep=True)

        # R1.4: Populate independent_label_registry from Stage 1 reading (NEVER from cand_ir)
        if not ws.independent_label_registry:
            indep_entries: list[dict[str, Any]] = []
            seen_indep: set[str] = set()
            idx_indep = 0

            def _add_indep(raw_text: str, *, bbox_px: Any = None, view_id: Any = None) -> None:
                nonlocal idx_indep
                t = str(raw_text or "").strip()
                if not t:
                    return
                tl = t.lower()
                if tl in seen_indep:
                    return
                seen_indep.add(tl)
                idx_indep += 1
                parsed = parse_label(t)
                indep_entries.append(
                    {
                        "id": f"L{idx_indep}",
                        "text": t,
                        "kind": parsed.kind,
                        "value": parsed.value,
                        "origin": "label",
                        "view_id": view_id,
                        "bbox_px": bbox_px
                        if (isinstance(bbox_px, list) and len(bbox_px) == 4)
                        else None,
                    }
                )

            reading = precomputed_reading
            if reading is None:
                try:
                    from app.ai.cad_views.reader import read_drawing_sheet

                    reading = await read_drawing_sheet(cleaned)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cad_agent_2d: Stage 1 read_drawing_sheet failed: %s", exc)
                    reading = None

            if reading is not None:
                raw_reg = getattr(reading, "label_registry", None)
                if raw_reg is not None:
                    reg_items = (
                        raw_reg.to_dicts()
                        if hasattr(raw_reg, "to_dicts")
                        else (list(raw_reg) if isinstance(raw_reg, list) else [])
                    )
                    for item in reg_items:
                        if isinstance(item, dict) and str(item.get("text") or "").strip():
                            _add_indep(
                                str(item.get("text")),
                                bbox_px=item.get("bbox_px"),
                                view_id=item.get("view_id"),
                            )
                for lbl in list(getattr(reading, "labels", []) or []):
                    _add_indep(str(lbl))

            for crit in blueprint.critical_labels or []:
                _add_indep(str(crit))

            ws.independent_label_registry = indep_entries
            if not ws.label_registry and indep_entries:
                ws.label_registry = [dict(e) for e in indep_entries]

        # R1.4: Compute independent sheet scale (px/mm) from views + independent labels
        if ws.sheet_px_per_mm is None and dec is not None:
            try:
                gray = cv2.cvtColor(dec, cv2.COLOR_BGR2GRAY)
                if not ws.view_registry:
                    ws.view_registry = detect_sheet_views(gray)
                resolve_sheet_px_per_mm(ws, gray)
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_agent_2d: independent scale resolution failed: %s", exc)

    reg = registry or build_default_2d_registry(router=router)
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
        max_output_tokens=int(cfg.cad_agent_max_output_tokens),
        on_checkpoint=on_checkpoint,
        is_cancelled=is_cancelled,
    )

    final_ir = ensure_working_ir(ws)
    guard = None
    try:
        guard = apply_raster_guard(final_ir, cleaned, render_ir_to_svg(final_ir))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_2d: final apply_raster_guard failed: %s", exc)

    verdict = run_res.verdict
    refused = verdict.build_status == "refused"
    ok = not refused and len(final_ir.entities) > 0
    return CadAgent2dOutcome(
        ok=ok,
        refused=refused,
        degraded=verdict.degraded,
        build_status=verdict.build_status,
        reason=verdict.summary_ru,
        ir=final_ir,
        guard=guard,
        review_reasons=list(verdict.review_reasons),
        blockers=list(verdict.blockers),
        turns=run_res.total_steps,
        agent_trace=list(run_res.trace),
        methods_read=list(ws.methods_read),
        assumptions=list(ws.assumptions),
        operator_questions=list(ws.operator_questions),
        verdict=verdict,
        workspace=ws,
        blueprint=blueprint.as_dict(),
        vlm_texts=vlm_texts,
    )
