"""2D CAD agent tools over shared `apply_ir_patch_ops`, `constraints.py`, and `geometric_coordinator` (P8.2–P8.4)."""

from __future__ import annotations

import base64
import math
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import cv2
import numpy as np
from pydantic import BaseModel, Field

from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.cad_ir.dim_render import compute_dimension_points_from_refs, sync_associative_dimensions
from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    HatchRegion,
    Polyline,
    Segment,
    SourceInfo,
    TextEntity,
)
from app.ai.cad_views.labels import parse_label
from app.services.cad_ir_patch import IrPatchApplyError, apply_ir_patch_ops


def ensure_working_ir(ws: CadAgentWorkspace) -> CadIR:
    """Return active ``CadIR`` on ``ws``, deserializing from checkpoint JSON if needed."""
    if ws.working_ir is not None:
        return ws.working_ir
    if isinstance(ws.working_ir_json, dict) and ws.working_ir_json:
        ws.working_ir = CadIR.model_validate(ws.working_ir_json)
        return ws.working_ir
    w = max(1, int(ws.sheet_width_px or 1000))
    h = max(1, int(ws.sheet_height_px or 1000))
    ws.working_ir = CadIR(
        source=SourceInfo(
            generation_id=ws.generation_id,
            image_width=w,
            image_height=h,
        ),
        entities=[],
    )
    return ws.working_ir


def _entity_midpoint(ent: Entity) -> tuple[float, float] | None:
    if isinstance(ent, Segment):
        return (0.5 * (ent.p1.x + ent.p2.x), 0.5 * (ent.p1.y + ent.p2.y))
    if isinstance(ent, (Circle, Arc)):
        return (ent.center.x, ent.center.y)
    if isinstance(ent, TextEntity):
        return (ent.position.x, ent.position.y)
    if isinstance(ent, DimensionEntity):
        return (0.5 * (ent.p1.x + ent.p2.x), 0.5 * (ent.p1.y + ent.p2.y))
    if isinstance(ent, Polyline) and ent.points:
        return (
            sum(p.x for p in ent.points) / len(ent.points),
            sum(p.y for p in ent.points) / len(ent.points),
        )
    if isinstance(ent, HatchRegion) and ent.boundary:
        return (
            sum(p.x for p in ent.boundary) / len(ent.boundary),
            sum(p.y for p in ent.boundary) / len(ent.boundary),
        )
    return None


def _entity_in_bbox(ent: Entity, bbox_px: list[float] | None) -> bool:
    if not bbox_px or len(bbox_px) < 4:
        return True
    mp = _entity_midpoint(ent)
    if mp is None:
        return True
    x0, y0, x1, y1 = float(bbox_px[0]), float(bbox_px[1]), float(bbox_px[2]), float(bbox_px[3])
    return x0 <= mp[0] <= x1 and y0 <= mp[1] <= y1


def _view_bbox(ws: CadAgentWorkspace, view_id: str | None) -> list[float] | None:
    if not view_id:
        return None
    for v in ws.view_registry:
        if v.view_id == view_id:
            return list(v.bbox_px)
    return None


def _summarize_entity(ent: Entity) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": ent.id,
        "type": ent.type,
        "line_class": getattr(ent, "line_class", "contour"),
    }
    if isinstance(ent, Segment):
        out["p1"] = [round(ent.p1.x, 1), round(ent.p1.y, 1)]
        out["p2"] = [round(ent.p2.x, 1), round(ent.p2.y, 1)]
    elif isinstance(ent, Circle):
        out["center"] = [round(ent.center.x, 1), round(ent.center.y, 1)]
        out["r"] = round(ent.radius, 1)
    elif isinstance(ent, Arc):
        out["center"] = [round(ent.center.x, 1), round(ent.center.y, 1)]
        out["r"] = round(ent.radius, 1)
    elif isinstance(ent, TextEntity):
        out["pos"] = [round(ent.position.x, 1), round(ent.position.y, 1)]
        out["text"] = ent.text
    elif isinstance(ent, DimensionEntity):
        out["kind"] = ent.kind
        out["text"] = ent.text
        out["value_mm"] = ent.value_mm
        out["refs"] = list(ent.refs)
    elif isinstance(ent, Polyline):
        out["points_count"] = len(ent.points)
        out["closed"] = ent.closed
    return out


def _norm_text_2d(s: str) -> str:
    out = " ".join(str(s or "").split())
    for ch in ("⌀", "Ф", "ф", "Φ", "φ", "ø", "Ø"):
        out = out.replace(ch, "Ø")
    out = out.replace(",", ".").replace("×", "x").replace("Х", "x").replace("х", "x")
    return out.lower()


