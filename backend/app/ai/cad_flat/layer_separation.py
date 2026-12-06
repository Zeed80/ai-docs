"""Pre-vectorization layer separation for 2D CAD sheets (Text vs Pure Linework).

Prevents neural/CV vectorizers from converting text glyphs into noisy ``<path>``
scribbles while keeping continuous drawing frames, table borders, and leader
lines completely intact.
"""

from __future__ import annotations

import math

import cv2
import numpy as np

from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Point,
    Polyline,
    Segment,
    SourceRegion,
    TextEntity,
)


def _overlaps_existing(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    if inter / min(area_a, area_b) >= 0.38:
        return True
    return (inter / max(1e-6, area_a + area_b - inter)) >= 0.22


def detect_raster_text_regions(
    cleaned_png: bytes,
    existing_texts: list[TextEntity],
    *,
    max_new_regions: int = 120,
) -> list[TextEntity]:
    """Detect glyph-sized connected components on the raster and group them into text lines.

    Returns placeholder ``TextEntity`` objects (tagged ``evidence=["raster_text_candidate"]``)
    for regions not already covered by ``existing_texts``. Downstream batch VLM OCR confirms
    real text and drops false positives (``null``).
    """
    arr = np.frombuffer(cleaned_png, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return []
    h, w = gray.shape[:2]
    ink = (gray < 205).astype(np.uint8)
    if not ink.any():
        return []

    # Remove long horizontal and vertical lines so glyphs touching table borders separate cleanly.
    long_h = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, max(35, w // 40)), np.uint8))
    long_v = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((max(35, h // 40), 1), np.uint8))
    no_lines = ink & (1 - cv2.dilate(long_h | long_v, np.ones((3, 3), np.uint8)))

    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(no_lines, 8)
    glyph_mask = np.zeros((h, w), dtype=np.uint8)
    glyph_boxes: list[tuple[int, int, int, int]] = []
    for idx in range(1, count):
        bx, by, bw, bh, area = (int(v) for v in stats[idx])
        if not (7 <= bh <= 52 and 2 <= bw <= 60):
            continue
        if area < 10 or area > 0.85 * bw * bh:
            continue
        aspect = bw / max(1.0, float(bh))
        if not (0.12 <= aspect <= 4.5):
            continue
        glyph_mask[by : by + bh, bx : bx + bw] = 255
        glyph_boxes.append((bx, by, bw, bh))

    if not glyph_mask.any():
        return []

    # Group horizontally adjacent glyphs into single-line word/phrase bounding boxes.
    grouped = cv2.dilate(glyph_mask, np.ones((3, 17), np.uint8))
    g_count, _g_labels, g_stats, _g_c = cv2.connectedComponentsWithStats(grouped, 8)

    existing_boxes: list[tuple[float, float, float, float]] = []
    for ent in existing_texts:
        if ent.source_region is not None:
            r = ent.source_region
            existing_boxes.append((r.x0, r.y0, r.x1, r.y1))
        else:
            est_w = max(20.0, len(ent.text) * ent.height * 0.62)
            est_h = max(12.0, ent.height * 1.3)
            if abs(ent.rotation) >= 45.0:
                # Vertical (-90 deg) text runs vertically around position.y
                cx0 = ent.position.x - est_h
                cy0 = ent.position.y - (est_w * 0.5 if ent.anchor == "middle" else est_w)
                existing_boxes.append((cx0, cy0, cx0 + est_h * 1.3, cy0 + est_w))
            else:
                cx = ent.position.x - (est_w * 0.5 if ent.anchor == "middle" else 0.0)
                cy = ent.position.y - est_h * 0.85
                existing_boxes.append((cx, cy, cx + est_w, cy + est_h))

    candidates: list[tuple[int, TextEntity]] = []
    for idx in range(1, g_count):
        bx, by, bw, bh, _area = (int(v) for v in g_stats[idx])
        # Undo horizontal dilation padding on both sides.
        x0 = max(0, bx + 6)
        x1 = min(w, bx + bw - 6)
        y0 = max(0, by)
        y1 = min(h, by + bh)
        rw, rh = x1 - x0, y1 - y0
        if rw < 14 or rh < 8 or rh > 70 or rw > 0.65 * w:
            continue
        # Measure actual glyph heights inside this candidate box to reject merged
        # multi-row/symbol blobs and prevent giant oversized text fonts.
        inner_bhs = [
            gbh
            for gbx, gby, gbw, gbh in glyph_boxes
            if gbx + gbw > x0 and gbx < x1 and gby + gbh > y0 and gby < y1
        ]
        if not inner_bhs:
            continue
        med_bh = float(np.median(inner_bhs))
        if rh > max(28.0, 2.1 * med_bh):
            continue
        # Require ink density consistent with text (not solid fill / empty).
        density = float(no_lines[y0:y1, x0:x1].mean())
        if not (0.04 <= density <= 0.65):
            continue
        box = (float(x0), float(y0), float(x1), float(y1))
        if any(_overlaps_existing(box, eb) for eb in existing_boxes):
            continue
        est_height = max(9.0, min(26.0, round(med_bh * 0.92, 1)))
        ent = TextEntity(
            position=Point(x=round(float(x0), 1), y=round(float(y1) - 0.15 * rh, 1)),
            text="?",
            height=round(est_height, 1),
            anchor="start",
            line_class="dim",
            width_class="thin",
            origin="cv",
            assurance="observed",
            evidence=["raster_text_candidate"],
            source_region=SourceRegion(
                x0=round(float(x0), 1),
                y0=round(float(y0), 1),
                x1=round(float(x1), 1),
                y1=round(float(y1), 1),
            ),
        )
        candidates.append((rw * rh, ent))

    candidates.sort(key=lambda item: -item[0])
    return [ent for _area, ent in candidates[:max_new_regions]]


def erase_text_ink_from_raster(
    cleaned_png: bytes,
    texts: list[TextEntity],
    *,
    pad_px: int = 2,
) -> bytes:
    """Erase confirmed text glyph ink to pure white while preserving crossing linework.

    Only removes connected ink components whose bounding box fits inside the
    text's ``source_region`` (so continuous frame borders, table grid lines,
    and long dimension/leader lines passing through or bordering the box stay
    completely untouched).
    """
    arr = np.frombuffer(cleaned_png, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or not texts:
        return cleaned_png
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    ink = (gray < 205).astype(np.uint8)
    if not ink.any():
        return cleaned_png

    # Global connected components on ink so we know each component's full sheet bbox.
    count, labels, stats, _c = cv2.connectedComponentsWithStats(ink, 8)
    erase_mask = np.zeros((h, w), dtype=np.uint8)

    for ent in texts:
        if "raster_text_candidate" in (ent.evidence or []) and ent.text.strip() in ("", "?"):
            continue
        r = ent.source_region
        if r is None:
            continue
        x0 = max(0, int(math.floor(r.x0)) - pad_px)
        y0 = max(0, int(math.floor(r.y0)) - pad_px)
        x1 = min(w, int(math.ceil(r.x1)) + pad_px)
        y1 = min(h, int(math.ceil(r.y1)) + pad_px)
        if x1 <= x0 or y1 <= y0:
            continue
        rw, rh = x1 - x0, y1 - y0
        roi_labels = labels[y0:y1, x0:x1]
        comp_ids = np.unique(roi_labels)
        for cid in comp_ids:
            if cid == 0:
                continue
            cx, cy, cw, ch, _area = (int(v) for v in stats[cid])
            # Erase only glyph-sized components contained within/near this text box.
            # Long frame/table/leader lines extend well outside the text box and are preserved.
            if cw <= max(rw * 1.15, 24) and ch <= max(rh * 1.25, 24):
                sub = roi_labels == cid
                erase_mask[y0:y1, x0:x1][sub] = 255

    if not erase_mask.any():
        return cleaned_png

    # Mildly dilate erase mask by 1px to clear anti-aliased glyph halos without cutting adjacent lines.
    erase_mask = cv2.dilate(erase_mask, np.ones((3, 3), np.uint8))
    out = img.copy()
    out[erase_mask > 0] = (255, 255, 255)
    ok, buf = cv2.imencode(".png", out)
    return buf.tobytes() if ok else cleaned_png


def purge_vector_glyph_scribbles(ir: CadIR, *, max_scribble_span_px: float = 52.0) -> int:
    """Remove short neural vector fragments strictly inside confirmed TextEntity regions.

    Unlimited-SVG often emits both ``<text>`` and overlapping short ``<path>``
    squiggles for the same letters. Purging short geometry fully contained in a
    confirmed text box keeps the vector output clean while preserving long
    leaders, underlines, and table borders that pass through or touch the box.
    """
    text_boxes: list[tuple[float, float, float, float]] = []
    for ent in ir.entities:
        if not isinstance(ent, TextEntity) or ent.source_region is None:
            continue
        if ent.text.strip() in ("", "?"):
            continue
        r = ent.source_region
        text_boxes.append((r.x0 - 2.0, r.y0 - 2.0, r.x1 + 2.0, r.y1 + 2.0))
    if not text_boxes:
        return 0

    def _inside_any(bx0: float, by0: float, bx1: float, by1: float) -> bool:
        if (bx1 - bx0) > max_scribble_span_px or (by1 - by0) > max_scribble_span_px:
            return False
        for tx0, ty0, tx1, ty1 in text_boxes:
            if bx0 >= tx0 and by0 >= ty0 and bx1 <= tx1 and by1 <= ty1:
                return True
        return False

    kept = []
    purged = 0
    for ent in ir.entities:
        if isinstance(ent, Segment):
            bx0, bx1 = min(ent.p1.x, ent.p2.x), max(ent.p1.x, ent.p2.x)
            by0, by1 = min(ent.p1.y, ent.p2.y), max(ent.p1.y, ent.p2.y)
            if _inside_any(bx0, by0, bx1, by1):
                purged += 1
                continue
        elif isinstance(ent, Polyline) and ent.points:
            xs = [p.x for p in ent.points]
            ys = [p.y for p in ent.points]
            if _inside_any(min(xs), min(ys), max(xs), max(ys)):
                purged += 1
                continue
        elif isinstance(ent, Arc):
            r = ent.radius
            if _inside_any(ent.center.x - r, ent.center.y - r, ent.center.x + r, ent.center.y + r):
                purged += 1
                continue
        elif getattr(ent, "type", None) == "circle" and getattr(ent, "radius", 99.0) <= 8.0:
            r = ent.radius
            if _inside_any(ent.center.x - r, ent.center.y - r, ent.center.x + r, ent.center.y + r):
                purged += 1
                continue
        kept.append(ent)

    ir.entities = kept
    return purged


__all__ = [
    "detect_raster_text_regions",
    "erase_text_ink_from_raster",
    "purge_vector_glyph_scribbles",
]
