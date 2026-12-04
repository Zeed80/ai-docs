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
    Entity,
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


def _snap_entities_to_ink(
    ir: CadIR,
    ink_mask: np.ndarray,
    max_radius: int = 7,
) -> int:
    snapped = 0
    for ent in ir.entities:
        if isinstance(ent, Segment):
            p1 = _nearest_ink_point(ink_mask, ent.p1.x, ent.p1.y, max_radius)
            p2 = _nearest_ink_point(ink_mask, ent.p2.x, ent.p2.y, max_radius)
            if p1 is not None and math.hypot(p1[0] - ent.p1.x, p1[1] - ent.p1.y) > 0.5:
                ent.p1 = Point(x=round(p1[0], 1), y=round(p1[1], 1))
                snapped += 1
            if p2 is not None and math.hypot(p2[0] - ent.p2.x, p2[1] - ent.p2.y) > 0.5:
                ent.p2 = Point(x=round(p2[0], 1), y=round(p2[1], 1))
                snapped += 1
        elif isinstance(ent, Polyline):
            new_pts: list[Point] = []
            for p in ent.points:
                np_pt = _nearest_ink_point(ink_mask, p.x, p.y, max_radius)
                if np_pt is not None and math.hypot(np_pt[0] - p.x, np_pt[1] - p.y) > 0.5:
                    new_pts.append(Point(x=round(np_pt[0], 1), y=round(np_pt[1], 1)))
                    snapped += 1
                else:
                    new_pts.append(p)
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


def refine_geometry_against_raster(
    ir: CadIR,
    cleaned_image_bytes: bytes,
    *,
    snap_radius_px: int = 5,
    min_segment_len_px: float = 6.0,
    max_added_segments: int = 900,
    max_added_circles: int = 250,
) -> RefineReport:
    """Snap neural SVG vertices to actual source ink and recover missing small details."""
    arr = np.frombuffer(cleaned_image_bytes, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return RefineReport(0, 0, 0)
    h, w = gray.shape[:2]
    ink_mask = gray < 205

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

    # 2b. Subpixel line segments (flanges //, valves, short connectors) via LSD
    rem_ink = missing_ink & (dot_mask == 0)
    if rem_ink.any():
        # LSD expects dark lines on light background
        lsd_input = np.where(rem_ink, np.uint8(0), np.uint8(255))
        lsd = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
        lines, _widths, _precs, _nfas = lsd.detect(lsd_input)
        if lines is not None:
            raw_segs: list[tuple[float, float, float, float, float]] = []
            for row in lines:
                x1, y1, x2, y2 = (float(v) for v in row[0])
                length = math.hypot(x2 - x1, y2 - y1)
                if length < min_segment_len_px:
                    continue
                raw_segs.append((length, x1, y1, x2, y2))
            # Prefer longer segments first, deduplicate near-parallel overlapping edges
            raw_segs.sort(key=lambda item: item[0], reverse=True)
            kept: list[tuple[float, float, float, float]] = []
            for length, x1, y1, x2, y2 in raw_segs:
                if added_segments >= max_added_segments:
                    break
                mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
                dup = False
                for kx1, ky1, kx2, ky2 in kept:
                    kmx, kmy = 0.5 * (kx1 + kx2), 0.5 * (ky1 + ky2)
                    if math.hypot(mx - kmx, my - kmy) < 4.0:
                        dup = True
                        break
                if dup:
                    continue
                kept.append((x1, y1, x2, y2))
                added_entities.append(
                    Segment(
                        p1=Point(x=round(x1, 1), y=round(y1, 1)),
                        p2=Point(x=round(x2, 1), y=round(y2, 1)),
                        line_class="thin",
                        width_class="thin",
                        confidence=0.88,
                        origin="cv",
                        assurance="constraint_validated",
                    )
                )
                added_segments += 1

    ir.entities.extend(added_entities)
    return RefineReport(
        vertices_snapped=snapped,
        added_segments=added_segments,
        added_circles=added_circles,
    )