def _point_to_entity_dist_px(px: float, py: float, ent: Entity) -> float:
    if isinstance(ent, Segment):
        dx = ent.p2.x - ent.p1.x
        dy = ent.p2.y - ent.p1.y
        l2 = dx * dx + dy * dy
        if l2 <= 1e-9:
            return math.hypot(px - ent.p1.x, py - ent.p1.y)
        t = max(0.0, min(1.0, ((px - ent.p1.x) * dx + (py - ent.p1.y) * dy) / l2))
        return math.hypot(px - (ent.p1.x + t * dx), py - (ent.p1.y + t * dy))
    if isinstance(ent, (Circle, Arc)):
        d_center = math.hypot(px - ent.center.x, py - ent.center.y)
        return min(d_center, abs(d_center - ent.radius))
    if isinstance(ent, Polyline) and len(ent.points) >= 2:
        best = 1e9
        pts = ent.points
        n = len(pts)
        pairs = n if ent.closed else n - 1
        for i in range(pairs):
            a = pts[i]
            b = pts[(i + 1) % n]
            dx = b.x - a.x
            dy = b.y - a.y
            l2 = dx * dx + dy * dy
            if l2 <= 1e-9:
                d = math.hypot(px - a.x, py - a.y)
            else:
                t = max(0.0, min(1.0, ((px - a.x) * dx + (py - a.y) * dy) / l2))
                d = math.hypot(px - (a.x + t * dx), py - (a.y + t * dy))
            if d < best:
                best = d
        return best
    return 1e9


def evaluate_2d_dimensions(
    ir: CadIR,
    *,
    bind_tol_px: float = 12.0,
    independent_label_registry: list[dict[str, Any]] | None = None,
    sheet_px_per_mm: float | None = None,
) -> dict[str, Any]:
    """Deterministic check of all ``DimensionEntity`` items in ``ir`` (P8.2 / P8.3 / R1.4)."""
    sync_associative_dimensions(ir)
    geom = [
        e
        for e in ir.entities
        if not getattr(e, "construction", False) and isinstance(e, (Segment, Arc, Circle, Polyline))
    ]
    dims = [
        e
        for e in ir.entities
        if not getattr(e, "construction", False) and isinstance(e, DimensionEntity)
    ]
    mm_per_px = float(ir.scale or 0.0)
    if mm_per_px <= 0.0 and ir.sheet and ir.sheet.width_mm and ir.source.image_width > 0:
        mm_per_px = float(ir.sheet.width_mm) / float(ir.source.image_width)
    if mm_per_px <= 0.0:
        mm_per_px = 1.0

    sheet_scale_mm_per_px: float | None = None
    scale_mismatch = False
    if sheet_px_per_mm is not None and float(sheet_px_per_mm) > 0.0:
        sheet_scale_mm_per_px = 1.0 / float(sheet_px_per_mm)
        if abs(mm_per_px - sheet_scale_mm_per_px) / sheet_scale_mm_per_px > 0.05:
            scale_mismatch = True

    def _bound(px: float, py: float, refs: list[str]) -> bool:
        if refs and all(ir.entity_by_id(r) is not None for r in refs):
            return True
        return any(_point_to_entity_dist_px(px, py, g) <= bind_tol_px for g in geom)

    consistent = 0
    consistent_dims: list[tuple[str, float]] = []
    mismatched: list[dict[str, Any]] = []
    implied_scales: list[float] = []
    for dim in dims:
        val_mm = dim.value_mm
        if val_mm is None and dim.text:
            parsed = parse_label(dim.text)
            if parsed.value is not None and parsed.value > 0:
                val_mm = float(parsed.value)
        span_px = math.hypot(dim.p2.x - dim.p1.x, dim.p2.y - dim.p1.y)
        if val_mm is None or val_mm <= 0:
            mismatched.append(
                {
                    "id": dim.id,
                    "text": dim.text,
                    "reason": "no_numeric_value",
                    "span_px": round(span_px, 2),
                }
            )
            continue
        if span_px > 1.0:
            implied_scales.append(val_mm / span_px)
        span_mm = span_px * mm_per_px
        tol_mm = max(0.8, 0.03 * val_mm)
        geom_ok = abs(span_mm - val_mm) <= tol_mm or (
            dim.kind == "radial" and abs(2.0 * span_mm - val_mm) <= tol_mm
        )
        if geom_ok and sheet_scale_mm_per_px is not None:
            sheet_span_mm = span_px * sheet_scale_mm_per_px
            sheet_tol_mm = max(1.0, 0.05 * val_mm)
            geom_ok = abs(sheet_span_mm - val_mm) <= sheet_tol_mm or (
                dim.kind == "radial" and abs(2.0 * sheet_span_mm - val_mm) <= sheet_tol_mm
            )
        bound_ok = _bound(dim.p1.x, dim.p1.y, dim.refs) and _bound(dim.p2.x, dim.p2.y, dim.refs)
        if geom_ok and bound_ok:
            consistent += 1
            consistent_dims.append((_norm_text_2d(dim.text or ""), float(val_mm)))
        else:
            mismatched.append(
                {
                    "id": dim.id,
                    "text": dim.text,
                    "expected_mm": round(val_mm, 3),
                    "actual_mm": round(span_mm, 3),
                    "span_px": round(span_px, 2),
                    "bound_ok": bound_ok,
                    "refs": list(dim.refs),
                }
            )

    # R1.4: check dimensional recall against independent Stage 1 label registry
    expected_dim_labels = 0
    covered_dim_labels = 0
    if independent_label_registry:
        seen_dim_keys: set[str] = set()
        for entry in independent_label_registry:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("origin") or "label") != "label":
                continue
            raw = str(entry.get("text") or "").strip()
            if not raw:
                continue
            parsed = parse_label(raw)
            if parsed.kind not in ("diameter", "radius", "linear", "thickness", "thread", "pcd"):
                continue
            if parsed.value is None or float(parsed.value) <= 0:
                continue
            val = float(parsed.value)
            dkey = f"{parsed.kind}:{round(val, 2)}"
            if dkey in seen_dim_keys:
                continue
            seen_dim_keys.add(dkey)
            expected_dim_labels += 1
            norm_raw = _norm_text_2d(raw)
            tol_v = max(0.5, 0.03 * val)
            if any(
                (norm_raw and norm_raw in dt) or abs(dv - val) <= tol_v
                for dt, dv in consistent_dims
            ):
                covered_dim_labels += 1

    dim_recall_share = (
        round(covered_dim_labels / expected_dim_labels, 4) if expected_dim_labels > 0 else 1.0
    )
    total = len(dims)
    share = round(consistent / total, 4) if total > 0 else 1.0
    suggested_scale = (
        round(float(np.median(implied_scales)), 6) if implied_scales else round(mm_per_px, 6)
    )
    return {
        "ok": len(mismatched) == 0 and not scale_mismatch,
        "consistent_count": consistent,
        "total_dimensions": total,
        "agreement_share": share,
        "current_scale_mm_per_px": round(mm_per_px, 6),
        "sheet_scale_mm_per_px": (
            round(sheet_scale_mm_per_px, 6) if sheet_scale_mm_per_px is not None else None
        ),
        "scale_mismatch": scale_mismatch,
        "suggested_scale_mm_per_px": suggested_scale,
        "expected_dim_labels": expected_dim_labels,
        "covered_dim_labels": covered_dim_labels,
        "dimension_recall_share": dim_recall_share,
        "mismatched": mismatched[:25],
    }


