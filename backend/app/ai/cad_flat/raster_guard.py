"""Raster geometry guard for Unlimited-SVG output against the source sheet."""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np
import structlog

from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    Entity,
    Polyline,
    Segment,
    SourceRegion,
    TextEntity,
    UnresolvedRegion,
)

logger = structlog.get_logger()


@dataclass
class RasterGuardReport:
    recall_2px: float
    recall_4px: float
    precision_2px: float
    precision_4px: float
    drift_med_px: float
    drift_p95_px: float
    validated_entities: int
    flagged_entities: int
    missed_regions: int


def _sample_entity_points(entity: Entity, step_px: float = 4.0) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    if isinstance(entity, Segment):
        x1, y1, x2, y2 = entity.p1.x, entity.p1.y, entity.p2.x, entity.p2.y
        dist = math.hypot(x2 - x1, y2 - y1)
        n = max(2, int(math.ceil(dist / step_px)) + 1)
        for i in range(n):
            t = i / (n - 1)
            pts.append((x1 + (x2 - x1) * t, y1 + (y2 - y1) * t))
    elif isinstance(entity, Polyline):
        seq = list(entity.points)
        if entity.closed and len(seq) >= 2:
            seq.append(seq[0])
        for a, b in zip(seq, seq[1:]):
            dist = math.hypot(b.x - a.x, b.y - a.y)
            n = max(2, int(math.ceil(dist / step_px)) + 1)
            for i in range(n):
                t = i / (n - 1)
                pts.append((a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t))
    elif isinstance(entity, Circle):
        circ = 2.0 * math.pi * entity.radius
        n = max(16, int(math.ceil(circ / step_px)))
        for i in range(n):
            ang = 2.0 * math.pi * i / n
            pts.append(
                (
                    entity.center.x + entity.radius * math.cos(ang),
                    entity.center.y + entity.radius * math.sin(ang),
                )
            )
    return pts


def _entity_bbox(pts: list[tuple[float, float]], pad: float = 6.0) -> SourceRegion | None:
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return SourceRegion(
        x0=round(min(xs) - pad, 1),
        y0=round(min(ys) - pad, 1),
        x1=round(max(xs) + pad, 1),
        y1=round(max(ys) + pad, 1),
    )


def _render_svg_mask(svg_bytes: bytes, w: int, h: int) -> np.ndarray | None:
    try:
        import cairosvg

        png = cairosvg.svg2png(
            bytestring=svg_bytes,
            output_width=w,
            output_height=h,
            background_color="white",
        )
        img = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        if img.shape[:2] != (h, w):
            img = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
        return img < 200
    except Exception as exc:  # noqa: BLE001 — cairosvg optional in slim envs
        logger.warning("cad_flat_svg_rasterize_failed", error=str(exc)[:200])
        return None


