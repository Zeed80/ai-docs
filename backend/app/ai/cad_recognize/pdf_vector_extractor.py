"""Native vector PDF inspection & direct CAD IR extraction (Zero-GPU Variant 1).

Many industrial drawings arrive as PDFs exported directly from AutoCAD, KOMPAS-3D,
or SolidWorks. Those PDFs already store exact mathematical lines, curves, and text
entities. Rasterising them to PNG and re-tracing pixels introduces quantisation error
and burns CPU/GPU time unnecessarily.

This module:
  1. Inspects a PDF page to decide whether it is a true native vector CAD drawing
     (Variant 1: direct lossless PDF -> CadIR/DXF/SVG in < 0.3s) or a raster scan
     wrapped inside PDF (Variant 2: route to `views` + VLM engineering reading).
  2. Extracts native vector paths and text spans directly into a validated `CadIR`
     with exact true scale (`mm_per_px = 25.4 / dpi`) and GOST 2.104 title-block hints.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from statistics import median
from typing import Any

import structlog

from app.ai.cad_ir import CadIR, SourceInfo
from app.ai.cad_ir.schema import (
    Arc,
    Circle,
    LineClass,
    Point,
    Polyline,
    Segment,
    SheetInfo,
    TextEntity,
    WidthClass,
)

logger = structlog.get_logger()

# GOST 2.301 / ISO 216 standard drawing sheet dimensions (short x long edge, mm)
_STANDARD_SHEETS_MM: tuple[tuple[str, float, float], ...] = (
    ("A4", 210.0, 297.0),
    ("A3", 297.0, 420.0),
    ("A2", 420.0, 594.0),
    ("A1", 594.0, 841.0),
    ("A0", 841.0, 1189.0),
)


@dataclass(slots=True)
class PdfVectorInspection:
    is_vector_drawing: bool
    page_count: int
    primitive_count: int
    text_span_count: int
    raster_area_ratio: float
    width_pt: float
    height_pt: float


def inspect_pdf_vector_page(pdf_bytes: bytes, page_index: int = 0) -> PdfVectorInspection:
    """Inspect a PDF page to distinguish native CAD vector drawings from scanned PDFs."""
    import fitz

    with fitz.open(stream=pdf_bytes, filetype="pdf") as pdf:
        page_count = len(pdf)
        if page_count == 0:
            return PdfVectorInspection(False, 0, 0, 0, 0.0, 0.0, 0.0)
        idx = max(0, min(page_index, page_count - 1))
        page = pdf[idx]
        width_pt = float(page.rect.width)
        height_pt = float(page.rect.height)
        page_area = max(width_pt * height_pt, 1.0)

        primitive_count = 0
        try:
            for path in page.get_drawings():
                primitive_count += len(path.get("items") or ())
        except Exception as exc:
            logger.debug("pdf_vector_inspect_drawings_failed", error=str(exc))

        text_span_count = 0
        try:
            text_dict = page.get_text("dict")
            for blk in text_dict.get("blocks") or ():
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines") or ():
                    for sp in ln.get("spans") or ():
                        if str(sp.get("text") or "").strip():
                            text_span_count += 1
        except Exception as exc:
            logger.debug("pdf_vector_inspect_text_failed", error=str(exc))

        raster_area = 0.0
        try:
            for img in page.get_images(full=True):
                xref = img[0]
                for rect in page.get_image_rects(xref):
                    raster_area += max(float(rect.get_area()), 0.0)
        except Exception as exc:
            logger.debug("pdf_vector_inspect_images_failed", error=str(exc))

        raster_ratio = min(1.0, raster_area / page_area)
        is_vector = primitive_count >= 25 and raster_ratio < 0.60
        return PdfVectorInspection(
            is_vector_drawing=is_vector,
            page_count=page_count,
            primitive_count=primitive_count,
            text_span_count=text_span_count,
            raster_area_ratio=round(raster_ratio, 4),
            width_pt=width_pt,
            height_pt=height_pt,
        )


def _detect_sheet_format(width_mm: float, height_mm: float) -> tuple[str, str]:
    """Match physical PDF page size (mm) to closest GOST sheet format + orientation."""
    orientation = "landscape" if width_mm >= height_mm else "portrait"
    short_mm, long_mm = sorted((width_mm, height_mm))
    best_name = "A4"
    best_err = float("inf")
    for name, s_mm, l_mm in _STANDARD_SHEETS_MM:
        err = abs(short_mm - s_mm) / s_mm + abs(long_mm - l_mm) / l_mm
        if err < best_err:
            best_err = err
            best_name = name
    return best_name, orientation


def _classify_stroke(
    width_pt: float,
    dashes: str | None,
    main_width_pt: float,
) -> tuple[LineClass, WidthClass]:
    """Map PDF stroke width & dash pattern to GOST 2.303 line_class / width_class."""
    dash_str = (dashes or "").strip()
    if dash_str and dash_str != "[] 0":
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", dash_str)]
        # Dash-dot-dash pattern (4+ dash/gap numbers with distinct lengths) -> axis/centerline
        if len(nums) >= 4 and (max(nums[:4]) / max(min(nums[:4]), 0.01) >= 2.0):
            return "axis", "thin"
        return "hidden", "thin"
    if width_pt >= main_width_pt * 0.72:
        return "contour", "main"
    return "thin", "thin"


def _cubic_bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 12,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        t = k / steps
        mt = 1.0 - t
        x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
        y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
        pts.append((x, y))
    return pts


def _try_fit_circle(points: list[tuple[float, float]]) -> tuple[float, float, float] | None:
    """Return (cx, cy, r) when closed curve points lie on a circle within 1.5% radial tolerance."""
    if len(points) < 8:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    cx = (min(xs) + max(xs)) * 0.5
    cy = (min(ys) + max(ys)) * 0.5
    rx = (max(xs) - min(xs)) * 0.5
    ry = (max(ys) - min(ys)) * 0.5
    if rx <= 1.0 or ry <= 1.0:
        return None
    if abs(rx - ry) / max(rx, ry) > 0.03:
        return None
    r = (rx + ry) * 0.5
    max_dev = max(abs(math.hypot(x - cx, y - cy) - r) for x, y in points)
    if max_dev <= max(0.75, 0.015 * r):
        return cx, cy, r
    return None


def _extract_stamp_hints(
    texts: list[TextEntity],
    width_px: int,
    height_px: int,
    mm_per_px: float,
) -> dict[str, Any]:
    """Extract GOST 2.104 title block hints from text entities in the bottom-right 190x60 mm zone."""
    stamp_x0 = max(0.0, width_px - 195.0 / mm_per_px)
    stamp_y0 = max(0.0, height_px - 65.0 / mm_per_px)
    stamp_texts = [
        t.text.strip()
        for t in texts
        if t.position.x >= stamp_x0 and t.position.y >= stamp_y0 and t.text.strip()
    ]
    joined = " | ".join(stamp_texts)
    hints: dict[str, Any] = {"stamp_text_count": len(stamp_texts)}

    desig_m = re.search(r"\b[А-ЯЁA-Z]{2,5}\.\d{4,6}\.\d{2,4}(?:-\d{2})?(?:\s*СБ)?\b", joined)
    if desig_m:
        hints["designation"] = desig_m.group(0).strip()
    scale_m = re.search(r"\b(\d+:\d+)\b", joined)
    if scale_m:
        hints["scale"] = scale_m.group(1)
    mat_m = re.search(
        r"\b(?:Сталь\s*\w+|Ст\d\w*|40Х\w*|12Х18Н10Т|09Г2С|СЧ\d{2}(?:-\d{2})?|ВЧ\d{2}|Д16Т|АМг\d|БрАЖ[\w-]+)(?:\s+ГОСТ\s*[\d-]+)?",
        joined,
        re.IGNORECASE,
    )
    if mat_m:
        hints["material"] = mat_m.group(0).strip()
    if stamp_texts:
        hints["stamp_texts"] = stamp_texts[:40]
    return hints


def extract_cad_ir_from_vector_pdf(
    pdf_bytes: bytes,
    *,
    page_index: int = 0,
    dpi: int = 300,
    source_sha256: str = "",
    sheet_format_hint: str | None = None,
) -> tuple[CadIR, bytes, dict[str, Any]]:
    """Extract lossless 2D CAD IR + reference PNG + report from a native vector PDF page."""
    import fitz

    scale_px = float(dpi) / 72.0
    mm_per_px = 25.4 / float(dpi)

    with fitz.open(stream=pdf_bytes, filetype="pdf") as pdf:
        idx = max(0, min(page_index, len(pdf) - 1))
        page = pdf[idx]
        width_pt = float(page.rect.width)
        height_pt = float(page.rect.height)
        width_mm = width_pt * 25.4 / 72.0
        height_mm = height_pt * 25.4 / 72.0

        pix = page.get_pixmap(matrix=fitz.Matrix(scale_px, scale_px), alpha=False)
        width_px = int(pix.width)
        height_px = int(pix.height)
        rendered_png = pix.tobytes("png")

        drawings = page.get_drawings()
        stroke_widths = [
            float(d.get("width") or 0.0) for d in drawings if (d.get("width") or 0.0) > 0.01
        ]
        # Main contour width is typically the upper quartile of stroke widths in CAD PDFs.
        if stroke_widths:
            sorted_w = sorted(stroke_widths)
            main_w = max(sorted_w[int(len(sorted_w) * 0.75)], median(sorted_w), 0.5)
        else:
            main_w = 0.7

        entities: list[Segment | Circle | Arc | Polyline | TextEntity] = []
        seg_count = 0
        circle_count = 0
        poly_count = 0

        for path in drawings:
            items = path.get("items") or ()
            if not items:
                continue
            w_pt = float(path.get("width") or main_w)
            dashes = path.get("dashes")
            line_class, width_class = _classify_stroke(w_pt, dashes, main_w)

            # Check if the whole path is a closed Bezier circle (4 cubic segments).
            if len(items) == 4 and all(it[0] == "c" for it in items):
                sampled: list[tuple[float, float]] = []
                for it in items:
                    pts = _cubic_bezier_points(
                        (it[1].x * scale_px, it[1].y * scale_px),
                        (it[2].x * scale_px, it[2].y * scale_px),
                        (it[3].x * scale_px, it[3].y * scale_px),
                        (it[4].x * scale_px, it[4].y * scale_px),
                        steps=8,
                    )
                    sampled.extend(pts[:-1])
                fitted = _try_fit_circle(sampled)
                if fitted is not None:
                    cx, cy, r = fitted
                    entities.append(
                        Circle(
                            center=Point(x=round(cx, 2), y=round(cy, 2)),
                            radius=round(r, 2),
                            line_class=line_class,
                            width_class=width_class,
                            origin="cv",
                            assurance="observed",
                            confidence=1.0,
                        )
                    )
                    circle_count += 1
                    continue

            for it in items:
                kind = it[0]
                if kind == "l":
                    p1, p2 = it[1], it[2]
                    x1, y1 = p1.x * scale_px, p1.y * scale_px
                    x2, y2 = p2.x * scale_px, p2.y * scale_px
                    if math.hypot(x2 - x1, y2 - y1) < 0.5:
                        continue
                    entities.append(
                        Segment(
                            p1=Point(x=round(x1, 2), y=round(y1, 2)),
                            p2=Point(x=round(x2, 2), y=round(y2, 2)),
                            line_class=line_class,
                            width_class=width_class,
                            origin="cv",
                            assurance="observed",
                            confidence=1.0,
                        )
                    )
                    seg_count += 1
                elif kind == "re":
                    rect = it[1]
                    x0, y0 = rect.x0 * scale_px, rect.y0 * scale_px
                    x1, y1 = rect.x1 * scale_px, rect.y1 * scale_px
                    if abs(x1 - x0) < 0.5 or abs(y1 - y0) < 0.5:
                        continue
                    entities.append(
                        Polyline(
                            points=[
                                Point(x=round(x0, 2), y=round(y0, 2)),
                                Point(x=round(x1, 2), y=round(y0, 2)),
                                Point(x=round(x1, 2), y=round(y1, 2)),
                                Point(x=round(x0, 2), y=round(y1, 2)),
                            ],
                            closed=True,
                            line_class=line_class,
                            width_class=width_class,
                            origin="cv",
                            assurance="observed",
                            confidence=1.0,
                        )
                    )
                    poly_count += 1
                elif kind == "qu":
                    q = it[1]
                    entities.append(
                        Polyline(
                            points=[
                                Point(x=round(q.ul.x * scale_px, 2), y=round(q.ul.y * scale_px, 2)),
                                Point(x=round(q.ur.x * scale_px, 2), y=round(q.ur.y * scale_px, 2)),
                                Point(x=round(q.lr.x * scale_px, 2), y=round(q.lr.y * scale_px, 2)),
                                Point(x=round(q.ll.x * scale_px, 2), y=round(q.ll.y * scale_px, 2)),
                            ],
                            closed=True,
                            line_class=line_class,
                            width_class=width_class,
                            origin="cv",
                            assurance="observed",
                            confidence=1.0,
                        )
                    )
                    poly_count += 1
                elif kind == "c":
                    pts = _cubic_bezier_points(
                        (it[1].x * scale_px, it[1].y * scale_px),
                        (it[2].x * scale_px, it[2].y * scale_px),
                        (it[3].x * scale_px, it[3].y * scale_px),
                        (it[4].x * scale_px, it[4].y * scale_px),
                        steps=10,
                    )
                    entities.append(
                        Polyline(
                            points=[Point(x=round(x, 2), y=round(y, 2)) for x, y in pts],
                            closed=False,
                            line_class=line_class,
                            width_class=width_class,
                            origin="cv",
                            assurance="observed",
                            confidence=1.0,
                        )
                    )
                    poly_count += 1

        # Extract native PDF text spans with exact coordinates and rotation
        text_entities: list[TextEntity] = []
        text_dict = page.get_text("dict")
        for blk in text_dict.get("blocks") or ():
            if blk.get("type") != 0:
                continue
            for ln in blk.get("lines") or ():
                dx, dy = ln.get("dir", (1.0, 0.0))
                rot_deg = round(math.degrees(math.atan2(dy, dx)), 1)
                for sp in ln.get("spans") or ():
                    txt = str(sp.get("text") or "").strip()
                    if not txt:
                        continue
                    ox, oy = sp.get("origin") or (sp["bbox"][0], sp["bbox"][3])
                    font_size_pt = max(float(sp.get("size") or 8.0), 2.0)
                    height_mm_txt = max(1.5, round(font_size_pt * 25.4 / 72.0, 2))
                    te = TextEntity(
                        position=Point(x=round(ox * scale_px, 2), y=round(oy * scale_px, 2)),
                        text=txt,
                        height=height_mm_txt,
                        rotation=rot_deg,
                        anchor="start",
                        origin="cv",
                        assurance="observed",
                        confidence=1.0,
                    )
                    text_entities.append(te)
                    entities.append(te)

    detected_fmt, orientation = _detect_sheet_format(width_mm, height_mm)
    eff_fmt = sheet_format_hint or detected_fmt
    stamp_hints = _extract_stamp_hints(text_entities, width_px, height_px, mm_per_px)

    ir = CadIR(
        source=SourceInfo(
            image_width=width_px,
            image_height=height_px,
            kind="import",
        ),
        scale=mm_per_px,
        scale_source="dpi",
        sheet=SheetInfo(
            format=eff_fmt,
            width_mm=round(width_mm, 1),
            height_mm=round(height_mm, 1),
            title_block=stamp_hints,
        ),
        entities=entities,
        digitization_status="exact_candidate",
        recognizer_used="cv",
    )

    report = {
        "source_mode": "pdf_vector",
        "page_index": idx,
        "dpi": dpi,
        "sheet_format": eff_fmt,
        "orientation": orientation,
        "entities_total": len(entities),
        "segments": seg_count,
        "circles": circle_count,
        "polylines": poly_count,
        "texts": len(text_entities),
        "stamp_hints": stamp_hints,
    }
    return ir, rendered_png, report