def evaluate_2d_texts(
    ir: CadIR,
    label_registry: list[dict[str, Any]],
    *,
    sheet_width_px: int = 0,
    sheet_height_px: int = 0,
) -> dict[str, Any]:
    """Deterministic check that every ``origin=='label'`` text in ``label_registry`` is in ``ir``."""
    ir_text_items: list[tuple[str, tuple[float, float] | None]] = []
    for ent in ir.entities:
        if isinstance(ent, TextEntity) and ent.text.strip():
            ir_text_items.append(
                (_norm_text_2d(ent.text), (float(ent.position.x), float(ent.position.y)))
            )
        elif isinstance(ent, DimensionEntity) and ent.text.strip():
            cx = 0.5 * (float(ent.p1.x) + float(ent.p2.x))
            cy = 0.5 * (float(ent.p1.y) + float(ent.p2.y))
            ir_text_items.append((_norm_text_2d(ent.text), (cx, cy)))

    max_dist_px = (
        max(140.0, 0.18 * float(max(sheet_width_px, sheet_height_px)))
        if (sheet_width_px > 0 and sheet_height_px > 0)
        else None
    )

    matched = 0
    missing: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in label_registry or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("origin") or "label") != "label":
            continue
        raw = str(entry.get("text") or "").strip()
        if not raw:
            continue
        norm = _norm_text_2d(raw)
        if norm in seen:
            continue
        seen.add(norm)

        bbox = entry.get("bbox_px")
        has_bbox = isinstance(bbox, (list, tuple)) and len(bbox) == 4
        if has_bbox:
            bx = 0.5 * (float(bbox[0]) + float(bbox[2]))
            by = 0.5 * (float(bbox[1]) + float(bbox[3]))
        else:
            bx = by = 0.0

        found = False
        for t_norm, pos in ir_text_items:
            if not (norm == t_norm or norm in t_norm):
                continue
            if has_bbox and max_dist_px is not None and pos is not None:
                if math.hypot(pos[0] - bx, pos[1] - by) > max_dist_px:
                    continue
            found = True
            break

        if found:
            matched += 1
        else:
            missing.append(
                {
                    "id": str(entry.get("id") or ""),
                    "text": raw,
                    "kind": str(entry.get("kind") or "unknown"),
                    "bbox_px": entry.get("bbox_px"),
                    "view_id": entry.get("view_id"),
                }
            )
    total = matched + len(missing)
    share = round(matched / total, 4) if total > 0 else 1.0
    return {
        "ok": len(missing) == 0,
        "matched_count": matched,
        "total_labels": total,
        "exact_share": share,
        "missing_labels": missing[:30],
    }


# ---------------------------------------------------------------------------
# Tool argument schemas
# ---------------------------------------------------------------------------


class _CandidatesArgs(BaseModel):
    view_id: str | None = Field(
        default=None, description="ID вида из view_registry (необязательно)"
    )
    source: Literal["all", "flat_svg", "cv"] = Field(
        default="all", description="Источник кандидатов сущностей"
    )
    limit: int = Field(default=80, ge=1, le=300, description="Максимум сущностей в ответе")


