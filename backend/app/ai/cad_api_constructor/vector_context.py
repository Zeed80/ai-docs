"""Exact vector drawing context extraction (DXF / DWG / Vector PDF / CadIR -> 3D).

Builds a structured Stage-1 :class:`SheetReading` directly from lossless vector
``CadIR`` geometry, dimensions, annotations, and title block metadata without
spending any VLM OCR calls.
"""

from __future__ import annotations

import io
import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from app.ai.cad_ir.schema import (
    AnnotationEntity,
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    HatchRegion,
    Polyline,
    Segment,
    TextEntity,
)

if TYPE_CHECKING:
    from app.ai.cad_api_constructor.pipeline import SheetReading

_DIAM_RE = re.compile(r"[Ø∅ø]\s*\d+(?:[.,]\d+)?(?:\s*[A-Za-zА-Яа-я]\d+)?")
_THREAD_RE = re.compile(r"\b[MМ]\s*\d+(?:[.,]\d+)?(?:\s*[x×х]\s*\d+(?:[.,]\d+)?)?\b")
_RAD_RE = re.compile(r"\bR\s*\d+(?:[.,]\d+)?\b", re.IGNORECASE)
_CHAMFER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*[x×х]\s*45°?")


def _entity_bbox_px(entity: Any) -> tuple[float, float, float, float] | None:
    if isinstance(entity, Segment):
        return (
            min(entity.p1.x, entity.p2.x),
            min(entity.p1.y, entity.p2.y),
            max(entity.p1.x, entity.p2.x),
            max(entity.p1.y, entity.p2.y),
        )
    if isinstance(entity, Polyline):
        xs = [p.x for p in entity.points]
        ys = [p.y for p in entity.points]
        return (min(xs), min(ys), max(xs), max(ys))
    if isinstance(entity, (Circle, Arc)):
        return (
            entity.center.x - entity.radius,
            entity.center.y - entity.radius,
            entity.center.x + entity.radius,
            entity.center.y + entity.radius,
        )
    return None


def _cluster_view_bboxes(
    boxes: list[tuple[float, float, float, float]],
    *,
    gap_px: float,
    sheet_area_px: float,
) -> list[tuple[float, float, float, float]]:
    """Group nearby contour primitives into orthogonal drawing view regions."""
    # Filter individual border/title-block full-sheet frames (>65% sheet area).
    area_limit = 0.65 * max(sheet_area_px, 1.0)
    filtered = [b for b in boxes if ((b[2] - b[0]) * (b[3] - b[1])) <= area_limit]
    if not filtered:
        return []

    n = len(filtered)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        ax0, ay0, ax1, ay1 = filtered[i]
        for j in range(i + 1, n):
            bx0, by0, bx1, by1 = filtered[j]
            if (
                bx0 <= ax1 + gap_px
                and ax0 <= bx1 + gap_px
                and by0 <= ay1 + gap_px
                and ay0 <= by1 + gap_px
            ):
                union(i, j)

    groups: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
    for i, box in enumerate(filtered):
        groups[find(i)].append(box)

    merged: list[tuple[float, float, float, float]] = []
    for members in groups.values():
        x0 = min(b[0] for b in members)
        y0 = min(b[1] for b in members)
        x1 = max(b[2] for b in members)
        y1 = max(b[3] for b in members)
        bw, bh = x1 - x0, y1 - y0
        if bw >= 8.0 and bh >= 8.0 and (bw * bh) <= area_limit:
            merged.append((x0, y0, x1, y1))

    # Keep significant views sorted by area descending.
    merged.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    return merged[:8]


