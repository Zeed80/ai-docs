"""Deterministic Engineer-Constructor geometric coordination for 2D CadIR.

Transforms raw vectorized primitives into a mathematically coordinated CAD drawing:
1. Coaxial bilateral symmetry & vertical shoulder snapping on stepped shafts/parts.
2. Circular section regularization (А-А, Б-Б) and instrument bubble centering.
3. GOST 2.307 DimensionEntity promotion, extension-line overhang trimming, and
   arrowhead synthesis from preserved SVG markers (dimension, section, flow).
4. Collinear pipe/bus alignment and ink-supported micro-gap bridging on schemes.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import cv2
import numpy as np

from app.ai.cad_ir.dim_render import arrow_triangle
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    HatchRegion,
    Point,
    Polyline,
    Segment,
    TextEntity,
)

_DIM_LABEL_RE = re.compile(
    r"^\s*(?:[Øø⌀RRMМS□±]?\s*\d+(?:[.,]\d+)?)"
    r"(?:\s*[×xX]\s*\d+(?:[.,]\d+)?°?|\s*°|\s*(?:max|min)|"
    r"\s*[-+]?\d*[a-zA-Zа-яА-Я]\d*(?:[-–]\d+[a-zA-Zа-яА-Я])?|\s*\([^)]{1,8}\))*\s*$",
    re.IGNORECASE,
)

_NOMINAL_RE = re.compile(r"(\d+(?:[.,]\d+)?)")
_STANDARD_ANGLES = (0.0, 30.0, 45.0, 60.0, 90.0, 120.0, 135.0, 150.0)


@dataclass
class CoordinatorReport:
    symmetric_steps: int = 0
    shoulders_coordinated: int = 0
    dimensions_promoted: int = 0
    extension_lines_trimmed: int = 0
    arrows_emitted: int = 0
    collinear_pipes_bridged: int = 0
    circles_regularized: int = 0


def _parse_nominal_mm(text: str) -> float | None:
    m = _NOMINAL_RE.search(text or "")
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", "."))
        return val if val > 0 else None
    except ValueError:
        return None


def _infer_dim_kind(text: str) -> str:
    t = (text or "").strip()
    if t.startswith(("Ø", "ø", "⌀")):
        return "diameter"
    if re.match(r"^R\s*\d", t):
        return "radial"
    return "linear"


def _seg_marker(ent: Entity, prefix: str) -> str | None:
    for ev in getattr(ent, "evidence", None) or ():
        if isinstance(ev, str) and ev.startswith(prefix):
            return ev.split(":", 1)[1] if ":" in ev else "dim_arrow"
    return None


def _strip_markers(ent: Entity) -> None:
    ev = getattr(ent, "evidence", None)
    if ev:
        ent.evidence = [
            item
            for item in ev
            if not (
                isinstance(item, str)
                and (item.startswith("marker_start:") or item.startswith("marker_end:"))
            )
        ]


def _explode_stepped_shaft_polylines(ir: CadIR, y_axis: float) -> None:
    """Explode closed axis-straddling stepped shaft contour polylines into Segments
    so coaxial symmetry and vertical shoulder coordination act cleanly on each edge."""
    new_entities: list[Entity] = []
    for ent in ir.entities:
        if (
            isinstance(ent, Polyline)
            and ent.closed
            and ent.line_class in ("contour", "thin")
            and len(ent.points) >= 12
        ):
            xs = [p.x for p in ent.points]
            ys = [p.y for p in ent.points]
            span_x = max(xs) - min(xs)
            span_y = max(ys) - min(ys)
            if (
                span_x >= ir.source.image_width * 0.25
                and min(ys) < y_axis - 10.0
                and max(ys) > y_axis + 10.0
                and span_y <= ir.source.image_height * 0.55
            ):
                # Check that >= 70% of edges are axis-aligned (stepped shaft profile)
                pts = ent.points
                n = len(pts)
                ortho = 0
                for i in range(n):
                    a, b = pts[i], pts[(i + 1) % n]
                    if abs(a.x - b.x) <= 2.5 or abs(a.y - b.y) <= 2.5:
                        ortho += 1
                if ortho / max(1, n) >= 0.65:
                    for i in range(n):
                        a, b = pts[i], pts[(i + 1) % n]
                        if math.hypot(b.x - a.x, b.y - a.y) < 1.0:
                            continue
                        new_entities.append(
                            Segment(
                                p1=Point(x=a.x, y=a.y),
                                p2=Point(x=b.x, y=b.y),
                                line_class=ent.line_class,
                                width_class=ent.width_class,
                                confidence=ent.confidence,
                                origin=ent.origin,
                                assurance="constraint_validated",
                            )
                        )
                    continue
        new_entities.append(ent)
    ir.entities = new_entities


def _coordinate_coaxial_symmetry(ir: CadIR, report: CoordinatorReport) -> None:
    """Enforce exact bilateral symmetry around the primary horizontal shaft centerline."""
    w = float(ir.source.image_width)
    h_axes: list[Segment] = [
        e
        for e in ir.entities
        if isinstance(e, Segment)
        and e.line_class == "axis"
        and abs(e.p2.y - e.p1.y) <= 2.5
        and abs(e.p2.x - e.p1.x) >= 0.22 * w
    ]
    if not h_axes:
        return
    main_axis = max(h_axes, key=lambda s: abs(s.p2.x - s.p1.x))
    y_axis = round(0.5 * (main_axis.p1.y + main_axis.p2.y), 1)
    main_axis.p1 = Point(x=main_axis.p1.x, y=y_axis)
    main_axis.p2 = Point(x=main_axis.p2.x, y=y_axis)
    ax_x0 = min(main_axis.p1.x, main_axis.p2.x) - 12.0
    ax_x1 = max(main_axis.p1.x, main_axis.p2.x) + 12.0

    _explode_stepped_shaft_polylines(ir, y_axis)

    # Collect horizontal contour segments straddling the axis X-range.
    top_segs: list[Segment] = []
    bot_segs: list[Segment] = []
    for e in ir.entities:
        if not isinstance(e, Segment) or e.line_class != "contour":
            continue
        if abs(e.p2.y - e.p1.y) > 2.5:
            continue
        x0, x1 = min(e.p1.x, e.p2.x), max(e.p1.x, e.p2.x)
        if x1 - x0 < 8.0 or x1 < ax_x0 or x0 > ax_x1:
            continue
        my = 0.5 * (e.p1.y + e.p2.y)
        if 6.0 <= y_axis - my <= 260.0:
            top_segs.append(e)
        elif 6.0 <= my - y_axis <= 260.0:
            bot_segs.append(e)

    # Pair top/bottom spans with overlapping X intervals and equalize their radii around y_axis.
    used_bot: set[str] = set()
    step_radii_by_x: list[tuple[float, float, float]] = []  # (x0, x1, radius)
    for tseg in top_segs:
        tx0, tx1 = min(tseg.p1.x, tseg.p2.x), max(tseg.p1.x, tseg.p2.x)
        ty = 0.5 * (tseg.p1.y + tseg.p2.y)
        dt = y_axis - ty
        best: tuple[float, Segment] | None = None
        for bseg in bot_segs:
            if bseg.id in used_bot:
                continue
            bx0, bx1 = min(bseg.p1.x, bseg.p2.x), max(bseg.p1.x, bseg.p2.x)
            ov = min(tx1, bx1) - max(tx0, bx0)
            min_len = min(tx1 - tx0, bx1 - bx0)
            if ov < max(6.0, 0.5 * min_len):
                continue
            by = 0.5 * (bseg.p1.y + bseg.p2.y)
            db = by - y_axis
            avg_r = 0.5 * (dt + db)
            diff = abs(dt - db)
            if diff <= max(9.0, 0.12 * avg_r) and (best is None or diff < best[0]):
                best = (diff, bseg)
        if best is not None:
            bseg = best[1]
            used_bot.add(bseg.id)
            by = 0.5 * (bseg.p1.y + bseg.p2.y)
            r_eq = round(0.5 * ((y_axis - ty) + (by - y_axis)), 1)
            y_top = round(y_axis - r_eq, 1)
            y_bot = round(y_axis + r_eq, 1)
            tseg.p1 = Point(x=tseg.p1.x, y=y_top)
            tseg.p2 = Point(x=tseg.p2.x, y=y_top)
            bseg.p1 = Point(x=bseg.p1.x, y=y_bot)
            bseg.p2 = Point(x=bseg.p2.x, y=y_bot)
            step_radii_by_x.append(
                (
                    min(tx0, min(bseg.p1.x, bseg.p2.x)),
                    max(tx1, max(bseg.p1.x, bseg.p2.x)),
                    r_eq,
                )
            )
            report.symmetric_steps += 1

    # Snap vertical shoulder segments crossing y_axis to exact step endpoints.
    if step_radii_by_x:
        step_xs: list[float] = []
        for x0, x1, _r in step_radii_by_x:
            step_xs.extend([x0, x1])
        for e in ir.entities:
            if not isinstance(e, Segment) or e.line_class != "contour":
                continue
            if abs(e.p2.x - e.p1.x) > 2.5:
                continue
            mx = 0.5 * (e.p1.x + e.p2.x)
            y0, y1 = min(e.p1.y, e.p2.y), max(e.p1.y, e.p2.y)
            if not (y0 < y_axis - 5.0 and y1 > y_axis + 5.0):
                continue
            near_x = min(step_xs, key=lambda sx: abs(sx - mx))
            if abs(near_x - mx) > 4.5:
                continue
            adj_radii = [
                r
                for sx0, sx1, r in step_radii_by_x
                if abs(sx0 - near_x) <= 5.0 or abs(sx1 - near_x) <= 5.0
            ]
            if not adj_radii:
                continue
            r_max = max(adj_radii)
            ny0 = round(y_axis - r_max, 1)
            ny1 = round(y_axis + r_max, 1)
            # Only snap if existing vertical line is roughly matching the shoulder height
            if abs((y_axis - y0) - r_max) <= 12.0 and abs((y1 - y_axis) - r_max) <= 12.0:
                e.p1 = Point(x=round(near_x, 1), y=ny0)
                e.p2 = Point(x=round(near_x, 1), y=ny1)
                report.shoulders_coordinated += 1

    # Center keyway / slot closed polylines symmetrically on y_axis.
    for e in ir.entities:
        if isinstance(e, Polyline) and e.closed and len(e.points) >= 6:
            ys = [p.y for p in e.points]
            xs = [p.x for p in e.points]
            if min(xs) >= ax_x0 and max(xs) <= ax_x1:
                ymid = 0.5 * (min(ys) + max(ys))
                half_h = 0.5 * (max(ys) - min(ys))
                if 4.0 <= half_h <= 45.0 and 0.3 < abs(ymid - y_axis) <= 5.0:
                    dy = y_axis - ymid
                    e.points = [Point(x=p.x, y=round(p.y + dy, 1)) for p in e.points]


def _regularize_circular_sections_and_bubbles(ir: CadIR, report: CoordinatorReport) -> None:
    """Snap circular section HatchRegions to exact concentric arcs and center instrument tags."""
    h_axes = [
        e
        for e in ir.entities
        if isinstance(e, Segment) and e.line_class == "axis" and abs(e.p2.y - e.p1.y) <= 2.5
    ]
    v_axes = [
        e
        for e in ir.entities
        if isinstance(e, Segment) and e.line_class == "axis" and abs(e.p2.x - e.p1.x) <= 2.5
    ]
    intersections: list[tuple[float, float]] = []
    for ha in h_axes:
        hy = 0.5 * (ha.p1.y + ha.p2.y)
        hx0, hx1 = min(ha.p1.x, ha.p2.x), max(ha.p1.x, ha.p2.x)
        for va in v_axes:
            vx = 0.5 * (va.p1.x + va.p2.x)
            vy0, vy1 = min(va.p1.y, va.p2.y), max(va.p1.y, va.p2.y)
            if hx0 - 4.0 <= vx <= hx1 + 4.0 and vy0 - 4.0 <= hy <= vy1 + 4.0:
                intersections.append((vx, hy))

    # Snap outer circular vertices of HatchRegion to exact circle around axis intersection.
    for e in ir.entities:
        if not isinstance(e, HatchRegion) or len(e.boundary) < 12:
            continue
        xs = [p.x for p in e.boundary]
        ys = [p.y for p in e.boundary]
        bx0, bx1, by0, by1 = min(xs), max(xs), min(ys), max(ys)
        center = next(
            ((cx, cy) for cx, cy in intersections if bx0 <= cx <= bx1 and by0 <= cy <= by1),
            None,
        )
        if center is None:
            continue
        cx, cy = center
        radii = [math.hypot(p.x - cx, p.y - cy) for p in e.boundary]
        r_med = float(np.median(radii))
        if r_med < 15.0:
            continue
        on_arc = [r for r in radii if abs(r - r_med) <= max(4.0, 0.08 * r_med)]
        if len(on_arc) < max(8, int(0.6 * len(radii))):
            continue
        r_exact = round(float(np.median(on_arc)), 1)
        updated_pts: list[Point] = []
        for p, r in zip(e.boundary, radii, strict=False):
            if abs(r - r_exact) <= max(4.0, 0.08 * r_exact) and r > 1e-3:
                ang = math.atan2(p.y - cy, p.x - cx)
                updated_pts.append(
                    Point(
                        x=round(cx + r_exact * math.cos(ang), 1),
                        y=round(cy + r_exact * math.sin(ang), 1),
                    )
                )
            else:
                updated_pts.append(p)
        e.boundary = updated_pts
        report.circles_regularized += 1

    # Center short 1-4 char instrument tags (ПИ, ПУ, КИП, IV) inside Circle bubbles.
    circles = [e for e in ir.entities if isinstance(e, Circle) and 10.0 <= e.radius <= 60.0]
    for txt in ir.entities:
        if not isinstance(txt, TextEntity):
            continue
        val = (txt.text or "").strip()
        if not (1 <= len(val) <= 4):
            continue
        for c in circles:
            if (
                math.hypot(txt.position.x - c.center.x, txt.position.y - c.center.y)
                <= c.radius * 0.7
            ):
                txt.position = Point(
                    x=round(c.center.x, 1),
                    y=round(c.center.y + 0.32 * txt.height, 1),
                )
                txt.anchor = "middle"
                break


def _promote_dimensions_and_arrows(
    ir: CadIR, ink_mask: np.ndarray | None, report: CoordinatorReport
) -> None:
    """Promote marker-tagged dimension lines + labels to DimensionEntity, trim extension lines,
    and synthesize closed triangle arrowheads for remaining one-sided marker lines."""
    segments = [e for e in ir.entities if isinstance(e, Segment)]
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    thin_segs = [s for s in segments if s.line_class in ("thin", "dim") and s.width_class == "thin"]

    consumed_ids: set[str] = set()
    new_dims: list[DimensionEntity] = []
    new_arrows: list[Polyline] = []

    for seg in segments:
        if seg.id in consumed_ids:
            continue
        ms = _seg_marker(seg, "marker_start:")
        me = _seg_marker(seg, "marker_end:")
        if not (ms and me):
            continue
        dx = abs(seg.p2.x - seg.p1.x)
        dy = abs(seg.p2.y - seg.p1.y)
        is_h = dy <= 2.5 and dx >= 10.0
        is_v = dx <= 2.5 and dy >= 10.0
        if not (is_h or is_v):
            continue

        # Find best matching dimension TextEntity near the segment.
        best_txt: tuple[float, TextEntity] | None = None
        if is_h:
            lo, hi = min(seg.p1.x, seg.p2.x), max(seg.p1.x, seg.p2.x)
            y_dim = 0.5 * (seg.p1.y + seg.p2.y)
            mid_x = 0.5 * (lo + hi)
            for txt in texts:
                if txt.id in consumed_ids:
                    continue
                val = (txt.text or "").strip()
                if not val or not _DIM_LABEL_RE.match(val):
                    continue
                if abs(txt.rotation) > 25.0:
                    continue
                if not (lo - 28.0 <= txt.position.x <= hi + 28.0):
                    continue
                perp = abs(txt.position.y - y_dim)
                if perp > max(22.0, txt.height * 1.9):
                    continue
                score = perp + 0.15 * abs(txt.position.x - mid_x)
                if best_txt is None or score < best_txt[0]:
                    best_txt = (score, txt)
        else:
            lo, hi = min(seg.p1.y, seg.p2.y), max(seg.p1.y, seg.p2.y)
            x_dim = 0.5 * (seg.p1.x + seg.p2.x)
            mid_y = 0.5 * (lo + hi)
            for txt in texts:
                if txt.id in consumed_ids:
                    continue
                val = (txt.text or "").strip()
                if not val or not _DIM_LABEL_RE.match(val):
                    continue
                if not (lo - 28.0 <= txt.position.y <= hi + 28.0):
                    continue
                perp = abs(txt.position.x - x_dim)
                if perp > max(24.0, txt.height * 2.0):
                    continue
                score = perp + 0.15 * abs(txt.position.y - mid_y)
                if best_txt is None or score < best_txt[0]:
                    best_txt = (score, txt)

        if best_txt is None:
            continue

        txt = best_txt[1]
        p1, p2 = seg.p1, seg.p2
        # Snap dimension endpoints onto perpendicular extension lines & trim ГОСТ +3.5px overhang.
        if is_h:
            y_dim = round(0.5 * (p1.y + p2.y), 1)
            x_a, x_b = min(p1.x, p2.x), max(p1.x, p2.x)
            for end_idx, end_x in enumerate((x_a, x_b)):
                for ext in thin_segs:
                    if ext.id == seg.id or ext.id in consumed_ids:
                        continue
                    if abs(ext.p2.x - ext.p1.x) > 2.5:
                        continue
                    ex = 0.5 * (ext.p1.x + ext.p2.x)
                    if abs(ex - end_x) > 4.5:
                        continue
                    ey0, ey1 = min(ext.p1.y, ext.p2.y), max(ext.p1.y, ext.p2.y)
                    if not (ey0 - 6.0 <= y_dim <= ey1 + 6.0):
                        continue
                    if end_idx == 0:
                        x_a = round(ex, 1)
                    else:
                        x_b = round(ex, 1)
                    # Trim far overhang past y_dim to exact 3.5 px
                    if abs(ey0 - y_dim) < abs(ey1 - y_dim) and abs(ey0 - y_dim) <= 20.0:
                        new_ey0 = round(y_dim - 3.5, 1)
                        if ext.p1.y <= ext.p2.y:
                            ext.p1 = Point(x=round(ex, 1), y=new_ey0)
                            ext.p2 = Point(x=round(ex, 1), y=ext.p2.y)
                        else:
                            ext.p2 = Point(x=round(ex, 1), y=new_ey0)
                            ext.p1 = Point(x=round(ex, 1), y=ext.p1.y)
                        report.extension_lines_trimmed += 1
                    elif abs(ey1 - y_dim) <= 20.0:
                        new_ey1 = round(y_dim + 3.5, 1)
                        if ext.p1.y >= ext.p2.y:
                            ext.p1 = Point(x=round(ex, 1), y=new_ey1)
                            ext.p2 = Point(x=round(ex, 1), y=ext.p2.y)
                        else:
                            ext.p2 = Point(x=round(ex, 1), y=new_ey1)
                            ext.p1 = Point(x=round(ex, 1), y=ext.p1.y)
                        report.extension_lines_trimmed += 1
                    break
            p1, p2 = Point(x=x_a, y=y_dim), Point(x=x_b, y=y_dim)
        else:
            x_dim = round(0.5 * (p1.x + p2.x), 1)
            y_a, y_b = min(p1.y, p2.y), max(p1.y, p2.y)
            p1, p2 = Point(x=x_dim, y=y_a), Point(x=x_dim, y=y_b)

        val_text = txt.text.strip()
        new_dims.append(
            DimensionEntity(
                kind=_infer_dim_kind(val_text),
                p1=p1,
                p2=p2,
                text=val_text,
                value_mm=_parse_nominal_mm(val_text),
                line_class="dim",
                width_class="thin",
                confidence=max(seg.confidence, txt.confidence),
                origin=txt.origin,
                assurance="constraint_validated",
            )
        )
        consumed_ids.add(seg.id)
        consumed_ids.add(txt.id)
        report.dimensions_promoted += 1

    # Emit closed arrowhead triangles for any remaining marker-tagged Segments or Polylines,
    # gated by segment length, local raster ink support, and non-duplication.
    existing_arrow_tips: list[tuple[float, float]] = []
    for dim in new_dims:
        existing_arrow_tips.append((dim.p1.x, dim.p1.y))
        existing_arrow_tips.append((dim.p2.x, dim.p2.y))
    has_ink_map = ink_mask is not None and ink_mask.size > 1 and bool(ink_mask.any())
    ih, iw = ink_mask.shape[:2] if has_ink_map and ink_mask is not None else (0, 0)

    def _tip_allowed(tip: tuple[float, float]) -> bool:
        tx, ty = tip
        if any(math.hypot(tx - ex, ty - ey) <= 5.0 for ex, ey in existing_arrow_tips):
            return False
        if has_ink_map and ink_mask is not None:
            ix, iy = int(round(tx)), int(round(ty))
            x0, x1 = max(0, ix - 6), min(iw, ix + 7)
            y0, y1 = max(0, iy - 6), min(ih, iy + 7)
            if x1 <= x0 or y1 <= y0:
                return False
            if float(ink_mask[y0:y1, x0:x1].mean()) < 0.12:
                return False
        return True

    for ent in ir.entities:
        if ent.id in consumed_ids:
            continue
        ms = _seg_marker(ent, "marker_start:")
        me = _seg_marker(ent, "marker_end:")
        if not (ms or me):
            continue
        pts: list[tuple[float, float]] = []
        if isinstance(ent, Segment):
            pts = [(ent.p1.x, ent.p1.y), (ent.p2.x, ent.p2.y)]
        elif isinstance(ent, Polyline) and len(ent.points) >= 2:
            pts = [(p.x, p.y) for p in ent.points]
        if len(pts) < 2:
            continue

        if ms:
            dx, dy = pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]
            if math.hypot(dx, dy) >= 10.0 and _tip_allowed(pts[0]):
                alen = 11.0 if ms == "section_arrow" else 8.0
                tri = arrow_triangle(pts[0], (dx, dy), alen)
                new_arrows.append(
                    Polyline(
                        points=[Point(x=round(x, 1), y=round(y, 1)) for x, y in tri],
                        closed=True,
                        line_class="contour" if ms == "section_arrow" else ent.line_class,
                        width_class="main" if ms == "section_arrow" else "thin",
                        origin=ent.origin,
                        assurance="constraint_validated",
                    )
                )
                existing_arrow_tips.append(pts[0])
                report.arrows_emitted += 1
        if me:
            dx, dy = pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]
            if math.hypot(dx, dy) >= 10.0 and _tip_allowed(pts[-1]):
                alen = 11.0 if me == "section_arrow" else 8.0
                tri = arrow_triangle(pts[-1], (dx, dy), alen)
                new_arrows.append(
                    Polyline(
                        points=[Point(x=round(x, 1), y=round(y, 1)) for x, y in tri],
                        closed=True,
                        line_class="contour" if me == "section_arrow" else ent.line_class,
                        width_class="main" if me == "section_arrow" else "thin",
                        origin=ent.origin,
                        assurance="constraint_validated",
                    )
                )
                existing_arrow_tips.append(pts[-1])
                report.arrows_emitted += 1
        _strip_markers(ent)

    if consumed_ids or new_dims or new_arrows:
        ir.entities = [e for e in ir.entities if e.id not in consumed_ids] + new_dims + new_arrows


def _bridge_collinear_pipes(
    ir: CadIR,
    ink_mask: np.ndarray,
    report: CoordinatorReport,
) -> None:
    """Merge collinear segments separated by small ink-supported gaps on schemes/piping."""
    h, w = ink_mask.shape[:2]
    segs = [
        e for e in ir.entities if isinstance(e, Segment) and e.line_class in ("contour", "thin")
    ]
    if len(segs) < 2:
        return

    def _std_angle(s: Segment) -> float | None:
        ang = math.degrees(math.atan2(s.p2.y - s.p1.y, s.p2.x - s.p1.x)) % 180.0
        for std in _STANDARD_ANGLES:
            diff = min(abs(ang - std), 180.0 - abs(ang - std))
            if diff <= 3.0:
                return std
        return None

    by_key: dict[tuple[str, float], list[Segment]] = {}
    for s in segs:
        if math.hypot(s.p2.x - s.p1.x, s.p2.y - s.p1.y) < 10.0:
            continue
        ang = _std_angle(s)
        if ang is not None:
            by_key.setdefault((s.line_class, ang), []).append(s)

    removed: set[str] = set()
    for (_lcls, ang), group in by_key.items():
        if len(group) < 2:
            continue
        rad = math.radians(ang)
        ux, uy = math.cos(rad), math.sin(rad)
        nx, ny = -uy, ux

        items: list[tuple[float, float, float, Segment]] = []
        for s in group:
            t1 = s.p1.x * ux + s.p1.y * uy
            t2 = s.p2.x * ux + s.p2.y * uy
            d = 0.5 * ((s.p1.x + s.p2.x) * nx + (s.p1.y + s.p2.y) * ny)
            items.append((d, min(t1, t2), max(t1, t2), s))
        items.sort(key=lambda item: (round(item[0] / 3.0), item[1]))

        i = 0
        while i < len(items):
            d_i, lo_i, hi_i, s_i = items[i]
            if s_i.id in removed:
                i += 1
                continue
            j = i + 1
            while j < len(items):
                d_j, lo_j, hi_j, s_j = items[j]
                if s_j.id in removed:
                    j += 1
                    continue
                if abs(d_j - d_i) > 3.0:
                    if d_j - d_i > 6.0:
                        break
                    j += 1
                    continue
                gap = lo_j - hi_i
                if 1.0 <= gap <= 16.0:
                    # Verify source raster ink bridges the gap (>= 55% ink support).
                    d_avg = 0.5 * (d_i + d_j)
                    n_samples = max(4, int(math.ceil(gap)))
                    hits = 0
                    for k in range(n_samples):
                        t = hi_i + (k + 0.5) / n_samples * gap
                        px = int(round(t * ux + d_avg * nx))
                        py = int(round(t * uy + d_avg * ny))
                        x0, x1 = max(0, px - 2), min(w, px + 3)
                        y0, y1 = max(0, py - 2), min(h, py + 3)
                        if x1 > x0 and y1 > y0 and ink_mask[y0:y1, x0:x1].any():
                            hits += 1
                    if hits / n_samples >= 0.55:
                        lo_new = min(lo_i, lo_j)
                        hi_new = max(hi_i, hi_j)
                        s_i.p1 = Point(
                            x=round(lo_new * ux + d_avg * nx, 1),
                            y=round(lo_new * uy + d_avg * ny, 1),
                        )
                        s_i.p2 = Point(
                            x=round(hi_new * ux + d_avg * nx, 1),
                            y=round(hi_new * uy + d_avg * ny, 1),
                        )
                        hi_i = hi_new
                        d_i = d_avg
                        removed.add(s_j.id)
                        report.collinear_pipes_bridged += 1
                j += 1
            i += 1

    if removed:
        ir.entities = [e for e in ir.entities if e.id not in removed]


def coordinate_engineering_geometry(
    ir: CadIR,
    cleaned_png: bytes,
    *,
    sheet_class: str = "auto",
) -> CoordinatorReport:
    """Apply deterministic Engineer-Constructor geometric laws to a 2D CadIR."""
    report = CoordinatorReport()
    arr = np.frombuffer(cleaned_png, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    ink_mask = (gray < 205) if gray is not None else np.zeros((1, 1), dtype=bool)

    if sheet_class in ("auto", "mechanical_detail", "mechanical_assembly"):
        _coordinate_coaxial_symmetry(ir, report)
    _regularize_circular_sections_and_bubbles(ir, report)
    _promote_dimensions_and_arrows(ir, ink_mask if gray is not None else None, report)
    if gray is not None:
        _bridge_collinear_pipes(ir, ink_mask, report)
    return report


def _bind_promoted_dimensions_to_contour(ir: CadIR) -> int:
    """Bind floating witness-line ``DimensionEntity`` items to contour ``refs`` and calibrate scale."""
    from app.ai.cad_ir.dim_render import sync_associative_dimensions
    from app.ai.cad_ir.schema import Arc

    contours = [
        e
        for e in ir.entities
        if not getattr(e, "construction", False)
        and getattr(e, "line_class", "contour") in ("contour", "hidden", "thin")
    ]
    seg_contours = [e for e in contours if isinstance(e, Segment)]
    circ_contours = [e for e in contours if isinstance(e, (Circle, Arc))]

    bound_count = 0
    for ent in ir.entities:
        if not isinstance(ent, DimensionEntity) or ent.refs:
            continue
        dx = ent.p2.x - ent.p1.x
        dy = ent.p2.y - ent.p1.y
        span = math.hypot(dx, dy)
        if span < 2.0:
            continue

        if ent.kind in ("diameter", "radial") and circ_contours:
            mid_x = 0.5 * (ent.p1.x + ent.p2.x)
            mid_y = 0.5 * (ent.p1.y + ent.p2.y)
            best_c: Circle | Arc | None = None
            best_score = 1e9
            for c in circ_contours:
                target_span = 2.0 * c.radius if ent.kind == "diameter" else c.radius
                span_err = abs(target_span - span)
                center_dist = math.hypot(c.center.x - mid_x, c.center.y - mid_y)
                if span_err <= max(10.0, 0.12 * span) and center_dist <= max(80.0, 2.5 * c.radius):
                    score = span_err * 3.0 + center_dist
                    if score < best_score:
                        best_score = score
                        best_c = c
            if best_c is not None:
                ent.refs = [best_c.id]
                bound_count += 1
                continue

        # Linear dimension: project p1 and p2 along witness-line normal onto two parallel segments
        ux, uy = dx / span, dy / span
        nx, ny = -uy, ux

        def _find_witness_seg(px: float, py: float) -> list[tuple[float, float, Segment]]:
            hits: list[tuple[float, float, Segment]] = []
            for seg in seg_contours:
                sx = seg.p2.x - seg.p1.x
                sy = seg.p2.y - seg.p1.y
                sl = math.hypot(sx, sy)
                if sl < 4.0:
                    continue
                # Segment should be roughly perpendicular to dimension vector u
                if abs((sx * ux + sy * uy) / sl) > 0.25:
                    continue
                # Distance along u from (px, py) to segment midpoint
                mx = 0.5 * (seg.p1.x + seg.p2.x)
                my = 0.5 * (seg.p1.y + seg.p2.y)
                du = abs((mx - px) * ux + (my - py) * uy)
                if du > 6.0:
                    continue
                dn = (mx - px) * nx + (my - py) * ny
                if abs(dn) <= 220.0:
                    hits.append((du, dn, seg))
            hits.sort(key=lambda item: (item[0], abs(item[1])))
            return hits

        cands_1 = _find_witness_seg(ent.p1.x, ent.p1.y)
        cands_2 = _find_witness_seg(ent.p2.x, ent.p2.y)
        best_pair: tuple[float, Segment, Segment] | None = None
        for du1, dn1, s1 in cands_1[:6]:
            for du2, dn2, s2 in cands_2[:6]:
                if s1.id == s2.id:
                    continue
                # Both segments should lie on the same side of the dimension line (or very close)
                if dn1 * dn2 < 0 and min(abs(dn1), abs(dn2)) > 16.0:
                    continue
                score = du1 + du2 + 0.25 * abs(dn1 - dn2) + 0.05 * (abs(dn1) + abs(dn2))
                if best_pair is None or score < best_pair[0]:
                    best_pair = (score, s1, s2)
        if best_pair is not None:
            ent.refs = [best_pair[1].id, best_pair[2].id]
            bound_count += 1

    sync_associative_dimensions(ir)

    # Calibrate ir.scale from bound associative dimensions when not manually locked
    if ir.scale_source != "manual":
        ratios: list[float] = []
        for ent in ir.entities:
            if not isinstance(ent, DimensionEntity) or not ent.refs:
                continue
            val_mm = ent.value_mm or _parse_nominal_mm(ent.text)
            if val_mm is None or val_mm <= 0:
                continue
            sp = math.hypot(ent.p2.x - ent.p1.x, ent.p2.y - ent.p1.y)
            if sp > 2.0:
                ratio = val_mm / sp
                if 0.01 <= ratio <= 20.0:
                    ratios.append(ratio)
        if ratios:
            ir.scale = round(float(np.median(ratios)), 6)
            ir.scale_source = "associative_dimensions"

    return bound_count


def run_selective_snap(
    ir: CadIR,
    cleaned_png: bytes | None = None,
    *,
    ops: tuple[str, ...] | list[str] = ("symmetry", "orthogonal", "circles", "dimensions"),
    bbox_px: list[float] | tuple[float, ...] | None = None,
) -> dict[str, int]:
    """Run selected Engineer-Constructor snapping passes on demand (P8.4 ``ir.snap``)."""
    from app.ai.cad_ir.dim_render import sync_associative_dimensions

    wanted = {str(o).strip().lower() for o in ops if str(o).strip()}
    report = CoordinatorReport()

    ink_mask: np.ndarray | None = None
    if cleaned_png:
        arr = np.frombuffer(cleaned_png, dtype=np.uint8)
        gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if gray is not None:
            ink_mask = gray < 205

    # Optional bbox scoping: temporarily partition entities outside bbox_px
    outside_entities: list[Entity] = []
    if bbox_px and len(bbox_px) >= 4:
        x0, y0, x1, y1 = (
            float(bbox_px[0]),
            float(bbox_px[1]),
            float(bbox_px[2]),
            float(bbox_px[3]),
        )

        def _inside(ent: Entity) -> bool:
            if isinstance(ent, Segment):
                mx, my = 0.5 * (ent.p1.x + ent.p2.x), 0.5 * (ent.p1.y + ent.p2.y)
                return x0 <= mx <= x1 and y0 <= my <= y1
            if isinstance(ent, Circle):
                return x0 <= ent.center.x <= x1 and y0 <= ent.center.y <= y1
            if isinstance(ent, TextEntity):
                return x0 <= ent.position.x <= x1 and y0 <= ent.position.y <= y1
            if isinstance(ent, Polyline) and ent.points:
                mx = sum(p.x for p in ent.points) / len(ent.points)
                my = sum(p.y for p in ent.points) / len(ent.points)
                return x0 <= mx <= x1 and y0 <= my <= y1
            return True

        inside_entities: list[Entity] = []
        for ent in ir.entities:
            if _inside(ent):
                inside_entities.append(ent)
            else:
                outside_entities.append(ent)
        ir.entities = inside_entities

    ortho_snapped = 0
    if "orthogonal" in wanted or "tangent" in wanted:
        for ent in ir.entities:
            if isinstance(ent, Segment):
                dx = ent.p2.x - ent.p1.x
                dy = ent.p2.y - ent.p1.y
                length = math.hypot(dx, dy)
                if length < 1e-3:
                    continue
                ang = abs(math.degrees(math.atan2(dy, dx))) % 180.0
                if ang <= 2.5 or ang >= 177.5:
                    ym = 0.5 * (ent.p1.y + ent.p2.y)
                    ent.p1.y = ym
                    ent.p2.y = ym
                    ortho_snapped += 1
                elif abs(ang - 90.0) <= 2.5:
                    xm = 0.5 * (ent.p1.x + ent.p2.x)
                    ent.p1.x = xm
                    ent.p2.x = xm
                    ortho_snapped += 1
        if ink_mask is not None:
            _bridge_collinear_pipes(ir, ink_mask, report)

    if "symmetry" in wanted:
        _coordinate_coaxial_symmetry(ir, report)
    if "circles" in wanted:
        _regularize_circular_sections_and_bubbles(ir, report)
    dims_bound = 0
    if "dimensions" in wanted:
        _promote_dimensions_and_arrows(ir, ink_mask, report)
        dims_bound = _bind_promoted_dimensions_to_contour(ir)

    if outside_entities:
        ir.entities = outside_entities + ir.entities

    dims_synced = sync_associative_dimensions(ir)
    return {
        "symmetric_steps": report.symmetric_steps,
        "shoulders_coordinated": report.shoulders_coordinated,
        "orthogonal_snapped": ortho_snapped,
        "circles_regularized": report.circles_regularized,
        "dimensions_promoted": report.dimensions_promoted,
        "dimensions_bound": dims_bound,
        "arrows_emitted": report.arrows_emitted,
        "collinear_pipes_bridged": report.collinear_pipes_bridged,
        "associative_dims_synced": dims_synced,
    }


__all__ = [
    "CoordinatorReport",
    "coordinate_engineering_geometry",
    "run_selective_snap",
]