class _AcceptArgs(BaseModel):
    ids: list[str] | None = Field(default=None, description="Список ID кандидатов для принятия")
    view_id: str | None = Field(default=None, description="Принять кандидатов внутри вида")
    types: list[str] | None = Field(
        default=None, description="Фильтр типов (segment, circle, arc, polyline, text, dimension)"
    )
    line_classes: list[str] | None = Field(
        default=None, description="Фильтр классов линий ГОСТ 2.303"
    )


class _AddEntitiesArgs(BaseModel):
    entities: list[dict[str, Any]] = Field(..., description="Список новых сущностей CadIR")


class _UpdateEntityArgs(BaseModel):
    entity_id: str = Field(..., description="ID обновляемой сущности")
    entity: dict[str, Any] = Field(..., description="Полное новое описание сущности CadIR")


class _DeleteEntitiesArgs(BaseModel):
    ids: list[str] = Field(..., min_length=1, description="ID сущностей для удаления")


class _SetScaleArgs(BaseModel):
    mm_per_px: float | None = Field(
        default=None, gt=0.0, description="Масштаб листа (мм на пиксель)"
    )
    sheet_format: str | None = Field(
        default=None, description="Формат листа ГОСТ (A4, A3, A2, A1, A0)"
    )


class _AddDimensionArgs(BaseModel):
    kind: Literal["linear", "diameter", "radial", "angular"] = Field(
        default="linear", description="Тип размера по ГОСТ 2.307"
    )
    entity_a: str = Field(..., description="ID первой геометрической сущности")
    entity_b: str | None = Field(
        default=None, description="ID второй сущности (необязательно для диаметра/радиуса/отрезка)"
    )
    text: str = Field(..., description="Текст размера точно из LabelRegistry (например Ø40H7)")
    value_mm: float | None = Field(default=None, gt=0.0, description="Номинал в мм (если известен)")


class _AddHatchArgs(BaseModel):
    boundary_ids: list[str] | None = Field(
        default=None, description="ID замкнутого контура (Polyline или список Segment)"
    )
    click_x: float | None = Field(default=None, description="X точки внутри области (px)")
    click_y: float | None = Field(default=None, description="Y точки внутри области (px)")
    pattern: Literal["ansi31", "solid"] = Field(default="ansi31", description="Тип штриховки")


class _AddTextArgs(BaseModel):
    text: str = Field(..., min_length=1, description="Текст надписи")
    x: float = Field(..., description="Координата X (px)")
    y: float = Field(..., description="Координата Y (px)")
    height: float = Field(default=12.0, gt=0.5, description="Высота шрифта (px)")
    rotation: float = Field(default=0.0, description="Угол поворота (градусы)")


class _TitleBlockArgs(BaseModel):
    fields: dict[str, str] = Field(
        ...,
        description="Поля основной надписи ГОСТ 2.104 (name, designation, material, scale, mass)",
    )


class _SnapArgs(BaseModel):
    view_id: str | None = Field(default=None, description="Ограничить видом (необязательно)")
    ops: list[Literal["symmetry", "orthogonal", "tangent", "circles", "dimensions"]] = Field(
        default_factory=lambda: ["symmetry", "orthogonal", "circles", "dimensions"],
        description="Набор геометрических выравниваний",
    )


class _Empty2dArgs(BaseModel):
    pass


class _OverlayArgs(BaseModel):
    render: bool = Field(
        default=False, description="Приложить PNG-наложение расхождений (≤1024 px)"
    )


# ---------------------------------------------------------------------------
# Vector source mutation guard (R4.2)
# ---------------------------------------------------------------------------


async def _guarded_vector_mutation(
    ws: CadAgentWorkspace,
    tool_name: str,
    fn: Callable[[], Awaitable[ToolEnvelope]],
) -> ToolEnvelope:
    """Protect clean vector seed geometry by rolling back mutations that drop recall@4px."""
    src_png = ws.cleaned_sheet_png or ws.prepared_png
    if not ws.is_vector_source or not src_png:
        return await fn()

    from app.ai.cad_flat.raster_guard import apply_raster_guard
    from app.ai.cad_ir.svg_render import render_ir_to_svg

    prev_ir = ensure_working_ir(ws).model_copy(deep=True)
    prev_recall = (ws.last_overlay_metrics or {}).get("recall_4px")
    if prev_recall is None:
        prev_recall = ws.baseline_overlay_recall
    if prev_recall is None:
        try:
            base_guard = apply_raster_guard(prev_ir, src_png, render_ir_to_svg(prev_ir))
            prev_recall = round(float(base_guard.recall_4px), 4)
            ws.baseline_overlay_recall = prev_recall
        except Exception as exc:  # noqa: BLE001
            ws.add_warning(f"{tool_name} baseline_guard: {type(exc).__name__}: {str(exc)[:160]}")
            prev_recall = 0.0
    floor_recall = max(float(ws.baseline_overlay_recall or 0.0), float(prev_recall or 0.0))

    env = await fn()
    if not env.ok:
        return env

    cur_ir = ensure_working_ir(ws)
    try:
        guard = apply_raster_guard(cur_ir, src_png, render_ir_to_svg(cur_ir))
        new_recall = round(float(guard.recall_4px), 4)
    except Exception as exc:  # noqa: BLE001
        ws.working_ir = prev_ir
        ws.working_ir_json = None
        ws.add_warning(f"{tool_name} guard_error: {type(exc).__name__}: {str(exc)[:160]}")
        return ToolEnvelope(
            ok=False,
            summary=f"Правка {tool_name} отклонена и откачена: ошибка проверки геометрии ({type(exc).__name__}).",
            data={"rolled_back": True, "baseline_recall_4px": floor_recall},
            warnings=["vector_recall_degraded_rolled_back"],
        )

    if new_recall < floor_recall - 0.005:
        ws.working_ir = prev_ir
        ws.working_ir_json = None
        ws.add_warning(
            f"{tool_name}: rolled back vector recall drop {floor_recall:.4f} -> {new_recall:.4f}"
        )
        return ToolEnvelope(
            ok=False,
            summary=(
                f"Правка {tool_name} отклонена и откачена: на векторном источнике "
                f"recall@4px упал с {floor_recall:.1%} до {new_recall:.1%}."
            ),
            data={
                "rolled_back": True,
                "baseline_recall_4px": floor_recall,
                "attempted_recall_4px": new_recall,
            },
            warnings=["vector_recall_degraded_rolled_back"],
        )

    ws.last_overlay_metrics = {
        "recall_4px": new_recall,
        "precision_4px": round(float(guard.precision_4px), 4),
        "drift_med_px": round(float(guard.drift_med_px), 2),
        "unresolved_regions": list((ws.last_overlay_metrics or {}).get("unresolved_regions") or []),
    }
    if not isinstance(env.data, dict):
        env.data = {}
    env.data["overlay_recall_4px"] = new_recall
    return env


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


