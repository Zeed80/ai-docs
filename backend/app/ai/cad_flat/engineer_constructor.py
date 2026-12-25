"""Main Technical Model ("Инженер-Конструктор") supervision for 2D CAD digitization.

Coordinates the local technical VLM (``DRAWING_ANALYSIS_VLM`` / ``CAD_SPEC_READ``)
with Unlimited-SVG and deterministic geometric coordination inside a single
``precision_task_session``:
1. ``read_sheet_blueprint`` — whole-sheet engineering passport (sheet_class,
   GOST 2.104 title block fields, and critical labels that must survive).
2. ``cleanse_and_populate_title_block`` — targeted crop OCR inside the detected
   title block to eliminate neural gibberish and populate structured stamp fields.
3. ``recover_missed_zones_and_labels`` — 2x zoomed crop recovery on large missed
   ink clusters (e.g., dense sub-schemes or detail callouts) + missing label check.
4. ``audit_redrawn_sheet`` — side-by-side comparison of source vs redrawn 2D PNG.
"""

from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
import structlog

from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    Point,
    Segment,
    SourceRegion,
    TextEntity,
)

logger = structlog.get_logger()

_MAX_VLM_SIDE = 1536

_BLUEPRINT_PROMPT = (
    "Ты — главный инженер-конструктор (ЕСКД / СПДС / технологические схемы). "
    "Проанализируй этот 2D-чертёж или схему и верни паспорт листа строго в JSON:\n"
    "- sheet_class: одно из mechanical_detail, mechanical_assembly, piping_scheme, "
    "electrical_scheme, construction_plan, general_diagram\n"
    "- designation: обозначение чертежа из основной надписи (например «ПЗ-137.04.10.02.008.09») или пустая строка\n"
    "- title: наименование детали/схемы (например «Вал», «ГРС г.Жирновск») или пустая строка\n"
    "- material: материал из штампа или пустая строка\n"
    "- scale: масштаб из штампа (например «2:1», «1:100») или пустая строка\n"
    "- critical_labels: до 40 важнейших надписей на листе ровно как они написаны "
    "(ключевые размеры, диаметры, резьбы, буквы разрезов А/Б/В/Г/Д/Е или названия узлов и оборудования).\n"
    "Верни ТОЛЬКО JSON без пояснений."
)

_BLUEPRINT_SCHEMA = {
    "type": "object",
    "properties": {
        "sheet_class": {
            "type": "string",
            "enum": [
                "mechanical_detail",
                "mechanical_assembly",
                "piping_scheme",
                "electrical_scheme",
                "construction_plan",
                "general_diagram",
            ],
        },
        "designation": {"type": "string"},
        "title": {"type": "string"},
        "material": {"type": "string"},
        "scale": {"type": "string"},
        "critical_labels": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "sheet_class",
        "designation",
        "title",
        "material",
        "scale",
        "critical_labels",
    ],
}

_AUDIT_PROMPT = (
    "Ты — главный инженер-конструктор, принимающий оцифровку 2D-чертежа. "
    "Слева — исходный чертёж/схема, справа — наш перечерченный 2D векторный чертёж. "
    "Оцени качество согласованности геометрии, стрелок, штриховки и полноту надписей.\n"
    "Верни ТОЛЬКО JSON:\n"
    "- quality_score: целое число от 1 до 10\n"
    "- geometry_coherent: true если линии, контуры и узлы согласованы как единый чертёж\n"
    "- labels_complete: true если ключевые размеры/подписи читаемы и на месте\n"
    "- summary_ru: краткое инженерное заключение (1-2 предложения по-русски)\n"
    "- problem_zones: список до 4 проблемных областей на ИСХОДНОМ (левом) чертеже, "
    "где пропущены линии, размеры, стрелки или подписи; каждый элемент — объект "
    '{"bbox": [x0, y0, x1, y1], "issue": "краткое описание"}, где bbox в координатах '
    "0..1000 относительно левого изображения (пустой список [], если проблемных зон нет)."
)

_AUDIT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "quality_score": {"type": "integer"},
        "geometry_coherent": {"type": "boolean"},
        "labels_complete": {"type": "boolean"},
        "summary_ru": {"type": "string"},
        "problem_zones": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                    },
                    "issue": {"type": "string"},
                },
                "required": ["bbox", "issue"],
            },
        },
    },
    "required": [
        "quality_score",
        "geometry_coherent",
        "labels_complete",
        "summary_ru",
        "problem_zones",
    ],
}

