"""Pixel-accurate geometry refinement and missing-detail recovery for flat_svg CadIR.

Solves two systematic weaknesses of neural SVG generation on dense technical schemes:
1. Vertex drift (2-8 px shift from actual raster strokes) -> snaps vertices onto
   nearest source ink pixels when it improves stroke alignment.
2. Dropped small symbols (valves, flanges, weld dots, short ticks) -> runs fast
   subpixel LSD + small-circle detection on uncovered non-text ink and merges
   those primitives into CadIR.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from app.ai.cad_ir.schema import (
    Arc,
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


@dataclass
class RefineReport:
    vertices_snapped: int
    added_segments: int
    added_circles: int
    purged_scribbles: int = 0
    dash_lines: int = 0
    snapped_junctions: int = 0
    hatch_lines: int = 0
    dim_lines: int = 0
    blocks_defined: int = 0
    symmetric_steps: int = 0
    shoulders_coordinated: int = 0
    dimensions_promoted: int = 0
    extension_lines_trimmed: int = 0
    arrows_emitted: int = 0
    collinear_pipes_bridged: int = 0
    circles_regularized: int = 0


def _nearest_ink_point(
    ink_mask: np.ndarray,
    x: float,
    y: float,
    max_radius: int = 7,
) -> tuple[float, float] | None:
    h, w = ink_mask.shape[:2]
    ix, iy = int(round(x)), int(round(y))
    if 0 <= ix < w and 0 <= iy < h and ink_mask[iy, ix]:
        return (x, y)
    x0 = max(0, ix - max_radius)
    y0 = max(0, iy - max_radius)
    x1 = min(w, ix + max_radius + 1)
    y1 = min(h, iy + max_radius + 1)
    patch = ink_mask[y0:y1, x0:x1]
    ys, xs = np.nonzero(patch)
    if len(xs) == 0:
        return None
    gx = xs + x0
    gy = ys + y0
    d2 = (gx - x) ** 2 + (gy - y) ** 2
    best = int(np.argmin(d2))
    if d2[best] > max_radius * max_radius:
        return None
    return (float(gx[best]), float(gy[best]))


def _orthogonal_centerline_coord(
    ink_mask: np.ndarray,
    *,
    is_horizontal: bool,
    fixed_coord: float,
    span_a: float,
    span_b: float,
    max_radius: int = 5,
) -> float | None:
    """Find median ink centerline perpendicular to a horizontal/vertical segment.

    Preserves strict 0°/90° orthogonality instead of tilting CAD lines by snapping
    each endpoint independently to random crossing strokes.
    """
    h, w = ink_mask.shape[:2]
    lo, hi = min(span_a, span_b), max(span_a, span_b)
    if hi - lo < 4.0:
        return None
    n_samples = max(5, min(40, int((hi - lo) / 6.0)))
    centers: list[float] = []
    fc = int(round(fixed_coord))
    for k in range(n_samples):
        t = (k + 0.5) / n_samples
        s = int(round(lo + t * (hi - lo)))
        if is_horizontal:
            if not (0 <= s < w):
                continue
            y0, y1 = max(0, fc - max_radius), min(h, fc + max_radius + 1)
            ys = np.nonzero(ink_mask[y0:y1, s])[0]
            if ys.size:
                centers.append(float(y0 + np.mean(ys)))
        else:
            if not (0 <= s < h):
                continue
            x0, x1 = max(0, fc - max_radius), min(w, fc + max_radius + 1)
            xs = np.nonzero(ink_mask[s, x0:x1])[0]
            if xs.size:
                centers.append(float(x0 + np.mean(xs)))
    if len(centers) < max(3, int(0.4 * n_samples)):
        return None
    med = float(np.median(centers))
    if abs(med - fixed_coord) > max_radius:
        return None
    return round(med, 1)


def _snap_entities_to_ink(
    ir: CadIR,
    ink_mask: np.ndarray,
    max_radius: int = 7,
) -> int:
    snapped = 0
    for ent in ir.entities:
        if isinstance(ent, Segment):
            dx = abs(ent.p2.x - ent.p1.x)
            dy = abs(ent.p2.y - ent.p1.y)
            length = math.hypot(dx, dy)
            if length >= 12.0 and dy <= 2.0:
                mid_y = 0.5 * (ent.p1.y + ent.p2.y)
                new_y = _orthogonal_centerline_coord(
                    ink_mask,
                    is_horizontal=True,
                    fixed_coord=mid_y,
                    span_a=ent.p1.x,
                    span_b=ent.p2.x,
                    max_radius=max_radius,
                )
                if new_y is not None and (
                    abs(new_y - ent.p1.y) > 0.25 or abs(new_y - ent.p2.y) > 0.25
                ):
                    ent.p1 = Point(x=ent.p1.x, y=new_y)
                    ent.p2 = Point(x=ent.p2.x, y=new_y)
                    snapped += 2
                continue
            if length >= 12.0 and dx <= 2.0:
                mid_x = 0.5 * (ent.p1.x + ent.p2.x)
                new_x = _orthogonal_centerline_coord(
                    ink_mask,
                    is_horizontal=False,
                    fixed_coord=mid_x,
                    span_a=ent.p1.y,
                    span_b=ent.p2.y,
                    max_radius=max_radius,
                )
                if new_x is not None and (
                    abs(new_x - ent.p1.x) > 0.25 or abs(new_x - ent.p2.x) > 0.25
                ):
                    ent.p1 = Point(x=new_x, y=ent.p1.y)
                    ent.p2 = Point(x=new_x, y=ent.p2.y)
                    snapped += 2
                continue
            p1 = _nearest_ink_point(ink_mask, ent.p1.x, ent.p1.y, max_radius)
            p2 = _nearest_ink_point(ink_mask, ent.p2.x, ent.p2.y, max_radius)
            if p1 is not None and math.hypot(p1[0] - ent.p1.x, p1[1] - ent.p1.y) > 0.5:
                ent.p1 = Point(x=round(p1[0], 1), y=round(p1[1], 1))
                snapped += 1
            if p2 is not None and math.hypot(p2[0] - ent.p2.x, p2[1] - ent.p2.y) > 0.5:
                ent.p2 = Point(x=round(p2[0], 1), y=round(p2[1], 1))
                snapped += 1
        elif isinstance(ent, Polyline):
            new_pts: list[Point] = list(ent.points)
            # Snap axis-aligned edges orthogonally first, then general vertices.
            axis_snapped: set[int] = set()
            for idx in range(len(new_pts) - 1):
                a, b = new_pts[idx], new_pts[idx + 1]
                dx, dy = abs(b.x - a.x), abs(b.y - a.y)
                length = math.hypot(dx, dy)
                if length >= 12.0 and dy <= 2.0:
                    ny = _orthogonal_centerline_coord(
                        ink_mask,
                        is_horizontal=True,
                        fixed_coord=0.5 * (a.y + b.y),
                        span_a=a.x,
                        span_b=b.x,
                        max_radius=max_radius,
                    )
                    if ny is not None:
                        new_pts[idx] = Point(x=a.x, y=ny)
                        new_pts[idx + 1] = Point(x=b.x, y=ny)
                        axis_snapped.update({idx, idx + 1})
                        snapped += 1
                elif length >= 12.0 and dx <= 2.0:
                    nx = _orthogonal_centerline_coord(
                        ink_mask,
                        is_horizontal=False,
                        fixed_coord=0.5 * (a.x + b.x),
                        span_a=a.y,
                        span_b=b.y,
                        max_radius=max_radius,
                    )
                    if nx is not None:
                        new_pts[idx] = Point(x=nx, y=a.y)
                        new_pts[idx + 1] = Point(x=nx, y=b.y)
                        axis_snapped.update({idx, idx + 1})
                        snapped += 1
            for idx, p in enumerate(new_pts):
                if idx in axis_snapped:
                    continue
                np_pt = _nearest_ink_point(ink_mask, p.x, p.y, max_radius)
                if np_pt is not None and math.hypot(np_pt[0] - p.x, np_pt[1] - p.y) > 0.5:
                    new_pts[idx] = Point(x=round(np_pt[0], 1), y=round(np_pt[1], 1))
                    snapped += 1
            ent.points = new_pts
    return snapped


def _draw_existing_geometry_mask(ir: CadIR, w: int, h: int, thickness: int = 7) -> np.ndarray:
    mask = np.zeros((h, w), dtype=np.uint8)
    for ent in ir.entities:
        if isinstance(ent, Segment):
            cv2.line(
                mask,
                (int(round(ent.p1.x)), int(round(ent.p1.y))),
                (int(round(ent.p2.x)), int(round(ent.p2.y))),
                255,
                thickness,
            )
        elif isinstance(ent, Polyline) and len(ent.points) >= 2:
            pts = np.array(
                [[int(round(p.x)), int(round(p.y))] for p in ent.points],
                dtype=np.int32,
            )
            cv2.polylines(mask, [pts], ent.closed, 255, thickness)
        elif isinstance(ent, Circle):
            cv2.circle(
                mask,
                (int(round(ent.center.x)), int(round(ent.center.y))),
                max(1, int(round(ent.radius))),
                255,
                thickness,
            )
        elif isinstance(ent, Arc):
            cv2.ellipse(
                mask,
                (int(round(ent.center.x)), int(round(ent.center.y))),
                (max(1, int(round(ent.radius))), max(1, int(round(ent.radius)))),
                0.0,
                ent.start_angle,
                ent.end_angle,
                255,
                thickness,
            )
        elif isinstance(ent, HatchRegion) and len(ent.boundary) >= 3:
            # Fill hatched section interiors (minus holes) so CV recovery never
            # dumps crooked double-hatch segments on top of clean HatchRegions.
            poly = np.array(
                [[int(round(p.x)), int(round(p.y))] for p in ent.boundary],
                dtype=np.int32,
            )
            cv2.fillPoly(mask, [poly], 255)
            cv2.polylines(mask, [poly], True, 255, thickness)
            for hole in ent.holes:
                if len(hole) >= 3:
                    hpoly = np.array(
                        [[int(round(p.x)), int(round(p.y))] for p in hole],
                        dtype=np.int32,
                    )
                    cv2.fillPoly(mask, [hpoly], 0)
        elif isinstance(ent, DimensionEntity):
            cv2.line(
                mask,
                (int(round(ent.p1.x)), int(round(ent.p1.y))),
                (int(round(ent.p2.x)), int(round(ent.p2.y))),
                255,
                thickness,
            )
    return mask > 0


def _build_text_exclusion_mask(ir: CadIR, w: int, h: int, pad: int = 5) -> np.ndarray:
    mask = np.zeros((h, w), dtype=np.uint8)
    for ent in ir.entities:
        if not isinstance(ent, TextEntity):
            continue
        if ent.source_region is not None:
            x0 = max(0, int(math.floor(ent.source_region.x0)) - pad)
            y0 = max(0, int(math.floor(ent.source_region.y0)) - pad)
            x1 = min(w, int(math.ceil(ent.source_region.x1)) + pad)
            y1 = min(h, int(math.ceil(ent.source_region.y1)) + pad)
            mask[y0:y1, x0:x1] = 255
        else:
            est_w = max(14.0, len(ent.text) * ent.height * 0.62)
            est_h = max(12.0, ent.height * 1.25)
            cx = ent.position.x - (est_w * 0.5 if ent.anchor == "middle" else 0.0)
            cy = ent.position.y - est_h * 0.85
            x0 = max(0, int(math.floor(cx)) - pad)
            y0 = max(0, int(math.floor(cy)) - pad)
            x1 = min(w, int(math.ceil(cx + est_w)) + pad)
            y1 = min(h, int(math.ceil(cy + est_h)) + pad)
            mask[y0:y1, x0:x1] = 255
    return mask > 0


def _sample_entity_coords(ent: Entity, step_px: float = 4.0) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    if isinstance(ent, Segment):
        dist = math.hypot(ent.p2.x - ent.p1.x, ent.p2.y - ent.p1.y)
        n = max(2, int(math.ceil(dist / step_px)) + 1)
        for i in range(n):
            t = i / (n - 1)
            pts.append((ent.p1.x + (ent.p2.x - ent.p1.x) * t, ent.p1.y + (ent.p2.y - ent.p1.y) * t))
    elif isinstance(ent, Polyline):
        seq = list(ent.points)
        if ent.closed and len(seq) >= 2:
            seq.append(seq[0])
        for a, b in zip(seq, seq[1:], strict=False):
            dist = math.hypot(b.x - a.x, b.y - a.y)
            n = max(2, int(math.ceil(dist / step_px)) + 1)
            for i in range(n):
                t = i / (n - 1)
                pts.append((a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t))
    elif isinstance(ent, Circle):
        n = max(16, int(math.ceil(2.0 * math.pi * ent.radius / step_px)))
        for i in range(n):
            ang = 2.0 * math.pi * i / n
            pts.append(
                (
                    ent.center.x + ent.radius * math.cos(ang),
                    ent.center.y + ent.radius * math.sin(ang),
                )
            )
    elif isinstance(ent, Arc):
        span = abs(ent.end_angle - ent.start_angle)
        n = max(8, int(math.ceil(math.radians(span) * ent.radius / step_px)) + 1)
        for i in range(n):
            ang = math.radians(ent.start_angle + (ent.end_angle - ent.start_angle) * (i / (n - 1)))
            pts.append(
                (
                    ent.center.x + ent.radius * math.cos(ang),
                    ent.center.y + ent.radius * math.sin(ang),
                )
            )
    return pts


def _prune_unbacked_neural_entities(ir: CadIR, raw_ink_mask: np.ndarray) -> int:
    """Remove neural-hallucinated primitives and phantom texts sitting on blank paper
    (near-zero source ink support)."""
    if raw_ink_mask is None or float(raw_ink_mask.mean()) <= 0.001:
        return 0
    h, w = raw_ink_mask.shape[:2]
    dt = cv2.distanceTransform((~raw_ink_mask).astype(np.uint8), cv2.DIST_L2, 5)
    kept: list[Entity] = []
    pruned = 0
    for ent in ir.entities:
        if getattr(ent, "origin", None) != "neural":
            kept.append(ent)
            continue
        if isinstance(ent, TextEntity):
            if ent.source_region is not None:
                x0 = max(0, int(math.floor(ent.source_region.x0)) - 6)
                y0 = max(0, int(math.floor(ent.source_region.y0)) - 6)
                x1 = min(w, int(math.ceil(ent.source_region.x1)) + 6)
                y1 = min(h, int(math.ceil(ent.source_region.y1)) + 6)
            else:
                est_w = max(14.0, len(ent.text) * ent.height * 0.62)
                est_h = max(12.0, ent.height * 1.25)
                cx = ent.position.x - (est_w * 0.5 if ent.anchor == "middle" else 0.0)
                cy = ent.position.y - est_h * 0.85
                x0 = max(0, int(math.floor(cx)) - 6)
                y0 = max(0, int(math.floor(cy)) - 6)
                x1 = min(w, int(math.ceil(cx + est_w)) + 6)
                y1 = min(h, int(math.ceil(cy + est_h)) + 6)
            patch = raw_ink_mask[y0:y1, x0:x1]
            if patch.size > 0 and int(patch.sum()) < 6 and float(patch.mean()) < 0.008:
                pruned += 1
                continue
            kept.append(ent)
            continue
        if isinstance(ent, Segment):
            if math.hypot(ent.p2.x - ent.p1.x, ent.p2.y - ent.p1.y) < 14.0:
                kept.append(ent)
                continue
        elif isinstance(ent, Polyline):
            perim = sum(
                math.hypot(b.x - a.x, b.y - a.y)
                for a, b in zip(ent.points, ent.points[1:], strict=False)
            )
            if perim < 18.0:
                kept.append(ent)
                continue
        elif isinstance(ent, Circle):
            if ent.radius < 4.0:
                kept.append(ent)
                continue
        elif not isinstance(ent, Arc):
            kept.append(ent)
            continue

        pts = _sample_entity_coords(ent)
        if not pts:
            kept.append(ent)
            continue
        dists = [
            float(dt[max(0, min(h - 1, int(round(y)))), max(0, min(w - 1, int(round(x))))])
            for x, y in pts
        ]
        d_arr = np.asarray(dists, dtype=np.float32)
        hit_ratio = float((d_arr <= 5.0).mean())
        med_d = float(np.median(d_arr))
        if hit_ratio < 0.20 and med_d > 6.5:
            pruned += 1
            continue
        kept.append(ent)
    if pruned:
        ir.entities = kept
    return pruned


def _carve_unhatched_voids_in_hatches(ir: CadIR, ink_mask: np.ndarray) -> int:
    """Validate HatchRegions against source ink and carve out unhatched hollow bores/channels
    as HatchRegion.holes so hollow sections never get filled solid."""
    if ink_mask is None or not ink_mask.any():
        return 0
    h, w = ink_mask.shape[:2]
    ink_u8 = (ink_mask.astype(np.uint8)) * 255
    # Morphologically close true 45-deg hatch strokes (spacing <= ~14 px) into
    # solid hatched material while leaving wide hollow bores/channels open.
    close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    kept: list[Entity] = []
    carved_total = 0
    for ent in ir.entities:
        if not isinstance(ent, HatchRegion) or len(ent.boundary) < 3:
            kept.append(ent)
            continue
        poly = np.array([[int(round(p.x)), int(round(p.y))] for p in ent.boundary], dtype=np.int32)
        bx, by, bw, bh = cv2.boundingRect(poly)
        x0, y0 = max(0, bx), max(0, by)
        x1, y1 = min(w, bx + bw), min(h, by + bh)
        if x1 - x0 < 8 or y1 - y0 < 8:
            kept.append(ent)
            continue
        local_mask = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
        cv2.fillPoly(local_mask, [poly - [x0, y0]], 255)
        for hole in ent.holes:
            if len(hole) >= 3:
                hpoly = np.array(
                    [[int(round(p.x)) - x0, int(round(p.y)) - y0] for p in hole], dtype=np.int32
                )
                cv2.fillPoly(local_mask, [hpoly], 0)
        region_area = int((local_mask > 0).sum())
        if region_area < 200:
            kept.append(ent)
            continue
        local_ink = ink_u8[y0:y1, x0:x1] & local_mask
        ink_density = float((local_ink > 0).sum()) / float(region_area)
        if region_area >= 250 and ink_density < 0.04:
            # Hallucinated hatch over blank space: drop it.
            carved_total += 1
            continue
        closed_ink = cv2.morphologyEx(local_ink, cv2.MORPH_CLOSE, close_kernel)
        void_mask = ((local_mask > 0) & (closed_ink == 0)).astype(np.uint8) * 255
        n_cc, cc_labels, cc_stats, _ = cv2.connectedComponentsWithStats(void_mask, 8)
        new_holes: list[list[Point]] = list(ent.holes)
        for cid in range(1, n_cc):
            vx, vy, vw, vh, varea = (int(v) for v in cc_stats[cid])
            if varea < 220:
                continue
            if varea < 0.08 * region_area and min(vw, vh) < 14:
                continue
            comp = (cc_labels[vy : vy + vh, vx : vx + vw] == cid).astype(np.uint8)
            raw_void_ink = float(((local_ink[vy : vy + vh, vx : vx + vw] > 0) & (comp > 0)).sum())
            if raw_void_ink / max(1, varea) >= 0.03:
                continue
            contours, _ = cv2.findContours(comp * 255, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not contours:
                continue
            largest = max(contours, key=cv2.contourArea)
            approx = cv2.approxPolyDP(largest, 2.0, True).reshape(-1, 2)
            if len(approx) >= 3:
                new_holes.append(
                    [
                        Point(x=round(float(x0 + vx + px), 1), y=round(float(y0 + vy + py), 1))
                        for px, py in approx
                    ]
                )
                carved_total += 1
        ent.holes = new_holes
        kept.append(ent)
    ir.entities = kept
    return carved_total


def refine_geometry_against_raster(
    ir: CadIR,
    cleaned_image_bytes: bytes,
    *,
    snap_radius_px: int = 5,
    min_segment_len_px: float = 6.0,
    max_added_segments: int = 900,
    max_added_circles: int = 250,
    sheet_class: str = "auto",
    run_coordinator: bool = True,
) -> RefineReport:
    """Snap neural SVG vertices to actual source ink, purge glyph scribbles, recover
    clean linework on text-erased ink, consolidate topology/GOST line types, and promote
    sheet frame/title-block/hatch/dimension/block primitives."""
    from app.ai.cad_flat.layer_separation import (
        erase_text_ink_from_raster,
        purge_vector_glyph_scribbles,
    )
    from app.ai.cad_flat.semantic_entities import (
        classify_line_weights,
        promote_dimensions_and_hatches,
        snap_endpoint_junctions,
    )
    from app.ai.cad_flat.sheet_structure import reconstruct_sheet_structure
    from app.ai.cad_recognize.topology import consolidate_entities

    # 0. Prune neural-hallucinated primitives/texts on pure white background
    #    using the full cleaned sheet ink before text erasure.
    raw_arr = np.frombuffer(cleaned_image_bytes, dtype=np.uint8)
    raw_gray = cv2.imdecode(raw_arr, cv2.IMREAD_GRAYSCALE)
    if raw_gray is not None:
        _prune_unbacked_neural_entities(ir, raw_gray < 212)

    # 0b. Purge short neural glyph scribbles overlapping confirmed TextEntity boxes,
    #     and erase glyph ink from the working raster while preserving crossing lines.
    purged_scribbles = purge_vector_glyph_scribbles(ir)
    confirmed_texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    linework_png = erase_text_ink_from_raster(cleaned_image_bytes, confirmed_texts)

    arr = np.frombuffer(linework_png, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return RefineReport(0, 0, 0, purged_scribbles=purged_scribbles)
    h, w = gray.shape[:2]
    ink_mask = gray < 205

    # 0c. Carve unhatched hollow bores/channels out of solid HatchRegions BEFORE
    #     building the covered mask so CV recovery can restore inner bore lines.
    _carve_unhatched_voids_in_hatches(ir, ink_mask)

    # 1. Snap existing neural vertices onto source ink
    snapped = _snap_entities_to_ink(ir, ink_mask, max_radius=snap_radius_px)

    # 2. Find uncovered, non-text ink (missed valves, flanges, weld dots, ticks)
    covered = _draw_existing_geometry_mask(ir, w, h, thickness=7)
    text_excl = _build_text_exclusion_mask(ir, w, h, pad=10)
    missing_ink = ink_mask & (~covered) & (~text_excl)

    added_entities: list[Entity] = []
    added_circles = 0
    added_segments = 0

    # 2a. Small circular dots / valve bodies on uncovered ink
    contours, _ = cv2.findContours(
        missing_ink.astype(np.uint8) * 255, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
    )
    dot_mask = np.zeros((h, w), dtype=np.uint8)
    for cnt in contours:
        if added_circles >= max_added_circles:
            break
        area = cv2.contourArea(cnt)
        if area < 10.0 or area > 450.0:
            continue
        perim = cv2.arcLength(cnt, True)
        if perim <= 1e-3:
            continue
        circularity = 4.0 * math.pi * area / (perim * perim)
        if circularity < 0.62:
            continue
        (cx, cy), r = cv2.minEnclosingCircle(cnt)
        if r < 2.0 or r > 18.0:
            continue
        added_entities.append(
            Circle(
                center=Point(x=round(float(cx), 1), y=round(float(cy), 1)),
                radius=round(float(r), 1),
                line_class="contour",
                width_class="thin",
                confidence=0.9,
                origin="cv",
                assurance="constraint_validated",
            )
        )
        cv2.circle(dot_mask, (int(round(cx)), int(round(cy))), int(round(r)) + 2, 255, -1)
        added_circles += 1

    # 2b. Single-centerline stroke recovery on uncovered ink: prefer the neural
    # technical-vectorizer (single stroke centerlines), falling back to classical
    # skeletonization (CvRecognizer). Unlike binary-mask LSD, neither emits double
    # parallel border segments on opposite edges of the same stroke.
    rem_ink = missing_ink & (dot_mask == 0)
    if rem_ink.any():
        rem_u8 = rem_ink.astype(np.uint8) * 255
        recovered: list[Entity] = []
        try:
            from app.ai.cad_recognize.technical_vectorizer import TechnicalVectorizerRecognizer

            tv_out = TechnicalVectorizerRecognizer().recognize(rem_u8)
            if tv_out and tv_out.entities:
                recovered = list(tv_out.entities)
        except Exception:  # noqa: BLE001 — fall back to skeleton CV
            recovered = []

        if not recovered:
            try:
                from app.ai.cad_recognize.cv import CvRecognizer

                cv_out = CvRecognizer().recognize(rem_u8)
                if cv_out and cv_out.entities:
                    recovered = list(cv_out.entities)
            except Exception:  # noqa: BLE001
                recovered = []

        # Estimate stroke thickness at segment midpoint to classify main vs thin.
        dist_ink = cv2.distanceTransform(ink_mask.astype(np.uint8), cv2.DIST_L2, 5)
        for ent in recovered:
            if isinstance(ent, Segment):
                if added_segments >= max_added_segments:
                    break
                length = math.hypot(ent.p2.x - ent.p1.x, ent.p2.y - ent.p1.y)
                if length < min_segment_len_px:
                    continue
                mx = max(0, min(w - 1, int(round(0.5 * (ent.p1.x + ent.p2.x)))))
                my = max(0, min(h - 1, int(round(0.5 * (ent.p1.y + ent.p2.y)))))
                is_thick = float(dist_ink[my, mx]) >= 2.2
                added_entities.append(
                    ent.model_copy(
                        update={
                            "p1": Point(x=round(ent.p1.x, 1), y=round(ent.p1.y, 1)),
                            "p2": Point(x=round(ent.p2.x, 1), y=round(ent.p2.y, 1)),
                            "line_class": "contour" if is_thick else "thin",
                            "width_class": "main" if is_thick else "thin",
                            "assurance": "constraint_validated",
                        }
                    )
                )
                added_segments += 1
            elif isinstance(ent, Circle):
                if added_circles >= max_added_circles:
                    break
                added_entities.append(ent.model_copy(update={"assurance": "constraint_validated"}))
                added_circles += 1
            elif isinstance(ent, Arc):
                if added_segments >= max_added_segments:
                    break
                added_entities.append(ent.model_copy(update={"assurance": "constraint_validated"}))
                added_segments += 1

    ir.entities.extend(added_entities)

    # 3. Global topology consolidation: canonical 0/45/90/135° straightening,
    #    cross-tile collinear segment stitching, polygonal chain -> Circle/Arc
    #    fitting, co-circular arc welding, and GOST 2.303 hidden/axis dash recognition.
    consolidated, topo_stats = consolidate_entities(ir.entities)
    ir.entities = consolidated

    # 4. Deterministic ESKD frame / ГОСТ 2.104 title-block / table grid snapping.
    reconstruct_sheet_structure(ir, linework_png)

    # 5. Close T-/L-junctions, classify GOST 2.303 main/thin weights, promote
    #    hatch families / dimension lines / blocks, and run deterministic
    #    Engineer-Constructor geometric coordination.
    snapped_junctions = snap_endpoint_junctions(ir, tol_px=4.5)
    classify_line_weights(ir, ink_mask)
    sem = promote_dimensions_and_hatches(ir)

    from app.ai.cad_flat.geometric_coordinator import (
        CoordinatorReport,
        coordinate_engineering_geometry,
    )

    coord = (
        coordinate_engineering_geometry(ir, linework_png, sheet_class=sheet_class)
        if run_coordinator
        else CoordinatorReport()
    )

    return RefineReport(
        vertices_snapped=snapped,
        added_segments=added_segments,
        added_circles=added_circles,
        purged_scribbles=purged_scribbles,
        dash_lines=int(topo_stats.get("dash_lines") or 0),
        snapped_junctions=snapped_junctions,
        hatch_lines=sem["hatch_lines"],
        dim_lines=sem["dim_lines"],
        blocks_defined=sem["blocks_defined"],
        symmetric_steps=coord.symmetric_steps,
        shoulders_coordinated=coord.shoulders_coordinated,
        dimensions_promoted=coord.dimensions_promoted,
        extension_lines_trimmed=coord.extension_lines_trimmed,
        arrows_emitted=coord.arrows_emitted,
        collinear_pipes_bridged=coord.collinear_pipes_bridged,
        circles_regularized=coord.circles_regularized,
    )
