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
    warnings: list[str] = field(default_factory=list)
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

    regions = list(
        getattr(precomputed_reading, "detected_regions", None)
        or getattr(precomputed_reading, "regions", None)
        or []
    )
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

    vec_mm_per_px = getattr(precomputed_reading, "vector_mm_per_px", None)
    if isinstance(vec_mm_per_px, (int, float)) and float(vec_mm_per_px) > 0:
        ws.is_vector_source = True
        ws.sheet_px_per_mm = round(1.0 / float(vec_mm_per_px), 5)
        merged_notes = str(getattr(precomputed_reading, "merged_notes", "") or "").strip()
        if merged_notes:
            ws.vector_context_notes = merged_notes[:6000]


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

    merged_build_warnings = list(
        dict.fromkeys([*(verdict.warnings or []), *(ws.run_warnings or [])])
    )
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
        warnings=merged_build_warnings,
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
    warnings: list[str] = field(default_factory=list)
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
            "warnings": list(self.warnings),
        }


def _rollback_vector_2d_degradation(
    ws: CadAgentWorkspace,
    final_ir: Any,
    cleaned: bytes,
    orig_recall: float,
    *,
    apply_raster_guard: Any,
    render_ir_to_svg: Any,
) -> tuple[Any, Any]:
    """Restore clean vector candidate_ir geometry while preserving safe new dimensions/title_block."""
    from app.ai.cad_ir.schema import DimensionEntity

    baseline = float(ws.baseline_overlay_recall or 0.0)
    rolled_ir = ws.candidate_ir.model_copy(deep=True)
    orig_tb = dict(getattr(getattr(rolled_ir, "sheet", None), "title_block", None) or {})
    final_tb = dict(getattr(getattr(final_ir, "sheet", None), "title_block", None) or {})
    if final_tb and final_tb != orig_tb and getattr(rolled_ir, "sheet", None) is not None:
        rolled_ir.sheet.title_block = final_tb
        try:
            tb_guard = apply_raster_guard(rolled_ir, cleaned, render_ir_to_svg(rolled_ir))
            if float(tb_guard.recall_4px) < baseline - 0.005:
                rolled_ir.sheet.title_block = orig_tb
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_agent_2d: rollback title_block check failed: %s", exc)
            ws.add_warning(f"rollback_title_block: {type(exc).__name__}: {str(exc)[:160]}")
            rolled_ir.sheet.title_block = orig_tb

    existing_ids = {e.id for e in rolled_ir.entities}
    for ent in getattr(final_ir, "entities", []) or []:
        if not isinstance(ent, DimensionEntity) or ent.id in existing_ids:
            continue
        if ent.refs and not all(rolled_ir.entity_by_id(r) is not None for r in ent.refs):
            continue
        rolled_ir.entities.append(ent.model_copy(deep=True))
        try:
            dim_guard = apply_raster_guard(rolled_ir, cleaned, render_ir_to_svg(rolled_ir))
            if float(dim_guard.recall_4px) < baseline - 0.005:
                rolled_ir.entities.pop()
            else:
                existing_ids.add(ent.id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_agent_2d: rollback dim check failed: %s", exc)
            ws.add_warning(f"rollback_dim: {type(exc).__name__}: {str(exc)[:160]}")
            rolled_ir.entities.pop()

    ws.working_ir = rolled_ir
    ws.working_ir_json = None
    guard = None
    try:
        guard = apply_raster_guard(rolled_ir, cleaned, render_ir_to_svg(rolled_ir))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_2d: rollback apply_raster_guard failed: %s", exc)
        ws.add_warning(f"rollback_raster_guard: {type(exc).__name__}: {str(exc)[:160]}")
    new_recall = round(float(guard.recall_4px), 4) if guard is not None else 0.0
    ws.add_warning(
        f"vector_source_rollback: recall_4px dropped {baseline:.4f} -> {orig_recall:.4f}; "
        f"restored candidate_ir (now {new_recall:.4f})"
    )
    return rolled_ir, guard


async def run_cad_agent_2d_pipeline(
    content: bytes,
    *,
    raw_svg_bytes: bytes | None = None,
    router: Any,
    seed_ir: Any | None = None,
    is_vector_source: bool = False,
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
    """Run the P8 2D ESKD redraw agent over Unlimited-SVG or clean vector IR seeds."""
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
    from app.ai.cad_ir.schema import DimensionEntity, TextEntity
    from app.ai.cad_ir.svg_render import render_ir_to_svg
    from app.ai.cad_views.labels import parse_label

    dec = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    h, w = (int(dec.shape[0]), int(dec.shape[1])) if dec is not None else (1000, 1400)
    cleaned = (_clean_sheet_for_svg(dec) if dec is not None else content) or content

    cfg = get_builtin_agent_config()
    eff_max_steps = int(max_steps if max_steps is not None else cfg.cad_agent_max_steps)
    eff_budget_s = float(budget_s if budget_s is not None else (cfg.cad_agent_budget_s or 7200.0))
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
    if is_vector_source:
        ws.is_vector_source = True
    if ws.prepared_png is None:
        ws.prepared_png = content
    if ws.cleaned_sheet_png is None:
        ws.cleaned_sheet_png = cleaned

    blueprint = SheetBlueprint()
    vlm_texts = 0
    if not ws.step_history and ws.working_ir is None and ws.working_ir_json is None:
        if seed_ir is not None:
            ws.is_vector_source = bool(is_vector_source or True)
            ws.candidate_ir = seed_ir.model_copy(deep=True)
            ws.working_ir = seed_ir.model_copy(deep=True)
            try:
                blueprint = await read_sheet_blueprint(cleaned)
            except Exception as exc:  # noqa: BLE001 — degrade cleanly in offline/mock tests
                logger.warning("cad_agent_2d: blueprint read failed on vector seed: %s", exc)
                ws.add_warning(f"read_sheet_blueprint: {type(exc).__name__}: {str(exc)[:160]}")
            ws.seed_passport = blueprint.as_dict()
        elif raw_svg_bytes:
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
                ws.add_warning(f"blueprint_text_refine: {type(exc).__name__}: {str(exc)[:160]}")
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
                ws.add_warning(f"geometry_refine_recovery: {type(exc).__name__}: {str(exc)[:160]}")
            ws.candidate_ir = cand_ir
            ws.working_ir = cand_ir.model_copy(deep=True)
            ws.seed_passport = blueprint.as_dict()
        else:
            ensure_working_ir(ws)
            ws.candidate_ir = ws.working_ir.model_copy(deep=True)

        if (
            ws.baseline_overlay_recall is None
            and ws.working_ir is not None
            and len(ws.working_ir.entities) > 0
        ):
            try:
                init_guard = apply_raster_guard(
                    ws.working_ir, cleaned, render_ir_to_svg(ws.working_ir)
                )
                init_r4 = round(float(init_guard.recall_4px), 4)
                ws.baseline_overlay_recall = init_r4
                ws.last_overlay_metrics = {
                    "recall_4px": init_r4,
                    "precision_4px": round(float(init_guard.precision_4px), 4),
                    "drift_med_px": round(float(init_guard.drift_med_px), 2),
                    "unresolved_regions": [],
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_agent_2d: baseline apply_raster_guard failed: %s", exc)
                ws.add_warning(f"baseline_raster_guard: {type(exc).__name__}: {str(exc)[:160]}")

        # R1.4: Populate independent_label_registry from Stage 1 reading (and vector seed texts)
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

            if ws.is_vector_source and seed_ir is not None:
                for ent in getattr(seed_ir, "entities", []) or []:
                    if isinstance(ent, TextEntity) and str(ent.text or "").strip():
                        sr = getattr(ent, "source_region", None)
                        ebbox = (
                            [float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1)]
                            if sr is not None
                            else [
                                float(ent.position.x) - 1.0,
                                float(ent.position.y) - 1.0,
                                float(ent.position.x) + 1.0,
                                float(ent.position.y) + 1.0,
                            ]
                        )
                        _add_indep(ent.text, bbox_px=ebbox)
                    elif isinstance(ent, DimensionEntity) and str(ent.text or "").strip():
                        cx = 0.5 * (float(ent.p1.x) + float(ent.p2.x))
                        cy = 0.5 * (float(ent.p1.y) + float(ent.p2.y))
                        _add_indep(
                            ent.text,
                            bbox_px=[cx - 1.0, cy - 1.0, cx + 1.0, cy + 1.0],
                        )

            reading = precomputed_reading
            if reading is None and router is not None and dec is not None:
                try:
                    from app.ai.cad_api_constructor.pipeline import read_drawing_sheet

                    gray_s1 = cv2.cvtColor(dec, cv2.COLOR_BGR2GRAY)
                    reading = await read_drawing_sheet(
                        gray_s1, router=router, stage_prefix="cad_agent_2d"
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cad_agent_2d: Stage 1 read_drawing_sheet failed: %s", exc)
                    ws.add_warning(f"read_drawing_sheet: {type(exc).__name__}: {str(exc)[:160]}")
                    reading = None

            if reading is not None:
                raw_reg = getattr(reading, "label_registry", None)
                if raw_reg is not None:
                    if hasattr(raw_reg, "to_dict"):
                        reg_items = raw_reg.to_dict()
                    elif hasattr(raw_reg, "to_dicts"):
                        reg_items = raw_reg.to_dicts()
                    elif isinstance(raw_reg, list):
                        reg_items = list(raw_reg)
                    else:
                        reg_items = []
                    for item in reg_items:
                        if isinstance(item, dict) and str(item.get("text") or "").strip():
                            _add_indep(
                                str(item.get("text")),
                                bbox_px=item.get("bbox_px"),
                                view_id=item.get("view_id"),
                            )
                for lbl in list(
                    getattr(reading, "extracted_labels", None)
                    or getattr(reading, "labels", None)
                    or []
                ):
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
                ws.add_warning(f"resolve_sheet_px_per_mm: {type(exc).__name__}: {str(exc)[:160]}")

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
        ws.add_warning(f"final_raster_guard: {type(exc).__name__}: {str(exc)[:160]}")

    if (
        ws.is_vector_source
        and ws.candidate_ir is not None
        and guard is not None
        and ws.baseline_overlay_recall is not None
        and float(guard.recall_4px) < float(ws.baseline_overlay_recall) - 0.005
    ):
        final_ir, guard = _rollback_vector_2d_degradation(
            ws,
            final_ir,
            cleaned,
            round(float(guard.recall_4px), 4),
            apply_raster_guard=apply_raster_guard,
            render_ir_to_svg=render_ir_to_svg,
        )

    verdict = run_res.verdict
    refused = verdict.build_status == "refused"
    ok = not refused and len(final_ir.entities) > 0
    merged_warnings = list(dict.fromkeys([*(verdict.warnings or []), *(ws.run_warnings or [])]))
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
        warnings=merged_warnings,
        verdict=verdict,
        workspace=ws,
        blueprint=blueprint.as_dict(),
        vlm_texts=vlm_texts,
    )
