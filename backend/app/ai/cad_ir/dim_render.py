"""Shared geometry/label helpers for rendering ``DimensionEntity`` per
ГОСТ 2.307 conventions (filled arrowheads, Ø/R prefixes) — used by both
``svg_render`` (editor overlay) and ``dxf_render`` (CAD export).

Deliberately NOT used by ``png_render``: that rasterizer doubles as the
coverage-verification surface (``cad_recognize/verify.py`` scores recognized
geometry against it), so it stays geometry-only — adding filled arrowhead
triangles there would perturb recall/precision scoring for reasons unrelated
to this module.
"""

from __future__ import annotations

import math

from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    Point,
    Polyline,
    Segment,
)

_ARROW_LEN_MM = 2.5
_ARROW_LEN_FALLBACK_PX = 8.0
_ARROW_WIDTH_RATIO = 0.28


def arrow_len_mm() -> float:
    """DXF is already in mm — arrow length is the ГОСТ constant directly,
    no scale conversion needed."""
    return _ARROW_LEN_MM


def arrow_len_px(scale: float | None) -> float:
    """``scale`` is mm-per-px (``CadIR.scale``); falls back to a fixed pixel
    length when the sheet has no known scale yet (``SCALE_UNKNOWN``)."""
    if scale:
        return _ARROW_LEN_MM / scale
    return _ARROW_LEN_FALLBACK_PX


def arrow_triangle(
    tip: tuple[float, float], direction: tuple[float, float], length: float
) -> list[tuple[float, float]]:
    """Filled arrowhead triangle: apex at ``tip``, pointing along the unit
    ``direction``, base ``length`` back along that direction."""
    dx, dy = direction
    norm = math.hypot(dx, dy) or 1.0
    dx, dy = dx / norm, dy / norm
    px, py = -dy, dx
    base_x = tip[0] - dx * length
    base_y = tip[1] - dy * length
    half_w = length * _ARROW_WIDTH_RATIO
    return [
        (tip[0], tip[1]),
        (base_x + px * half_w, base_y + py * half_w),
        (base_x - px * half_w, base_y - py * half_w),
    ]


def dimension_arrows_for_points(
    p1: tuple[float, float], p2: tuple[float, float], kind: str, length: float
) -> list[list[tuple[float, float]]]:
    """Arrowhead triangles for a dimension line from ``p1`` to ``p2``: two
    (both ends, pointing outward) for linear/diameter, one for radial
    (pointing at ``p2``, the point on the arc/circle). Coordinate-space
    agnostic — callers pass already-projected points (px for SVG, mm for
    DXF) and a matching ``length``."""
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    if kind == "radial":
        return [arrow_triangle(p2, (dx, dy), length)]
    return [
        arrow_triangle(p1, (-dx, -dy), length),
        arrow_triangle(p2, (dx, dy), length),
    ]


def _entity_anchor_points(ent: Entity) -> list[Point]:
    if isinstance(ent, Segment):
        return [
            ent.p1,
            Point(x=0.5 * (ent.p1.x + ent.p2.x), y=0.5 * (ent.p1.y + ent.p2.y)),
            ent.p2,
        ]
    if isinstance(ent, (Circle, Arc)):
        return [
            ent.center,
            Point(x=ent.center.x - ent.radius, y=ent.center.y),
            Point(x=ent.center.x + ent.radius, y=ent.center.y),
            Point(x=ent.center.x, y=ent.center.y - ent.radius),
            Point(x=ent.center.x, y=ent.center.y + ent.radius),
        ]
    if isinstance(ent, Polyline):
        return list(ent.points)
    return []


def _project_point_onto_segment(pt: Point, seg: Segment, *, clamp: bool = True) -> Point:
    dx = seg.p2.x - seg.p1.x
    dy = seg.p2.y - seg.p1.y
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return seg.p1
    t = ((pt.x - seg.p1.x) * dx + (pt.y - seg.p1.y) * dy) / len2
    if clamp:
        t = max(0.0, min(1.0, t))
    return Point(x=seg.p1.x + t * dx, y=seg.p1.y + t * dy)