def register_ir_2d_tools(registry: CadToolRegistry) -> None:
    """Register all §4.7 2D CadIR editing and verification tools."""

    async def _ir_candidates(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _CandidatesArgs)
        cand = ws.candidate_ir or ensure_working_ir(ws)
        bbox = _view_bbox(ws, args.view_id)
        matched = [e for e in cand.entities if _entity_in_bbox(e, bbox)]
        by_type: dict[str, int] = {}
        by_class: dict[str, int] = {}
        for e in matched:
            by_type[e.type] = by_type.get(e.type, 0) + 1
            lc = str(getattr(e, "line_class", "contour"))
            by_class[lc] = by_class.get(lc, 0) + 1
        sample = [_summarize_entity(e) for e in matched[: args.limit]]
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Кандидатов в области: {len(matched)} (типы={by_type}, классы={by_class}); "
                f"показано {len(sample)}."
            ),
            data={
                "total": len(matched),
                "by_type": by_type,
                "by_line_class": by_class,
                "entities": sample,
            },
        )

    async def _ir_accept(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _AcceptArgs)
        ir = ensure_working_ir(ws)
        cand = ws.candidate_ir
        if cand is None:
            return ToolEnvelope(
                ok=False, summary="Кандидаты векторизации отсутствуют.", warnings=["no_candidates"]
            )
        bbox = _view_bbox(ws, args.view_id)
        wanted_ids = set(args.ids or [])
        wanted_types = set(args.types or [])
        wanted_classes = set(args.line_classes or [])
        existing_ids = {e.id for e in ir.entities}

        ops: list[dict[str, Any]] = []
        for e in cand.entities:
            if e.id in existing_ids:
                continue
            if wanted_ids and e.id not in wanted_ids:
                continue
            if not wanted_ids:
                if not _entity_in_bbox(e, bbox):
                    continue
                if wanted_types and e.type not in wanted_types:
                    continue
                if wanted_classes and getattr(e, "line_class", "contour") not in wanted_classes:
                    continue
            ops.append({"op": "add", "entity": e.model_dump(mode="json")})

        if not ops:
            return ToolEnvelope(
                ok=True,
                summary="Новых кандидатов для принятия не найдено (возможно, уже в IR).",
                data={"added": 0, "total_entities": len(ir.entities)},
            )
        try:
            apply_ir_patch_ops(ir, ops, actor="agent", preserve_add_id=True)
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        return ToolEnvelope(
            ok=True,
            summary=f"Принято сущностей в IR: {len(ops)} (всего в IR: {len(ir.entities)}).",
            data={"added": len(ops), "total_entities": len(ir.entities)},
        )

    async def _ir_add(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _AddEntitiesArgs)
        ir = ensure_working_ir(ws)
        ops = [{"op": "add", "entity": e} for e in args.entities]
        before = len(ir.entities)
        try:
            apply_ir_patch_ops(ir, ops, actor="agent")
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        added_ids = [e.id for e in ir.entities[before:]]
        return ToolEnvelope(
            ok=True,
            summary=f"Добавлено сущностей: {len(added_ids)} (всего {len(ir.entities)}).",
            data={"added_ids": added_ids, "total_entities": len(ir.entities)},
        )

    async def _ir_update(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _UpdateEntityArgs)
        ir = ensure_working_ir(ws)
        try:
            apply_ir_patch_ops(
                ir,
                [{"op": "update", "entity_id": args.entity_id, "entity": args.entity}],
                actor="agent",
            )
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        return ToolEnvelope(
            ok=True,
            summary=f"Обновлена сущность {args.entity_id}.",
            data={"entity_id": args.entity_id},
        )

    async def _ir_delete(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _DeleteEntitiesArgs)
        ir = ensure_working_ir(ws)
        ops = [{"op": "delete", "entity_id": eid} for eid in args.ids]
        try:
            apply_ir_patch_ops(ir, ops, actor="agent")
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        return ToolEnvelope(
            ok=True,
            summary=f"Удалено сущностей: {len(args.ids)} (осталось {len(ir.entities)}).",
            data={"deleted": len(args.ids), "total_entities": len(ir.entities)},
        )

    async def _ir_set_scale(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _SetScaleArgs)
        ir = ensure_working_ir(ws)
        ops: list[dict[str, Any]] = []
        if args.sheet_format:
            ops.append({"op": "set_sheet_format", "sheet_format": args.sheet_format})
        if args.mm_per_px:
            ops.append({"op": "set_scale", "scale": float(args.mm_per_px)})
        if not ops:
            return ToolEnvelope(
                ok=False,
                summary="Укажи mm_per_px или sheet_format.",
                warnings=["missing_scale"],
            )
        try:
            apply_ir_patch_ops(ir, ops, actor="agent")
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        return ToolEnvelope(
            ok=True,
            summary=f"Масштаб IR установлен: {ir.scale:.6f} мм/px (источник={ir.scale_source}).",
            data={"scale_mm_per_px": ir.scale, "scale_source": ir.scale_source},
        )

    async def _ir_add_dimension(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _AddDimensionArgs)
        ir = ensure_working_ir(ws)
        refs = [args.entity_a] + ([args.entity_b] if args.entity_b else [])
        pts = compute_dimension_points_from_refs(ir, args.kind, refs)
        if pts is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Не удалось привязать размер к сущностям {refs} — проверь ID в IR.",
                warnings=["invalid_dim_refs"],
            )
        p1, p2 = pts
        val_mm = args.value_mm
        if val_mm is None:
            parsed = parse_label(args.text)
            if parsed.value is not None and parsed.value > 0:
                val_mm = float(parsed.value)
        span_px = math.hypot(p2.x - p1.x, p2.y - p1.y)
        implied_scale = round(val_mm / span_px, 6) if (val_mm and span_px > 1.0) else None
        if ir.scale is None and implied_scale and implied_scale > 0:
            ir.scale = implied_scale
            ir.scale_source = "dimension"

        dim_dict: dict[str, Any] = {
            "type": "dimension",
            "kind": args.kind,
            "p1": {"x": round(p1.x, 3), "y": round(p1.y, 3)},
            "p2": {"x": round(p2.x, 3), "y": round(p2.y, 3)},
            "text": args.text,
            "value_mm": val_mm,
            "refs": refs,
            "line_class": "dim",
        }
        before = len(ir.entities)
        try:
            apply_ir_patch_ops(ir, [{"op": "add", "entity": dim_dict}], actor="agent")
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        dim_id = ir.entities[before].id
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Добавлен ассоциативный размер {dim_id} ({args.text}, refs={refs}, "
                f"span={span_px:.1f} px, scale={ir.scale})."
            ),
            data={
                "dimension_id": dim_id,
                "refs": refs,
                "span_px": round(span_px, 2),
                "implied_scale_mm_per_px": implied_scale,
                "current_scale_mm_per_px": ir.scale,
            },
        )

    async def _ir_add_hatch(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _AddHatchArgs)
        ir = ensure_working_ir(ws)
        if args.click_x is not None and args.click_y is not None:
            try:
                apply_ir_patch_ops(
                    ir,
                    [{"op": "hatch_click", "click_x": args.click_x, "click_y": args.click_y}],
                    actor="agent",
                )
            except IrPatchApplyError as exc:
                return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
            return ToolEnvelope(
                ok=True,
                summary=f"Штриховка добавлена по точке ({args.click_x:.0f}, {args.click_y:.0f}).",
                data={"total_entities": len(ir.entities)},
            )
        if args.boundary_ids:
            pts: list[dict[str, float]] = []
            for eid in args.boundary_ids:
                ent = ir.entity_by_id(eid)
                if isinstance(ent, Polyline):
                    pts.extend({"x": p.x, "y": p.y} for p in ent.points)
                elif isinstance(ent, Segment):
                    pts.append({"x": ent.p1.x, "y": ent.p1.y})
                    pts.append({"x": ent.p2.x, "y": ent.p2.y})
            if len(pts) < 3:
                return ToolEnvelope(
                    ok=False,
                    summary="Для штриховки нужно ≥3 вершин контура.",
                    warnings=["invalid_hatch_boundary"],
                )
            try:
                apply_ir_patch_ops(
                    ir,
                    [
                        {
                            "op": "add",
                            "entity": {
                                "type": "hatch",
                                "boundary": pts,
                                "pattern": args.pattern,
                                "line_class": "hatch",
                            },
                        }
                    ],
                    actor="agent",
                )
            except IrPatchApplyError as exc:
                return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
            return ToolEnvelope(
                ok=True,
                summary=f"Штриховка добавлена по контуру ({len(pts)} точек).",
                data={"total_entities": len(ir.entities)},
            )
        return ToolEnvelope(
            ok=False,
            summary="Укажи boundary_ids или click_x/click_y.",
            warnings=["missing_hatch_args"],
        )

    async def _ir_add_text(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _AddTextArgs)
        ir = ensure_working_ir(ws)
        before = len(ir.entities)
        try:
            apply_ir_patch_ops(
                ir,
                [
                    {
                        "op": "add",
                        "entity": {
                            "type": "text",
                            "text": args.text,
                            "position": {"x": args.x, "y": args.y},
                            "height": args.height,
                            "rotation": args.rotation,
                        },
                    }
                ],
                actor="agent",
            )
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        tid = ir.entities[before].id
        return ToolEnvelope(
            ok=True,
            summary=f"Добавлена надпись {tid}: '{args.text}'.",
            data={"entity_id": tid},
        )

    async def _ir_title_block_set(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _TitleBlockArgs)
        ir = ensure_working_ir(ws)
        try:
            apply_ir_patch_ops(
                ir, [{"op": "set_title_block", "title_block": dict(args.fields)}], actor="agent"
            )
        except IrPatchApplyError as exc:
            return ToolEnvelope(ok=False, summary=str(exc), warnings=[exc.code])
        return ToolEnvelope(
            ok=True,
            summary=f"Обновлена основная надпись ({len(args.fields)} полей).",
            data={"fields": dict(args.fields)},
        )

    async def _ir_snap(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _SnapArgs)
        from app.ai.cad_flat.geometric_coordinator import run_selective_snap

        ir = ensure_working_ir(ws)
        bbox = _view_bbox(ws, args.view_id)
        stats = run_selective_snap(
            ir,
            ws.cleaned_sheet_png or ws.prepared_png,
            ops=list(args.ops),
            bbox_px=bbox,
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Выравнивание ir.snap ({', '.join(args.ops)}): {stats}.",
            data=stats,
        )

    async def _ir_solve_constraints(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_ir.constraints import evaluate_constraints

        ir = ensure_working_ir(ws)
        checks = evaluate_constraints(ir)
        failed = [
            {"id": c.constraint_id, "message": c.message, "entity_ids": list(c.entity_ids)}
            for c in checks
            if not c.ok
        ]
        return ToolEnvelope(
            ok=True,
            summary=f"Ограничений проверено: {len(checks)}, нарушено: {len(failed)}.",
            data={"total": len(checks), "failed": failed},
            warnings=["constraint_violations"] if failed else [],
        )

    async def _verify_overlay(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _OverlayArgs)
        from app.ai.cad_flat.raster_guard import apply_raster_guard
        from app.ai.cad_ir.png_render import render_ir_to_png
        from app.ai.cad_ir.svg_render import render_ir_to_svg

        ir = ensure_working_ir(ws)
        src_png = ws.cleaned_sheet_png or ws.prepared_png
        if not src_png:
            return ToolEnvelope(
                ok=False, summary="Нет исходного растра для наложения.", warnings=["missing_raster"]
            )
        svg_bytes = render_ir_to_svg(ir)
        guard = apply_raster_guard(ir, src_png, svg_bytes)
        metrics = {
            "recall_4px": round(float(guard.recall_4px), 4),
            "precision_4px": round(float(guard.precision_4px), 4),
            "drift_med_px": round(float(guard.drift_med_px), 2),
            "unresolved_regions": [
                {"id": r.id, "bbox_px": list(r.bbox_px), "reason": r.reason}
                for r in (ir.unresolved_regions or [])[:15]
            ],
        }
        ws.last_overlay_metrics = metrics
        img_b64: str | None = None
        if args.render:
            pred_png = render_ir_to_png(ir, keep_raster=None, thin_px=1, thick_px=2, draw_text=True)
            src_arr = cv2.imdecode(np.frombuffer(src_png, dtype=np.uint8), cv2.IMREAD_COLOR)
            pred_arr = cv2.imdecode(np.frombuffer(pred_png, dtype=np.uint8), cv2.IMREAD_COLOR)
            if src_arr is not None and pred_arr is not None:
                if pred_arr.shape[:2] != src_arr.shape[:2]:
                    pred_arr = cv2.resize(pred_arr, (src_arr.shape[1], src_arr.shape[0]))
                # Green = matched, Red = ink without entity, Blue = entity without ink
                src_ink = cv2.cvtColor(src_arr, cv2.COLOR_BGR2GRAY) < 200
                pred_ink = cv2.cvtColor(pred_arr, cv2.COLOR_BGR2GRAY) < 200
                vis = np.full_like(src_arr, 255)
                vis[src_ink & pred_ink] = (40, 170, 40)
                vis[src_ink & ~pred_ink] = (40, 40, 220)
                vis[~src_ink & pred_ink] = (220, 120, 30)
                h, w = vis.shape[:2]
                if max(h, w) > 1024:
                    scale_f = 1024.0 / max(h, w)
                    vis = cv2.resize(vis, (int(w * scale_f), int(h * scale_f)))
                ok_enc, buf = cv2.imencode(".png", vis)
                if ok_enc:
                    img_b64 = base64.b64encode(buf.tobytes()).decode("ascii")
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Наложение 2D: recall@4px={metrics['recall_4px']:.1%}, "
                f"precision@4px={metrics['precision_4px']:.1%}, "
                f"зон расхождений={len(metrics['unresolved_regions'])}."
            ),
            data=metrics,
            image_b64=img_b64,
        )

    async def _verify_dimensions(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        ir = ensure_working_ir(ws)
        indep = ws.independent_label_registry or ws.label_registry
        res = evaluate_2d_dimensions(
            ir,
            independent_label_registry=indep,
            sheet_px_per_mm=ws.sheet_px_per_mm,
        )
        ws.last_dimensions_check = res
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Размеры 2D: согласовано {res['consistent_count']}/{res['total_dimensions']} "
                f"({res['agreement_share']:.0%}), scale={res['current_scale_mm_per_px']} "
                f"(рекомендуемый {res['suggested_scale_mm_per_px']})."
            ),
            data=res,
            warnings=["dimension_mismatch"] if not res["ok"] else [],
        )

    async def _verify_texts(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        ir = ensure_working_ir(ws)
        indep = ws.independent_label_registry or ws.label_registry
        res = evaluate_2d_texts(
            ir,
            indep,
            sheet_width_px=ws.sheet_width_px,
            sheet_height_px=ws.sheet_height_px,
        )
        ws.last_texts_check = res
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Надписи 2D: в IR {res['matched_count']}/{res['total_labels']} "
                f"({res['exact_share']:.0%}), пропущено {len(res['missing_labels'])}."
            ),
            data=res,
            warnings=["missing_texts"] if not res["ok"] else [],
        )

    def _guard_handler(
        tool_name: str,
        handler: Callable[[CadAgentWorkspace, BaseModel], Awaitable[ToolEnvelope]],
    ) -> Callable[[CadAgentWorkspace, BaseModel], Awaitable[ToolEnvelope]]:
        async def _wrapped(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
            return await _guarded_vector_mutation(ws, tool_name, lambda: handler(ws, args))

        return _wrapped

    registry.register(
        CadToolDef(
            name="ir.candidates",
            description="Список кандидатов сущностей от векторизации в рамке вида (с типами и классами линий).",
            args_model=_CandidatesArgs,
            handler=_ir_candidates,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.accept",
            description="Принять выбранные кандидаты сущностей в рабочий 2D CadIR.",
            args_model=_AcceptArgs,
            handler=_guard_handler("ir.accept", _ir_accept),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.add",
            description="Добавить новые сущности в 2D CadIR с классом линии ГОСТ 2.303.",
            args_model=_AddEntitiesArgs,
            handler=_guard_handler("ir.add", _ir_add),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.update",
            description="Обновить существующую сущность 2D CadIR (координаты, тип линии, текст).",
            args_model=_UpdateEntityArgs,
            handler=_guard_handler("ir.update", _ir_update),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.delete",
            description="Удалить ошибочные/мусорные сущности из 2D CadIR по ID.",
            args_model=_DeleteEntitiesArgs,
            handler=_guard_handler("ir.delete", _ir_delete),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.set_scale",
            description="Установить масштаб 2D CadIR (мм/px) или формат листа ГОСТ (A4..A0).",
            args_model=_SetScaleArgs,
            handler=_ir_set_scale,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.add_dimension",
            description="Добавить ассоциативный размер ГОСТ 2.307, привязанный к 1–2 сущностям контура.",
            args_model=_AddDimensionArgs,
            handler=_guard_handler("ir.add_dimension", _ir_add_dimension),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.add_hatch",
            description="Добавить штриховку разреза (ГОСТ 2.306) по контуру или внутренней точке.",
            args_model=_AddHatchArgs,
            handler=_guard_handler("ir.add_hatch", _ir_add_hatch),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.add_text",
            description="Добавить надпись/ТТ на 2D-лист.",
            args_model=_AddTextArgs,
            handler=_guard_handler("ir.add_text", _ir_add_text),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.title_block.set",
            description="Заполнить поля основной надписи (штампа ГОСТ 2.104).",
            args_model=_TitleBlockArgs,
            handler=_ir_title_block_set,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.snap",
            description="Запустить выборочное выравнивание геометрии (symmetry, orthogonal, circles, dimensions).",
            args_model=_SnapArgs,
            handler=_guard_handler("ir.snap", _ir_snap),
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="ir.solve_constraints",
            description="Проверить геометрические ограничения 2D CadIR.",
            args_model=_Empty2dArgs,
            handler=_ir_solve_constraints,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.overlay",
            description="Проверить наложение 2D CadIR на исходник: recall/precision@4px и зоны расхождений.",
            args_model=_OverlayArgs,
            handler=_verify_overlay,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.dimensions",
            description="Проверить все размеры 2D CadIR на привязку к контуру и совпадение с геометрией × масштаб.",
            args_model=_Empty2dArgs,
            handler=_verify_dimensions,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.texts",
            description="Проверить наличие всех надписей из LabelRegistry в 2D CadIR.",
            args_model=_Empty2dArgs,
            handler=_verify_texts,
            cost_class="cheap",
        )
    )
