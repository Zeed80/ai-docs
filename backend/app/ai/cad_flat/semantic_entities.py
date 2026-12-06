"""Global 2D junction snapping, GOST 2.303 line weights & semantic CAD entity promotion.

Bridges raw consolidated segments/circles/texts into clean CAD primitives:
1. T-/L-junction endpoint snapping (closes 1–4.5 px gaps at corners).
2. Raster distance-transform stroke width classification (GOST 2.303 main vs thin).
3. Semantic tagging/promotion for 45°/135° hatch stroke families, dimension lines
   paired with numeric/Ø/R text labels, and repeated small schematic symbol blocks.
"""

from __future__ import annotations

import math
import re

import cv2
import numpy as np

from app.ai.cad_ir.schema import (
    Arc,
    BlockDef,
    CadIR,
    Circle,
    Point,
    Segment,
    TextEntity,
)

_DIM_TEXT_RE = re.compile(
    r"^\s*(?:[Øø⌀RRMМS□±]|\d+(?:[.,]\d+)?)\s*(?:×\s*\d+(?:[.,]\d+)?°?|[a-zA-Zа-яА-Я0-9±.,°′″\-/\s]{0,18})$"
)


def snap_endpoint_junctions(ir: CadIR, *, tol_px: float = 4.5) -> int:
    """Snap nearby Segment endpoints together (L-corners) and onto perpendicular segments (T-junctions)."""
    segments = [e for e in ir.entities if isinstance(e, Segment)]
    if len(segments) < 2:
        return 0

    snapped = 0
    # 1. Endpoint-to-endpoint clustering (L-corners / closed loops).
    cell = max(4.0, tol_px)
    buckets: dict[tuple[int, int], list[tuple[Segment, str]]] = {}
    for seg in segments:
        for attr in ("p1", "p2"):
            p = getattr(seg, attr)
            buckets.setdefault((int(p.x // cell), int(p.y // cell)), []).append((seg, attr))

    visited: set[tuple[str, str]] = set()
    for (gx, gy), items in buckets.items():
        for seg, attr in items:
            key = (seg.id, attr)
            if key in visited:
                continue
            p = getattr(seg, attr)
            cluster: list[tuple[Segment, str, Point]] = [(seg, attr, p)]
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for oseg, oattr in buckets.get((gx + dx, gy + dy), ()):
                        if oseg.id == seg.id:
                            continue
                        okey = (oseg.id, oattr)
                        if okey in visited:
                            continue
                        op = getattr(oseg, oattr)
                        if math.hypot(op.x - p.x, op.y - p.y) <= tol_px:
                            cluster.append((oseg, oattr, op))
            if len(cluster) >= 2:
                mx = round(sum(c[2].x for c in cluster) / len(cluster), 1)
                my = round(sum(c[2].y for c in cluster) / len(cluster), 1)
                for cseg, cattr, cp in cluster:
                    visited.add((cseg.id, cattr))
                    if abs(cp.x - mx) > 0.15 or abs(cp.y - my) > 0.15:
                        setattr(cseg, cattr, Point(x=mx, y=my))
                        snapped += 1

    # 2. T-junction snapping: endpoint within tol_px of another segment's interior.
    for seg in segments:
        for attr in ("p1", "p2"):
            p = getattr(seg, attr)
            best_proj: tuple[float, float, float] | None = None
            for other in segments:
                if other.id == seg.id:
                    continue
                ox0, ox1 = (
                    min(other.p1.x, other.p2.x) - tol_px,
                    max(other.p1.x, other.p2.x) + tol_px,
                )
                oy0, oy1 = (
                    min(other.p1.y, other.p2.y) - tol_px,
                    max(other.p1.y, other.p2.y) + tol_px,
                )
                if not (ox0 <= p.x <= ox1 and oy0 <= p.y <= oy1):
                    continue
                vx, vy = other.p2.x - other.p1.x, other.p2.y - other.p1.y
                len2 = vx * vx + vy * vy
                if len2 < 16.0:
                    continue
                t = ((p.x - other.p1.x) * vx + (p.y - other.p1.y) * vy) / len2
                if not (0.02 <= t <= 0.98):
                    continue
                qx, qy = other.p1.x + t * vx, other.p1.y + t * vy
                dist = math.hypot(qx - p.x, qy - p.y)
                if 0.2 < dist <= tol_px and (best_proj is None or dist < best_proj[0]):
                    best_proj = (dist, round(qx, 1), round(qy, 1))
            if best_proj is not None:
                setattr(seg, attr, Point(x=best_proj[1], y=best_proj[2]))
                snapped += 1

    return snapped


def classify_line_weights(ir: CadIR, ink_mask: np.ndarray) -> int:
    """Measure local stroke half-width on ``ink_mask`` to classify GOST 2.303 main vs thin lines."""
    if ink_mask is None or not ink_mask.any():
        return 0
    h, w = ink_mask.shape[:2]
    dist = cv2.distanceTransform(ink_mask.astype(np.uint8), cv2.DIST_L2, 5)
    # Estimate adaptive threshold between thin and thick (main) strokes on this sheet.
    nz = dist[dist > 0.5]
    if nz.size < 50:
        return 0
    thick_thr = max(1.9, float(np.percentile(nz, 72)))

    classified = 0
    for ent in ir.entities:
        if isinstance(ent, Segment):
            if ent.line_class in ("axis", "hidden", "dim", "hatch"):
                ent.width_class = "thin"
                continue
            samples: list[float] = []
            for t in (0.2, 0.5, 0.8):
                sx = max(0, min(w - 1, int(round(ent.p1.x + t * (ent.p2.x - ent.p1.x)))))
                sy = max(0, min(h - 1, int(round(ent.p1.y + t * (ent.p2.y - ent.p1.y)))))
                v = float(dist[sy, sx])
                if v > 0:
                    samples.append(v)
            if samples:
                is_main = float(np.median(samples)) >= thick_thr
                ent.width_class = "main" if is_main else "thin"
                ent.line_class = "contour" if is_main else "thin"
                classified += 1
        elif isinstance(ent, (Circle, Arc)):
            if ent.line_class in ("axis", "hidden", "dim", "hatch"):
                ent.width_class = "thin"
                continue
            angle_deg = 0.0 if isinstance(ent, Circle) else 0.5 * (ent.start_angle + ent.end_angle)
            rad = math.radians(angle_deg)
            sx = max(0, min(w - 1, int(round(ent.center.x + ent.radius * math.cos(rad)))))
            sy = max(0, min(h - 1, int(round(ent.center.y + ent.radius * math.sin(rad)))))
            is_main = float(dist[sy, sx]) >= thick_thr
            ent.width_class = "main" if is_main else "thin"
            classified += 1
    return classified


def promote_dimensions_and_hatches(ir: CadIR) -> dict[str, int]:
    """Tag 45°/135° hatch stroke families, dimension lines near dim text, and repeated symbol blocks."""
    segments = [e for e in ir.entities if isinstance(e, Segment)]
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    circles = [e for e in ir.entities if isinstance(e, Circle)]

    # 1. Detect 45° / 135° parallel thin hatch families (>= 4 parallel evenly spaced strokes).
    hatch_tagged = 0
    for target_angle in (45.0, 135.0):
        rad = math.radians(target_angle)
        nx, ny = -math.sin(rad), math.cos(rad)
        diag_segs: list[tuple[float, Segment]] = []
        for s in segments:
            if s.line_class in ("axis", "hidden"):
                continue
            dx, dy = s.p2.x - s.p1.x, s.p2.y - s.p1.y
            length = math.hypot(dx, dy)
            if not (8.0 <= length <= 220.0):
                continue
            ang = math.degrees(math.atan2(dy, dx)) % 180.0
            diff = min(abs(ang - target_angle), 180.0 - abs(ang - target_angle))
            if diff <= 3.5:
                offset = 0.5 * (s.p1.x + s.p2.x) * nx + 0.5 * (s.p1.y + s.p2.y) * ny
                diag_segs.append((offset, s))
        diag_segs.sort(key=lambda item: item[0])
        run: list[tuple[float, Segment]] = []
        for item in diag_segs:
            if not run:
                run = [item]
                continue
            gap = item[0] - run[-1][0]
            if 3.0 <= gap <= 28.0:
                run.append(item)
            else:
                if len(run) >= 4:
                    gaps = [run[i + 1][0] - run[i][0] for i in range(len(run) - 1)]
                    med = sorted(gaps)[len(gaps) // 2]
                    if med > 0 and max(gaps) <= 2.2 * med:
                        for _off, seg in run:
                            seg.line_class = "hatch"
                            seg.width_class = "thin"
                            hatch_tagged += 1
                run = [item]
        if len(run) >= 4:
            gaps = [run[i + 1][0] - run[i][0] for i in range(len(run) - 1)]
            med = sorted(gaps)[len(gaps) // 2]
            if med > 0 and max(gaps) <= 2.2 * med:
                for _off, seg in run:
                    seg.line_class = "hatch"
                    seg.width_class = "thin"
                    hatch_tagged += 1

    # 2. Pair numeric / Ø / R dimension labels with nearby thin dimension lines.
    dim_lines_tagged = 0
    for txt in texts:
        val = (txt.text or "").strip()
        if not val or not _DIM_TEXT_RE.match(val):
            continue
        tx, ty = txt.position.x, txt.position.y
        reach = max(24.0, txt.height * 2.2)
        best_seg: tuple[float, Segment] | None = None
        for s in segments:
            if s.line_class in ("axis", "hidden", "hatch") or s.width_class == "main":
                continue
            mx, my = 0.5 * (s.p1.x + s.p2.x), 0.5 * (s.p1.y + s.p2.y)
            d = math.hypot(mx - tx, my - ty)
            if d <= reach and (best_seg is None or d < best_seg[0]):
                best_seg = (d, s)
        if best_seg is not None:
            best_seg[1].line_class = "dim"
            best_seg[1].width_class = "thin"
            dim_lines_tagged += 1

    # 3. Register repeated identical small circular symbol markers (e.g. weld/flange nodes) as a BlockDef.
    blocks_defined = 0
    by_radius: dict[int, list[Circle]] = {}
    for c in circles:
        if 2.0 <= c.radius <= 14.0:
            by_radius.setdefault(int(round(c.radius)), []).append(c)
    existing_block_names = {b.name for b in ir.blocks}
    for r_key, group in sorted(by_radius.items()):
        if len(group) >= 3:
            bname = f"SYM_NODE_R{r_key}"
            if bname not in existing_block_names:
                sample = group[0]
                ir.blocks.append(
                    BlockDef(
                        name=bname,
                        base=Point(x=sample.center.x, y=sample.center.y),
                        entities=[sample.model_copy(deep=True)],
                    )
                )
                existing_block_names.add(bname)
                blocks_defined += 1

    return {
        "hatch_lines": hatch_tagged,
        "dim_lines": dim_lines_tagged,
        "blocks_defined": blocks_defined,
    }


__all__ = [
    "classify_line_weights",
    "promote_dimensions_and_hatches",
    "snap_endpoint_junctions",
]