def compute_dimension_points_from_refs(
    ir: CadIR, kind: str, refs: list[str]
) -> tuple[Point, Point] | None:
    """Compute associative ``(p1, p2)`` endpoints directly from referenced CadIR entities (P8.3)."""
    if not refs:
        return None
    resolved = [ir.entity_by_id(rid) for rid in refs[:2]]
    resolved = [e for e in resolved if e is not None]
    if not resolved:
        return None

    if len(resolved) == 1:
        ent = resolved[0]
        if isinstance(ent, (Circle, Arc)):
            if kind == "radial":
                return (ent.center, Point(x=ent.center.x + ent.radius, y=ent.center.y))
            return (
                Point(x=ent.center.x - ent.radius, y=ent.center.y),
                Point(x=ent.center.x + ent.radius, y=ent.center.y),
            )
        if isinstance(ent, Segment):
            return (ent.p1, ent.p2)
        if isinstance(ent, Polyline) and len(ent.points) >= 2:
            xs = [p.x for p in ent.points]
            ys = [p.y for p in ent.points]
            if (max(xs) - min(xs)) >= (max(ys) - min(ys)):
                p_min = min(ent.points, key=lambda p: p.x)
                p_max = max(ent.points, key=lambda p: p.x)
            else:
                p_min = min(ent.points, key=lambda p: p.y)
                p_max = max(ent.points, key=lambda p: p.y)
            return (p_min, p_max)
        return None

    a, b = resolved[0], resolved[1]
    if isinstance(a, (Circle, Arc)) and isinstance(b, (Circle, Arc)):
        return (a.center, b.center)
    if isinstance(a, Segment) and isinstance(b, Segment):
        ax, ay = a.p2.x - a.p1.x, a.p2.y - a.p1.y
        bx, by = b.p2.x - b.p1.x, b.p2.y - b.p1.y
        la = math.hypot(ax, ay)
        lb = math.hypot(bx, by)
        if la > 1e-6 and lb > 1e-6:
            cos_ang = abs((ax * bx + ay * by) / (la * lb))
            if cos_ang >= 0.978:  # roughly parallel (<= 12 deg)
                mid_a = Point(x=0.5 * (a.p1.x + a.p2.x), y=0.5 * (a.p1.y + a.p2.y))
                foot_b = _project_point_onto_segment(mid_a, b, clamp=True)
                foot_a = _project_point_onto_segment(foot_b, a, clamp=True)
                return (foot_a, foot_b)
    if isinstance(a, (Circle, Arc)) and isinstance(b, Segment):
        return (a.center, _project_point_onto_segment(a.center, b, clamp=True))
    if isinstance(a, Segment) and isinstance(b, (Circle, Arc)):
        return (_project_point_onto_segment(b.center, a, clamp=True), b.center)

    pts_a = _entity_anchor_points(a)
    pts_b = _entity_anchor_points(b)
    if not pts_a or not pts_b:
        return None
    best: tuple[float, Point, Point] | None = None
    for pa in pts_a:
        for pb in pts_b:
            d = math.hypot(pa.x - pb.x, pa.y - pb.y)
            if best is None or d < best[0]:
                best = (d, pa, pb)
    return (best[1], best[2]) if best is not None else None


def resolve_dimension_endpoints(ir: CadIR | None, entity: DimensionEntity) -> tuple[Point, Point]:
    """Return associative ``(p1, p2)`` when ``entity.refs`` resolve, else stored endpoints."""
    if ir is not None and getattr(entity, "refs", None):
        computed = compute_dimension_points_from_refs(ir, entity.kind, list(entity.refs))
        if computed is not None:
            return computed
    return (entity.p1, entity.p2)


def sync_associative_dimensions(ir: CadIR) -> int:
    """Refresh stored ``p1``/``p2`` on every associative ``DimensionEntity`` in ``ir``."""
    updated = 0
    for ent in ir.entities:
        if isinstance(ent, DimensionEntity) and ent.refs:
            computed = compute_dimension_points_from_refs(ir, ent.kind, list(ent.refs))
            if computed is not None:
                ent.p1, ent.p2 = computed
                updated += 1
    return updated


def dimension_arrows(
    entity: DimensionEntity, scale: float | None, *, ir: CadIR | None = None
) -> list[list[tuple[float, float]]]:
    """SVG convenience wrapper: arrows in IR pixel space."""
    p1, p2 = resolve_dimension_endpoints(ir, entity)
    return dimension_arrows_for_points((p1.x, p1.y), (p2.x, p2.y), entity.kind, arrow_len_px(scale))


def dimension_label(entity: DimensionEntity) -> str:
    """Display text with the Ø/R kind prefix applied when the raw text
    doesn't already carry it (manual entry may type either the bare number
    or the full annotation)."""
    base = entity.text or ("" if entity.value_mm is None else _fmt(entity.value_mm))
    if not base:
        return ""
    upper = base.upper()
    if entity.kind == "diameter" and "⌀" not in base and "Ø" not in upper:
        return f"⌀{base}"
    if entity.kind == "radial" and not upper.lstrip().startswith("R"):
        return f"R{base}"
    return base


def _fmt(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")