def apply_raster_guard(
    ir: CadIR,
    source_image_bytes: bytes,
    svg_bytes: bytes,
    *,
    corridor_px: float = 3.0,
    min_missed_area_px: int = 80,
) -> RasterGuardReport:
    """Verify Unlimited-SVG entities against source ink and populate assurance/unresolved."""
    arr = np.frombuffer(source_image_bytes, dtype=np.uint8)
    orig_gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if orig_gray is None:
        return RasterGuardReport(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0)

    h, w = orig_gray.shape[:2]
    orig_ink = orig_gray < 200
    dt_orig = cv2.distanceTransform((~orig_ink).astype(np.uint8), cv2.DIST_L2, 5)

    validated = 0
    flagged = 0
    unresolved: list[UnresolvedRegion] = []

    # 1. Per-entity geometry verification against source ink
    for entity in ir.entities:
        if isinstance(entity, TextEntity):
            continue
        pts = _sample_entity_points(entity)
        if not pts:
            continue
        dists = []
        for x, y in pts:
            ix = max(0, min(w - 1, int(round(x))))
            iy = max(0, min(h - 1, int(round(y))))
            dists.append(float(dt_orig[iy, ix]))
        if not dists:
            continue
        d_arr = np.asarray(dists, dtype=np.float32)
        hit_ratio = float((d_arr <= corridor_px).mean())
        med_d = float(np.median(d_arr))
        entity.confidence = round(max(0.05, min(1.0, hit_ratio)), 3)
        bbox = _entity_bbox(pts)
        if bbox is not None:
            entity.source_region = bbox

        if hit_ratio >= 0.72 and med_d <= 2.5:
            entity.assurance = "constraint_validated"
            validated += 1
        else:
            entity.assurance = "inferred"
            flagged += 1
            if bbox is not None and hit_ratio < 0.45 and len(unresolved) < 40:
                unresolved.append(
                    UnresolvedRegion(
                        region=bbox,
                        reason="recognizer_disagreement",
                        ink_pixels=int(len(pts)),
                    )
                )

    # 2. Global SVG render vs source ink metrics + missed-ink clusters
    eval_scale = min(1.0, 2048.0 / max(h, w))
    ew, eh = max(1, int(round(w * eval_scale))), max(1, int(round(h * eval_scale)))
    rend_ink = _render_svg_mask(svg_bytes, ew, eh)

    recall_2 = recall_4 = prec_2 = prec_4 = 0.0
    drift_med = drift_p95 = 0.0
    missed_count = 0

    if rend_ink is not None:
        orig_eval = (
            cv2.resize(orig_gray, (ew, eh), interpolation=cv2.INTER_AREA) < 200
            if (ew, eh) != (w, h)
            else orig_ink
        )
        dt_o = cv2.distanceTransform((~orig_eval).astype(np.uint8), cv2.DIST_L2, 5)
        dt_r = cv2.distanceTransform((~rend_ink).astype(np.uint8), cv2.DIST_L2, 5)
        d_r2o = dt_o[rend_ink] if rend_ink.any() else np.array([999.0])
        d_o2r = dt_r[orig_eval] if orig_eval.any() else np.array([999.0])

        recall_2 = round(float((d_o2r <= 2.0).mean()), 4)
        recall_4 = round(float((d_o2r <= 4.0).mean()), 4)
        prec_2 = round(float((d_r2o <= 2.0).mean()), 4)
        prec_4 = round(float((d_r2o <= 4.0).mean()), 4)
        drift_med = round(float(np.median(d_r2o)), 2)
        drift_p95 = round(float(np.percentile(d_r2o, 95)), 2)

        # Find contiguous clusters of source ink far from any SVG stroke (> 5 px)
        missed_mask = (orig_eval & (dt_r > 5.0)).astype(np.uint8)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
        clustered = cv2.dilate(missed_mask, kernel)
        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(clustered)
        inv_scale = 1.0 / eval_scale
        for lbl in range(1, num_labels):
            x, y, bw, bh, _ = stats[lbl]
            raw_ink = int(missed_mask[y : y + bh, x : x + bw].sum())
            if raw_ink < min_missed_area_px:
                continue
            missed_count += 1
            if len(unresolved) < 60:
                unresolved.append(
                    UnresolvedRegion(
                        region=SourceRegion(
                            x0=round(x * inv_scale, 1),
                            y0=round(y * inv_scale, 1),
                            x1=round((x + bw) * inv_scale, 1),
                            y1=round((y + bh) * inv_scale, 1),
                        ),
                        reason="unvectorized_ink",
                        ink_pixels=raw_ink,
                    )
                )

    ir.unresolved_regions = unresolved
    ir.validation.coverage_recall = recall_2
    ir.validation.coverage_precision = prec_2
    ir.validation.vector_recall = recall_4
    ir.validation.vector_precision = prec_4
    ir.digitization_status = (
        "exact_candidate"
        if recall_4 >= 0.92 and prec_4 >= 0.88 and flagged == 0 and missed_count == 0
        else "review_required"
    )

    return RasterGuardReport(
        recall_2px=recall_2,
        recall_4px=recall_4,
        precision_2px=prec_2,
        precision_4px=prec_4,
        drift_med_px=drift_med,
        drift_p95_px=drift_p95,
        validated_entities=validated,
        flagged_entities=flagged,
        missed_regions=missed_count,
    )