_GIBBERISH_MIX_RE = re.compile(r"[А-Яа-яЁё][A-Za-z]{3,}|[A-Za-z]{3,}[А-Яа-яЁё]")


@dataclass
class SheetBlueprint:
    sheet_class: str = "general_diagram"
    designation: str = ""
    title: str = ""
    material: str = ""
    scale: str = ""
    critical_labels: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sheet_class": self.sheet_class,
            "designation": self.designation,
            "title": self.title,
            "material": self.material,
            "scale": self.scale,
            "critical_labels_count": len(self.critical_labels),
        }


def _downscale_png(image_bytes: bytes, max_side: int = _MAX_VLM_SIDE) -> bytes:
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes
    h, w = img.shape[:2]
    if max(h, w) <= max_side:
        return image_bytes
    scale = max_side / float(max(h, w))
    resized = cv2.resize(
        img,
        (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
        interpolation=cv2.INTER_AREA,
    )
    ok, buf = cv2.imencode(".png", resized)
    return buf.tobytes() if ok else image_bytes


def _extract_json_obj(raw_text: str) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    if not txt:
        return {}
    m = re.search(r"\{.*\}", txt, re.DOTALL)
    if not m:
        return {}
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


async def read_sheet_blueprint(cleaned_png: bytes) -> SheetBlueprint:
    """Ask the technical VLM to inspect the whole sheet as Chief Design Engineer."""
    from app.ai.gpu_runtime import GpuRuntimeUnavailable
    from app.ai.router import AIConfidentialityPolicyError, AIGpuBusyError, ai_router
    from app.ai.schemas import AIRequest, AITask, ChatMessage

    thumb = _downscale_png(cleaned_png, _MAX_VLM_SIDE)
    req = AIRequest(
        task=AITask.DRAWING_ANALYSIS_VLM,
        messages=[ChatMessage(role="user", content=_BLUEPRINT_PROMPT)],
        images=[base64.b64encode(thumb).decode("ascii")],
        confidential=True,
        allow_cloud=False,
        thinking=False,
        max_output_tokens=900,
        inference_params={"temperature": 0.0},
        metadata={"json_schema": _BLUEPRINT_SCHEMA},
    )
    try:
        resp = await ai_router.run(req)
    except (GpuRuntimeUnavailable, AIGpuBusyError, AIConfidentialityPolicyError):
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_flat_blueprint_failed", error=str(exc)[:200])
        return SheetBlueprint()

    data = _extract_json_obj(resp.text or getattr(resp, "content", "") or "")
    if not data:
        return SheetBlueprint()

    valid_classes = {
        "mechanical_detail",
        "mechanical_assembly",
        "piping_scheme",
        "electrical_scheme",
        "construction_plan",
        "general_diagram",
    }
    scls = str(data.get("sheet_class") or "general_diagram").strip()
    if scls not in valid_classes:
        scls = "general_diagram"

    labels: list[str] = []
    seen: set[str] = set()
    for raw in data.get("critical_labels") or []:
        val = str(raw or "").strip()
        if 1 <= len(val) <= 80 and val not in seen:
            seen.add(val)
            labels.append(val)
        if len(labels) >= 40:
            break

    return SheetBlueprint(
        sheet_class=scls,
        designation=str(data.get("designation") or "").strip()[:120],
        title=str(data.get("title") or "").strip()[:120],
        material=str(data.get("material") or "").strip()[:120],
        scale=str(data.get("scale") or "").strip()[:40],
        critical_labels=labels,
    )


def cleanse_and_populate_title_block(
    ir: CadIR,
    blueprint: SheetBlueprint,
) -> int:
    """Populate structured GOST 2.104 title_block fields and drop obvious neural gibberish
    inside the detected title-block region."""
    tb = dict(ir.sheet.title_block or {})
    if blueprint.designation:
        tb["designation"] = blueprint.designation
    if blueprint.title:
        tb["title"] = blueprint.title
    if blueprint.material:
        tb["material"] = blueprint.material
    if blueprint.scale:
        tb["scale"] = blueprint.scale
    ir.sheet.title_block = tb

    region = tb.get("region")
    if not isinstance(region, dict):
        return 0
    rx0 = float(region.get("x0", 0.0))
    ry0 = float(region.get("y0", 0.0))
    rx1 = float(region.get("x1", 0.0))
    ry1 = float(region.get("y1", 0.0))
    if rx1 <= rx0 or ry1 <= ry0:
        return 0

    cleaned = 0
    drop_ids: set[str] = set()
    for ent in ir.entities:
        if not isinstance(ent, TextEntity):
            continue
        if not (
            rx0 - 6.0 <= ent.position.x <= rx1 + 6.0 and ry0 - 6.0 <= ent.position.y <= ry1 + 6.0
        ):
            continue
        val = (ent.text or "").strip()
        # Drop mixed Cyrillic+Latin hallucinations from Unlimited-SVG (e.g. "Разosity")
        if ent.origin == "neural" and _GIBBERISH_MIX_RE.search(val):
            drop_ids.add(ent.id)
            cleaned += 1

    if drop_ids:
        ir.entities = [e for e in ir.entities if e.id not in drop_ids]
    return cleaned


def _norm_label(s: str) -> str:
    return re.sub(r"[\s⌀Øø]", "", (s or "").lower().replace(",", "."))


async def recover_missed_zones_and_labels(
    ir: CadIR,
    cleaned_png: bytes,
    blueprint: SheetBlueprint,
    *,
    max_zones: int = 4,
    target_zones: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Run 2x zoomed recovery on uncovered ink clusters or explicit audit problem zones."""
    from app.ai.cad_flat.geometry_refine import (
        _build_text_exclusion_mask,
        _draw_existing_geometry_mask,
    )
    from app.ai.cad_flat.layer_separation import (
        detect_raster_text_regions,
        erase_text_ink_from_raster,
    )
    from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
    from app.ai.cad_ir.schema import SourceInfo

    arr = np.frombuffer(cleaned_png, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return {"zones_recovered": 0, "zone_entities_added": 0, "zone_texts_added": 0}
    h, w = img.shape[:2]
    covered = _draw_existing_geometry_mask(ir, w, h, thickness=9)

    zones: list[tuple[int, int, int, int, int]] = []
    if target_zones:
        for z in target_zones:
            if not isinstance(z, dict):
                continue
            raw_bbox = z.get("bbox_px") or z.get("bbox")
            if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
                continue
            try:
                fx0, fy0, fx1, fy1 = (float(v) for v in raw_bbox)
            except (TypeError, ValueError):
                continue
            if fx1 < fx0:
                fx0, fx1 = fx1, fx0
            if fy1 < fy0:
                fy0, fy1 = fy1, fy0
            bx0 = max(0, min(w - 1, int(round(fx0))))
            by0 = max(0, min(h - 1, int(round(fy0))))
            bx1 = max(bx0 + 1, min(w, int(round(fx1))))
            by1 = max(by0 + 1, min(h, int(round(fy1))))
            bw = bx1 - bx0
            bh = by1 - by0
            if bw < 16 or bh < 16:
                continue
            zones.append((bw * bh, bx0, by0, bw, bh))
        zones = zones[:max_zones]
    else:
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        ink = gray < 205

        text_excl = _build_text_exclusion_mask(ir, w, h, pad=8)
        missing = (ink & (~covered) & (~text_excl)).astype(np.uint8) * 255

        # Cluster nearby missing ink into coherent zones (e.g., missed sub-scheme or detail view).
        grouped = cv2.dilate(missing, np.ones((21, 21), np.uint8))
        n_lbl, _labels, stats, _c = cv2.connectedComponentsWithStats(grouped, 8)
        for idx in range(1, n_lbl):
            bx, by, bw, bh, area = (int(v) for v in stats[idx])
            if area < 900 or bw < 28 or bh < 28:
                continue
            # Count actual uncovered ink pixels inside the box
            ink_px = int((missing[by : by + bh, bx : bx + bw] > 0).sum())
            if ink_px < 120:
                continue
            zones.append((ink_px, bx, by, bw, bh))
        zones.sort(key=lambda z: -z[0])
        zones = zones[:max_zones]

    zones_recovered = 0
    zone_entities_added = 0
    zone_texts_added = 0

    for _ink_px, bx, by, bw, bh in zones:
        pad = 16
        x0 = max(0, bx - pad)
        y0 = max(0, by - pad)
        x1 = min(w, bx + bw + pad)
        y1 = min(h, by + bh + pad)
        crop = img[y0:y1, x0:x1]
        if crop.size == 0:
            continue
        scale = 2.0 if max(crop.shape[:2]) < 700 else 1.0
        if scale > 1.0:
            crop_hi = cv2.resize(
                crop,
                (int(round(crop.shape[1] * scale)), int(round(crop.shape[0] * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        else:
            crop_hi = crop
        ok, buf = cv2.imencode(".png", crop_hi)
        if not ok:
            continue
        crop_bytes = buf.tobytes()

        # 1. Recover missed texts in this zoomed zone via VLM batch OCR
        ch, cw = crop_hi.shape[:2]
        cand_texts = detect_raster_text_regions(crop_bytes, [], max_new_regions=24)
        confirmed_zone_texts: list[TextEntity] = []
        if cand_texts:
            sub_ir = CadIR(
                source=SourceInfo(image_width=cw, image_height=ch, kind="scan"),
                entities=cand_texts,
            )
            try:
                await refine_flat_texts_with_vlm(sub_ir, crop_bytes, max_crops=24, batch_size=12)
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_flat_zone_text_failed", error=str(exc)[:160])
                sub_ir.entities = []
            for ent in sub_ir.entities:
                if isinstance(ent, TextEntity) and ent.text.strip() not in ("", "?"):
                    confirmed_zone_texts.append(ent)
                    sr = ent.source_region
                    ir.entities.append(
                        ent.model_copy(
                            update={
                                "position": Point(
                                    x=round(x0 + ent.position.x / scale, 1),
                                    y=round(y0 + ent.position.y / scale, 1),
                                ),
                                "height": max(6.0, round(ent.height / scale, 1)),
                                "source_region": (
                                    SourceRegion(
                                        x0=round(x0 + sr.x0 / scale, 1),
                                        y0=round(y0 + sr.y0 / scale, 1),
                                        x1=round(x0 + sr.x1 / scale, 1),
                                        y1=round(y0 + sr.y1 / scale, 1),
                                    )
                                    if sr is not None
                                    else None
                                ),
                            }
                        )
                    )
                    zone_texts_added += 1

        # 2. Recover missed linework/circles in this zoomed zone on text-erased crop
        erased_bytes = erase_text_ink_from_raster(crop_bytes, confirmed_zone_texts)
        erased_gray = cv2.imdecode(
            np.frombuffer(erased_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE
        )
        if erased_gray is None:
            continue
        crop_ink = (erased_gray < 205).astype(np.uint8) * 255
        if not crop_ink.any():
            continue

        recovered: list[Entity] = []
        try:
            from app.ai.cad_recognize.technical_vectorizer import TechnicalVectorizerRecognizer

            tv = TechnicalVectorizerRecognizer().recognize(crop_ink)
            if tv and tv.entities:
                recovered = list(tv.entities)
        except Exception:  # noqa: BLE001
            recovered = []
        if not recovered:
            try:
                from app.ai.cad_recognize.cv import CvRecognizer

                cv_out = CvRecognizer().recognize(crop_ink)
                if cv_out and cv_out.entities:
                    recovered = list(cv_out.entities)
            except Exception:  # noqa: BLE001
                recovered = []

        added_here = 0
        cand_segs: list[tuple[float, Segment]] = []
        cand_curves: list[Entity] = []
        for ent in recovered:
            if isinstance(ent, Segment):
                p1x = round(x0 + ent.p1.x / scale, 1)
                p1y = round(y0 + ent.p1.y / scale, 1)
                p2x = round(x0 + ent.p2.x / scale, 1)
                p2y = round(y0 + ent.p2.y / scale, 1)
                seg_len = math.hypot(p2x - p1x, p2y - p1y)
                if seg_len < 12.0:
                    continue
                mx = max(0, min(w - 1, int(round(0.5 * (p1x + p2x)))))
                my = max(0, min(h - 1, int(round(0.5 * (p1y + p2y)))))
                if covered[my, mx]:
                    continue
                cand_segs.append(
                    (
                        seg_len,
                        ent.model_copy(
                            update={
                                "p1": Point(x=p1x, y=p1y),
                                "p2": Point(x=p2x, y=p2y),
                                "assurance": "constraint_validated",
                            }
                        ),
                    )
                )
            elif isinstance(ent, (Circle, Arc)):
                cx = round(x0 + ent.center.x / scale, 1)
                cy = round(y0 + ent.center.y / scale, 1)
                r = round(ent.radius / scale, 1)
                if r < 2.5:
                    continue
                cand_curves.append(
                    ent.model_copy(
                        update={
                            "center": Point(x=cx, y=cy),
                            "radius": r,
                            "assurance": "constraint_validated",
                        }
                    )
                )
        cand_segs.sort(key=lambda item: -item[0])
        for _slen, seg in cand_segs[:180]:
            ir.entities.append(seg)
            added_here += 1
        for curve in cand_curves[:40]:
            ir.entities.append(curve)
            added_here += 1
        if added_here > 0 or zone_texts_added > 0:
            zones_recovered += 1
            zone_entities_added += added_here

    # Audit critical_labels presence across TextEntity and DimensionEntity
    present_norm = {
        _norm_label(e.text)
        for e in ir.entities
        if isinstance(e, (TextEntity, DimensionEntity)) and (e.text or "").strip()
    }
    verified = 0
    missing_lbls = 0
    for lbl in blueprint.critical_labels:
        nl = _norm_label(lbl)
        if not nl:
            continue
        if any(nl in p or p in nl for p in present_norm if p):
            verified += 1
        else:
            missing_lbls += 1

    return {
        "zones_recovered": zones_recovered,
        "zone_entities_added": zone_entities_added,
        "zone_texts_added": zone_texts_added,
        "critical_labels_verified": verified,
        "critical_labels_missing": missing_lbls,
    }


async def audit_redrawn_sheet(
    source_png: bytes,
    rendered_png: bytes,
    blueprint: SheetBlueprint,
) -> dict[str, Any]:
    """Side-by-side constructor verification comparing source raster vs redrawn 2D PNG."""
    from app.ai.gpu_runtime import GpuRuntimeUnavailable
    from app.ai.router import AIConfidentialityPolicyError, AIGpuBusyError, ai_router
    from app.ai.schemas import AIRequest, AITask, ChatMessage

    src = cv2.imdecode(np.frombuffer(source_png, dtype=np.uint8), cv2.IMREAD_COLOR)
    ren = cv2.imdecode(np.frombuffer(rendered_png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if src is None or ren is None:
        return {}

    target_w = 740
    scale = target_w / float(max(1, src.shape[1]))
    target_h = max(1, int(round(src.shape[0] * scale)))
    src_r = cv2.resize(src, (target_w, target_h), interpolation=cv2.INTER_AREA)
    ren_r = cv2.resize(ren, (target_w, target_h), interpolation=cv2.INTER_AREA)
    sep = np.full((target_h, 12, 3), (200, 200, 200), dtype=np.uint8)
    panel = np.hstack([src_r, sep, ren_r])
    ok, buf = cv2.imencode(".png", panel)
    if not ok:
        return {}

    prompt = (
        f"{_AUDIT_PROMPT}\n"
        f"Класс листа: {blueprint.sheet_class}; наименование: {blueprint.title or '—'}; "
        f"обозначение: {blueprint.designation or '—'}."
    )
    req = AIRequest(
        task=AITask.DRAWING_ANALYSIS_VLM,
        messages=[ChatMessage(role="user", content=prompt)],
        images=[base64.b64encode(buf.tobytes()).decode("ascii")],
        confidential=True,
        allow_cloud=False,
        thinking=False,
        max_output_tokens=600,
        inference_params={"temperature": 0.0},
        metadata={"json_schema": _AUDIT_SCHEMA},
    )
    try:
        resp = await ai_router.run(req)
    except (GpuRuntimeUnavailable, AIGpuBusyError, AIConfidentialityPolicyError):
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_flat_audit_failed", error=str(exc)[:200])
        return {}

    data = _extract_json_obj(resp.text or getattr(resp, "content", "") or "")
    if not data:
        return {}
    src_h, src_w = src.shape[:2]
    problem_zones: list[dict[str, Any]] = []
    raw_zones = data.get("problem_zones")
    if isinstance(raw_zones, list):
        for item in raw_zones[:4]:
            if not isinstance(item, dict):
                continue
            bbox = item.get("bbox")
            if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            try:
                nx0, ny0, nx1, ny1 = (float(v) for v in bbox)
            except (TypeError, ValueError):
                continue
            if nx1 < nx0:
                nx0, nx1 = nx1, nx0
            if ny1 < ny0:
                ny0, ny1 = ny1, ny0
            # Map normalized 0..1000 coordinates on left/source image to source pixels.
            px0 = max(0, min(src_w - 1, int(round(max(0.0, min(1000.0, nx0)) / 1000.0 * src_w))))
            py0 = max(0, min(src_h - 1, int(round(max(0.0, min(1000.0, ny0)) / 1000.0 * src_h))))
            px1 = max(px0 + 1, min(src_w, int(round(max(0.0, min(1000.0, nx1)) / 1000.0 * src_w))))
            py1 = max(py0 + 1, min(src_h, int(round(max(0.0, min(1000.0, ny1)) / 1000.0 * src_h))))
            if (px1 - px0) < 16 or (py1 - py0) < 16:
                continue
            problem_zones.append(
                {
                    "bbox_norm": [
                        round(max(0.0, min(1000.0, nx0)), 1),
                        round(max(0.0, min(1000.0, ny0)), 1),
                        round(max(0.0, min(1000.0, nx1)), 1),
                        round(max(0.0, min(1000.0, ny1)), 1),
                    ],
                    "bbox_px": [px0, py0, px1, py1],
                    "issue": str(item.get("issue") or "").strip()[:200],
                }
            )
    return {
        "quality_score": max(1, min(10, int(data.get("quality_score") or 5))),
        "geometry_coherent": bool(data.get("geometry_coherent")),
        "labels_complete": bool(data.get("labels_complete")),
        "summary_ru": str(data.get("summary_ru") or "").strip()[:400],
        "problem_zones": problem_zones,
    }


async def run_audit_driven_recovery_if_needed(
    ir: CadIR,
    cleaned_png: bytes,
    blueprint: SheetBlueprint,
    audit_dict: dict[str, Any] | None,
    *,
    score_threshold: int = 6,
    max_zones: int = 4,
) -> dict[str, Any]:
    """Trigger a single targeted 2x recovery pass when 2D visual audit scores <= threshold."""
    if not isinstance(audit_dict, dict):
        return {
            "triggered": False,
            "zones_recovered": 0,
            "zone_entities_added": 0,
            "zone_texts_added": 0,
        }
    raw_score = audit_dict.get("quality_score")
    try:
        score = int(raw_score)
    except (TypeError, ValueError):
        return {
            "triggered": False,
            "zones_recovered": 0,
            "zone_entities_added": 0,
            "zone_texts_added": 0,
        }
    if score > score_threshold:
        return {
            "triggered": False,
            "zones_recovered": 0,
            "zone_entities_added": 0,
            "zone_texts_added": 0,
        }

    target_zones = audit_dict.get("problem_zones")
    if not isinstance(target_zones, list) or not target_zones:
        target_zones = None

    stats = await recover_missed_zones_and_labels(
        ir,
        cleaned_png,
        blueprint,
        max_zones=max_zones,
        target_zones=target_zones,
    )
    coord_stats: dict[str, int] = {}
    if stats.get("zone_entities_added", 0) > 0:
        from app.ai.cad_flat.geometry_refine import coordinate_engineering_geometry

        coord = coordinate_engineering_geometry(ir, cleaned_png, sheet_class=blueprint.sheet_class)
        coord_stats = {
            "dimensions_promoted": int(coord.dimensions_promoted),
            "arrows_emitted": int(coord.arrows_emitted),
            "collinear_pipes_bridged": int(coord.collinear_pipes_bridged),
        }
    return {
        "triggered": True,
        "trigger_score": score,
        "used_problem_zones": bool(target_zones),
        **stats,
        "coord": coord_stats,
    }


__all__ = [
    "SheetBlueprint",
    "audit_redrawn_sheet",
    "cleanse_and_populate_title_block",
    "read_sheet_blueprint",
    "recover_missed_zones_and_labels",
    "run_audit_driven_recovery_if_needed",
]