def _detect_pcd_patterns(
    circles_mm: list[tuple[float, float, float]],
) -> list[dict[str, Any]]:
    """Detect circular bolt-hole patterns (PCD) among equal-diameter circles."""
    by_diam: dict[float, list[tuple[float, float]]] = defaultdict(list)
    for cx, cy, diam in circles_mm:
        key = round(diam, 2)
        if key >= 1.0:
            by_diam[key].append((cx, cy))

    patterns: list[dict[str, Any]] = []
    for diam, centers in sorted(by_diam.items()):
        if len(centers) < 3 or len(centers) > 64:
            continue
        mx = sum(c[0] for c in centers) / len(centers)
        my = sum(c[1] for c in centers) / len(centers)
        radii = [math.hypot(cx - mx, cy - my) for cx, cy in centers]
        mean_r = sum(radii) / len(radii)
        if mean_r < max(2.0, diam * 0.6):
            continue
        if max(abs(r - mean_r) for r in radii) <= 0.5:
            patterns.append(
                {
                    "count": len(centers),
                    "hole_diameter_mm": round(diam, 3),
                    "pcd_mm": round(2.0 * mean_r, 2),
                    "center_mm": [round(mx, 2), round(my, 2)],
                }
            )
    return patterns


def extract_vector_summary(ir: CadIR) -> dict[str, Any]:
    """Extract lossless metric dimensions, geometry features, views, and notes from CadIR."""
    mm_per_px = float(ir.scale or 0.25)
    tb = dict((ir.sheet.title_block if ir.sheet else None) or {})
    if getattr(ir, "scale_source", None) == "dpi":
        raw_sc = str(tb.get("scale") or "").strip()
        m_sc = re.match(r"^(\d+(?:[.,]\d+)?)\s*:\s*(\d+(?:[.,]\d+)?)$", raw_sc)
        if m_sc:
            num = float(m_sc.group(1).replace(",", "."))
            den = float(m_sc.group(2).replace(",", "."))
            if num > 0 and den > 0:
                mm_per_px = mm_per_px * (den / num)
    contour_boxes: list[tuple[float, float, float, float]] = []
    circles_mm: list[tuple[float, float, float]] = []
    arcs_mm: list[float] = []
    dim_lines: list[str] = []
    ann_lines: list[str] = []
    text_lines: list[str] = []
    raw_labels: list[str] = []
    # Raw coordinate-bound label tuples: (clean_text, [x0, y0, x1, y1], source_kind)
    located_labels: list[tuple[str, list[float], str]] = []
    hatch_boxes: list[tuple[float, float, float, float]] = []
    has_axis = False
    has_hatch = False

    def _add_label(
        tok: str, bbox_px: list[float] | None = None, source_kind: str = "label"
    ) -> None:
        clean = tok.strip().replace("∅", "Ø").replace("ø", "Ø")
        if not clean:
            return
        if clean not in raw_labels:
            raw_labels.append(clean)
        if bbox_px is not None and len(bbox_px) >= 4:
            x0, y0, x1, y1 = (float(v) for v in bbox_px[:4])
            if x1 < x0:
                x0, x1 = x1, x0
            if y1 < y0:
                y0, y1 = y1, y0
            if (x1 - x0) < 16.0:
                mx = 0.5 * (x0 + x1)
                x0, x1 = mx - 8.0, mx + 8.0
            if (y1 - y0) < 16.0:
                my = 0.5 * (y0 + y1)
                y0, y1 = my - 8.0, my + 8.0
            located_labels.append(
                (clean, [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)], source_kind)
            )

    for entity in ir.entities:
        line_cls = getattr(entity, "line_class", None)
        if line_cls == "axis":
            has_axis = True
        if isinstance(entity, HatchRegion) or line_cls == "hatch":
            has_hatch = True
            if isinstance(entity, HatchRegion) and entity.boundary:
                hxs = [p.x for p in entity.boundary]
                hys = [p.y for p in entity.boundary]
                hatch_boxes.append((min(hxs), min(hys), max(hxs), max(hys)))
            elif isinstance(entity, (Segment, Polyline)):
                hbox = _entity_bbox_px(entity)
                if hbox is not None:
                    hatch_boxes.append(hbox)

        if isinstance(entity, (Segment, Polyline, Circle, Arc)) and line_cls == "contour":
            box = _entity_bbox_px(entity)
            if box is not None:
                contour_boxes.append(box)

        if isinstance(entity, Circle):
            diam_mm = round(2.0 * entity.radius * mm_per_px, 3)
            cx_mm = round(entity.center.x * mm_per_px, 2)
            cy_mm = round(entity.center.y * mm_per_px, 2)
            circles_mm.append((cx_mm, cy_mm, diam_mm))
            if line_cls == "contour" and diam_mm >= 1.0:
                cbox = _entity_bbox_px(entity)
                if cbox is not None:
                    _add_label(f"Ø{round(diam_mm, 2):g}", list(cbox), "circle")
        elif isinstance(entity, Arc):
            r_mm = round(entity.radius * mm_per_px, 3)
            arcs_mm.append(r_mm)
        elif isinstance(entity, DimensionEntity):
            val = entity.value_mm
            txt = (entity.text or "").strip()
            dim_bbox = [
                min(entity.p1.x, entity.p2.x),
                min(entity.p1.y, entity.p2.y),
                max(entity.p1.x, entity.p2.x),
                max(entity.p1.y, entity.p2.y),
            ]
            parts: list[str] = [entity.kind]
            if txt:
                parts.append(repr(txt))
            if val is not None:
                parts.append(f"{round(float(val), 3):g} мм")
            if entity.fit:
                parts.append(f"посадка={entity.fit}")
            if entity.tolerance:
                parts.append(f"допуск={entity.tolerance}")
            if entity.thread:
                parts.append(f"резьба={entity.thread}")
                _add_label(entity.thread, dim_bbox, "dimension")
            dim_lines.append(" ".join(parts))
            if txt:
                _add_label(txt, dim_bbox, "dimension")
            elif val is not None and val >= 1.0:
                if entity.kind == "diameter":
                    _add_label(f"Ø{round(float(val), 3):g}", dim_bbox, "dimension")
                elif entity.kind == "radial":
                    _add_label(f"R{round(float(val), 3):g}", dim_bbox, "dimension")
                else:
                    _add_label(f"{round(float(val), 3):g}", dim_bbox, "dimension")
        elif isinstance(entity, AnnotationEntity):
            txt = (entity.text or entity.value or "").strip()
            if txt:
                ann_lines.append(f"{entity.kind}: {txt}")
                ah = max(12.0, float(entity.height or 12.0))
                aw = max(24.0, len(txt) * ah * 0.6)
                abox = [
                    entity.position.x,
                    entity.position.y - ah,
                    entity.position.x + aw,
                    entity.position.y + 4.0,
                ]
                for m in _THREAD_RE.findall(txt):
                    _add_label(m, abox, "annotation")
        elif isinstance(entity, TextEntity):
            txt = (entity.text or "").strip()
            if txt and txt not in text_lines:
                text_lines.append(txt)
                th = max(12.0, float(entity.height or 12.0))
                tw = max(24.0, len(txt) * th * 0.6)
                if entity.anchor == "middle":
                    tbox = [
                        entity.position.x - 0.5 * tw,
                        entity.position.y - th,
                        entity.position.x + 0.5 * tw,
                        entity.position.y + 4.0,
                    ]
                else:
                    tbox = [
                        entity.position.x,
                        entity.position.y - th,
                        entity.position.x + tw,
                        entity.position.y + 4.0,
                    ]
                for pat in (_DIAM_RE, _THREAD_RE, _RAD_RE, _CHAMFER_RE):
                    for m in pat.findall(txt):
                        _add_label(m, tbox, "text")

    sheet_w_px = float(ir.source.image_width or 1)
    sheet_h_px = float(ir.source.image_height or 1)
    gap_px = max(12.0, 12.0 / max(mm_per_px, 1e-4))
    view_boxes = _cluster_view_bboxes(
        contour_boxes,
        gap_px=gap_px,
        sheet_area_px=sheet_w_px * sheet_h_px,
    )
    views_info: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []
    for idx, (x0, y0, x1, y1) in enumerate(view_boxes, start=1):
        w_mm = round((x1 - x0) * mm_per_px, 2)
        h_mm = round((y1 - y0) * mm_per_px, 2)
        view_has_hatch = any(
            hb[0] <= x1 and hb[2] >= x0 and hb[1] <= y1 and hb[3] >= y0 for hb in hatch_boxes
        )
        views_info.append({"index": idx, "width_mm": w_mm, "height_mm": h_mm})
        regions.append(
            {
                "id": f"v{idx}",
                "role": "front" if idx == 1 else "unknown",
                "has_hatch": view_has_hatch,
                "label": f"Вид {idx} ({w_mm:g}×{h_mm:g} мм)",
                "bbox_px": [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)],
                "size_mm": [w_mm, h_mm],
            }
        )

    from app.ai.cad_views.labels import parse_label

    def _match_view_id(bbox: list[float]) -> str | None:
        cx = 0.5 * (bbox[0] + bbox[2])
        cy = 0.5 * (bbox[1] + bbox[3])
        pad = max(24.0, gap_px * 1.5)
        best_vid: str | None = None
        best_dist = float("inf")
        for reg in regions:
            rx0, ry0, rx1, ry1 = reg["bbox_px"]
            if (rx0 - pad) <= cx <= (rx1 + pad) and (ry0 - pad) <= cy <= (ry1 + pad):
                vcx, vcy = 0.5 * (rx0 + rx1), 0.5 * (ry0 + ry1)
                dist = math.hypot(cx - vcx, cy - vcy)
                if dist < best_dist:
                    best_dist = dist
                    best_vid = str(reg["id"])
        return best_vid

    label_entries: list[dict[str, Any]] = []
    seen_entry_keys: set[tuple[str, str | None]] = set()
    # Prefer explicit dimensions/texts over raw circle fallback when deduplicating per view.
    priority_order = {"dimension": 0, "text": 1, "annotation": 2, "circle": 3}
    for clean_tok, bbox_px, src_kind in sorted(
        located_labels, key=lambda item: priority_order.get(item[2], 9)
    ):
        vid = _match_view_id(bbox_px)
        key = (clean_tok, vid)
        if key in seen_entry_keys:
            continue
        seen_entry_keys.add(key)
        parsed = parse_label(clean_tok)
        label_entries.append(
            {
                "id": f"vec_{len(label_entries) + 1}",
                "text": clean_tok,
                "bbox_px": bbox_px,
                "bbox_in_zone": bbox_px,
                "view_id": vid,
                "kind": parsed.kind,
                "origin": "label",
                "parsed": {
                    "kind": parsed.kind,
                    "value": parsed.value,
                    "raw": clean_tok,
                },
            }
        )
        if len(label_entries) >= 160:
            break

    circle_groups: dict[float, int] = defaultdict(int)
    for _, _, d in circles_mm:
        circle_groups[round(d, 2)] += 1
        _add_label(f"Ø{round(d, 2):g}")
    for r_mm in sorted({round(r, 2) for r in arcs_mm}):
        if r_mm >= 0.5:
            _add_label(f"R{r_mm:g}")

    pcd_patterns = _detect_pcd_patterns(circles_mm)
    for pat in pcd_patterns:
        _add_label(f"Ø{pat['pcd_mm']:g}")

    notes_sections: list[str] = [
        "=== ТОЧНЫЕ ВЕКТОРНЫЕ ДАННЫЕ ЧЕРТЕЖА (DXF/PDF CAD IR — без ошибок OCR) ===",
        f"Масштаб координат IR: {mm_per_px:.4f} мм/px, формат: {ir.sheet.format or tb.get('sheet_format') or 'не указан'}",
        f"Признаки ЕСКД: осевые линии={'да' if has_axis else 'нет'}, штриховка разреза={'да' if has_hatch else 'нет'}",
    ]
    if tb:
        tb_items = [
            f"{k}={v}"
            for k, v in tb.items()
            if v is not None
            and str(v).strip()
            and k in ("name", "designation", "material", "scale", "mass", "company")
        ]
        if tb_items:
            notes_sections.append("Основная надпись (штамп): " + ", ".join(tb_items))
    if views_info:
        views_txt = "; ".join(
            f"Вид {v['index']}: {v['width_mm']:g}×{v['height_mm']:g} мм" for v in views_info
        )
        notes_sections.append("Габариты контурных видов: " + views_txt)
    if circle_groups:
        c_txt = ", ".join(
            f"{cnt}×Ø{diam:g} мм" for diam, cnt in sorted(circle_groups.items(), reverse=True)[:24]
        )
        notes_sections.append("Векторные окружности на контуре: " + c_txt)
    if pcd_patterns:
        p_txt = "; ".join(
            f"{p['count']} отв. Ø{p['hole_diameter_mm']:g} на PCD Ø{p['pcd_mm']:g} мм (центр {p['center_mm']})"
            for p in pcd_patterns
        )
        notes_sections.append("Распознанные круговые массивы (PCD): " + p_txt)
    if dim_lines:
        notes_sections.append("Векторные размеры DIMENSION:\n- " + "\n- ".join(dim_lines[:80]))
    if ann_lines:
        notes_sections.append("Структурные аннотации ЕСКД:\n- " + "\n- ".join(ann_lines[:60]))
    if text_lines:
        notes_sections.append("Текстовые надписи и ТТ листа:\n- " + "\n- ".join(text_lines[:80]))

    vector_notes = "\n".join(notes_sections)
    return {
        "mm_per_px": mm_per_px,
        "views": views_info,
        "regions": regions,
        "circles_mm": circles_mm,
        "pcd_patterns": pcd_patterns,
        "has_axis": has_axis,
        "has_hatch": has_hatch,
        "title_block": tb,
        "vector_notes": vector_notes,
        "labels": raw_labels[:160],
        "label_entries": label_entries,
    }


def reading_from_cad_ir(
    ir: CadIR,
    *,
    rendered_png: bytes | None = None,
    vlm_model_name: str = "",
) -> SheetReading:
    """Build a ``SheetReading`` directly from ``CadIR`` without Stage-1 VLM calls."""
    from app.ai.cad_api_constructor.pipeline import (
        LabelRegistry,
        SheetReading,
        _encode_pil_png,
        _extract_labels_from_notes,
        _resolve_cad_vlm_model,
    )
    from app.ai.cad_ir.png_render import render_ir_to_png

    summary = extract_vector_summary(ir)
    png_bytes = rendered_png or render_ir_to_png(
        ir,
        keep_raster=None,
        thin_px=2,
        thick_px=4,
        draw_text=True,
    )
    pil_full = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.asarray(pil_full.convert("L"))
    overview_b64 = _encode_pil_png(pil_full, 2048)

    merged_notes = summary["vector_notes"]
    labels = list(summary["labels"])
    for tok in _extract_labels_from_notes(merged_notes):
        if tok not in labels:
            labels.append(tok)

    return SheetReading(
        arr=arr,
        pil_full=pil_full,
        overview_b64=overview_b64,
        merged_notes=merged_notes,
        extracted_labels=labels[:160],
        detected_regions=summary["regions"],
        notes=[
            f"векторные данные извлечены напрямую из CAD IR ({len(ir.entities)} примитивов, без OCR)"
        ],
        is_scheme=False,
        vlm_model_name=vlm_model_name or _resolve_cad_vlm_model(),
        label_registry=LabelRegistry.from_dict(summary["label_entries"]),
        vector_mm_per_px=float(summary["mm_per_px"]),
    )
