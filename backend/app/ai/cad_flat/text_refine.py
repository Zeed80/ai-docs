"""Targeted VLM text refinement for flat_svg CadIR.

Instead of asking a VLM to guess bounding boxes on dense 1024px tiles (which
causes labels to drift hundreds of pixels into empty space), we keep the exact
positions found by Unlimited-SVG, merge horizontal fragments split across tile
seams, and ask the local VLM to transcribe clean crops of each major label.
"""

from __future__ import annotations

import base64
import math
import re

import cv2
import numpy as np
import structlog

from app.ai.cad_ir.schema import CadIR, DimensionEntity, Point, Segment, SourceRegion, TextEntity

logger = structlog.get_logger()

_CROP_OCR_PROMPT = (
    "Прочитай точно текст с этого фрагмента инженерного чертежа/схемы (русский/латиница/цифры/знаки ГОСТ). "
    "Верни ТОЛЬКО сам прочитанный текст одной строкой, без кавычек, без пояснений и без markdown."
)

_BATCH_OCR_PROMPT = (
    "На картинке — пронумерованные фрагменты (#1, #2, …) инженерного чертежа/схемы. "
    "В каждом фрагменте одна надпись или заголовок (кириллица/латиница/цифры/знаки ГОСТ: Ø, ±, °, №). "
    "Для КАЖДОГО номера выпиши ТОЧНЫЙ текст одной строкой ровно как на чертеже, без пояснений. "
    "Не используй двойные кавычки внутри текста (заменяй на ″). "
    "Если текста нет или он неразборчив — верни null. "
    'Ответ — ОДНОЙ строкой JSON: {"items": [{"n": 1, "text": "..."}, ...]}'
)

_BATCH_OCR_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "text": {"type": ["string", "null"]},
                },
                "required": ["n", "text"],
            },
        }
    },
    "required": ["items"],
}


def _build_text_contact_sheet(
    crops: list[np.ndarray],
    *,
    tile_w: int = 440,
    tile_h: int = 120,
    cols: int = 2,
) -> bytes:
    """Pack up to 12 text crops into a numbered contact sheet PNG."""
    rows = (len(crops) + cols - 1) // cols
    margin = 8
    canvas_w = cols * tile_w + (cols + 1) * margin
    canvas_h = rows * tile_h + (rows + 1) * margin
    canvas = np.full((canvas_h, canvas_w, 3), 245, dtype=np.uint8)

    for idx, crop in enumerate(crops):
        ch, cw = crop.shape[:2]
        inner_w, inner_h = tile_w - 8, tile_h - 8
        scale = min(inner_w / max(1, cw), inner_h / max(1, ch))
        nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
        resized = cv2.resize(
            crop,
            (nw, nh),
            interpolation=cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA,
        )
        r_idx, c_idx = divmod(idx, cols)
        tx = margin + c_idx * (tile_w + margin)
        ty = margin + r_idx * (tile_h + margin)
        tile = np.full((tile_h, tile_w, 3), 255, dtype=np.uint8)
        ox = (tile_w - nw) // 2
        oy = (tile_h - nh) // 2
        tile[oy : oy + nh, ox : ox + nw] = resized
        cv2.rectangle(tile, (0, 0), (tile_w - 1, tile_h - 1), (180, 180, 180), 1)
        badge = f"#{idx + 1}"
        (tw, th), _ = cv2.getTextSize(badge, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
        cv2.rectangle(tile, (2, 2), (tw + 8, th + 8), (0, 0, 210), -1)
        cv2.putText(
            tile,
            badge,
            (6, th + 5),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (255, 255, 255),
            2,
        )
        canvas[ty : ty + tile_h, tx : tx + tile_w] = tile

    ok, buf = cv2.imencode(".png", canvas)
    return buf.tobytes() if ok else b""


def _parse_batch_ocr_json(raw_text: str) -> dict[int, str]:
    import json
    import re

    txt = (raw_text or "").strip()
    if not txt:
        return {}
    m = re.search(r"\{.*\}", txt, re.DOTALL)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[int, str] = {}
    for item in data.get("items") or []:
        if not isinstance(item, dict) or not isinstance(item.get("n"), int):
            continue
        val = str(item.get("text") or "").strip()
        if 1 <= len(val) <= 160:
            out[int(item["n"])] = val
    return out


def _estimate_text_bbox(ent: TextEntity, w: int, h: int) -> tuple[float, float, float, float]:
    est_w = max(24.0, len(ent.text) * ent.height * 0.62)
    est_h = max(14.0, ent.height * 1.35)
    if abs(ent.rotation) >= 45.0:
        x0 = ent.position.x - est_h
        y0 = ent.position.y - (est_w * 0.5 if ent.anchor == "middle" else est_w)
        x1 = x0 + est_h * 1.3
        y1 = y0 + est_w
    else:
        x0 = ent.position.x - (est_w * 0.5 if ent.anchor == "middle" else 0.0)
        y0 = ent.position.y - est_h * 0.85
        x1 = x0 + est_w
        y1 = y0 + est_h
    return (
        max(0.0, x0),
        max(0.0, y0),
        min(float(w), x1),
        min(float(h), y1),
    )


def _in_title_block(ent: TextEntity, ir: CadIR) -> bool:
    tb = (ir.sheet.title_block or {}).get("region") if ir.sheet else None
    if not isinstance(tb, dict):
        return False
    return (
        float(tb.get("x0", 0.0)) - 4.0 <= ent.position.x <= float(tb.get("x1", 0.0)) + 4.0
        and float(tb.get("y0", 0.0)) - 4.0 <= ent.position.y <= float(tb.get("y1", 0.0)) + 4.0
    )


def _vertical_barrier_between(
    v_segs: list[tuple[float, float, float]],
    x_left: float,
    x_right: float,
    y_lo: float,
    y_hi: float,
) -> bool:
    for sx, sy0, sy1 in v_segs:
        if x_left - 4.0 <= sx <= x_right + 4.0 and sy1 >= y_lo and sy0 <= y_hi:
            return True
    return False


def merge_split_text_lines(ir: CadIR) -> int:
    """Merge horizontal TextEntity fragments on the same baseline (e.g. split across tile seams).

    Never merges across vertical table/stamp borders or inside the title-block region.
    """
    w = ir.source.image_width
    h = ir.source.image_height
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    non_texts = [e for e in ir.entities if not isinstance(e, TextEntity)]
    if len(texts) < 2:
        return 0

    v_segs: list[tuple[float, float, float]] = []
    for e in non_texts:
        if isinstance(e, Segment) and abs(e.p2.x - e.p1.x) <= 2.5:
            y0, y1 = min(e.p1.y, e.p2.y), max(e.p1.y, e.p2.y)
            if y1 - y0 >= 14.0:
                v_segs.append((0.5 * (e.p1.x + e.p2.x), y0, y1))

    # Only merge near-horizontal labels (|rotation| <= 12 deg)
    horiz = [t for t in texts if abs(t.rotation) <= 12.0]
    other = [t for t in texts if abs(t.rotation) > 12.0]
    horiz.sort(key=lambda t: (round(t.position.y / 12.0), t.position.x))

    merged: list[TextEntity] = []
    merges = 0
    for cand in horiz:
        if not merged:
            merged.append(cand)
            continue
        prev = merged[-1]
        if _in_title_block(prev, ir) or _in_title_block(cand, ir):
            merged.append(cand)
            continue
        same_line = abs(cand.position.y - prev.position.y) <= max(prev.height, cand.height) * 0.55
        similar_size = 0.6 <= (cand.height / max(1.0, prev.height)) <= 1.65
        prev_box = _estimate_text_bbox(prev, w, h)
        cand_box = _estimate_text_bbox(cand, w, h)
        gap = cand_box[0] - prev_box[2]
        max_gap = max(prev.height, cand.height) * 3.0
        # Merge only longer text lines (words/titles), not isolated short weld numbers
        looks_like_phrase = (len(prev.text) >= 4 or len(cand.text) >= 4) and not (
            prev.text.isdigit() and cand.text.isdigit()
        )
        has_barrier = _vertical_barrier_between(
            v_segs,
            prev_box[2],
            cand_box[0],
            min(prev_box[1], cand_box[1]),
            max(prev_box[3], cand_box[3]),
        )
        if (
            same_line
            and similar_size
            and looks_like_phrase
            and not has_barrier
            and -prev.height * 2.0 <= gap <= max_gap
        ):
            combined_text = prev.text
            if cand.text not in prev.text:
                combined_text = f"{prev.text} {cand.text}".strip()
            x0 = min(prev_box[0], cand_box[0])
            y0 = min(prev_box[1], cand_box[1])
            x1 = max(prev_box[2], cand_box[2])
            y1 = max(prev_box[3], cand_box[3])
            merged[-1] = prev.model_copy(
                update={
                    "text": combined_text,
                    "source_region": SourceRegion(
                        x0=round(x0, 1), y0=round(y0, 1), x1=round(x1, 1), y1=round(y1, 1)
                    ),
                }
            )
            merges += 1
        else:
            merged.append(cand)

    # Ensure every TextEntity carries a source_region for accurate raster exclusion
    for idx, t in enumerate(merged):
        if t.source_region is None:
            x0, y0, x1, y1 = _estimate_text_bbox(t, w, h)
            merged[idx] = t.model_copy(
                update={
                    "source_region": SourceRegion(
                        x0=round(x0, 1), y0=round(y0, 1), x1=round(x1, 1), y1=round(y1, 1)
                    )
                }
            )
    for idx, t in enumerate(other):
        if t.source_region is None:
            x0, y0, x1, y1 = _estimate_text_bbox(t, w, h)
            other[idx] = t.model_copy(
                update={
                    "source_region": SourceRegion(
                        x0=round(x0, 1), y0=round(y0, 1), x1=round(x1, 1), y1=round(y1, 1)
                    )
                }
            )

    ir.entities = [*non_texts, *merged, *other]
    return merges


def _norm_text(s: str) -> str:
    return re.sub(r"[\s⌀Øø]", "", (s or "").lower().replace(",", "."))


def resolve_text_collisions(ir: CadIR) -> int:
    """Drop near-coincident duplicate TextEntities and nudge non-duplicate collisions apart."""
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    if len(texts) < 2:
        return 0
    drop_ids: set[str] = set()
    resolved = 0
    for i, a in enumerate(texts):
        if a.id in drop_ids:
            continue
        na = _norm_text(a.text)
        for b in texts[i + 1 :]:
            if b.id in drop_ids:
                continue
            if abs(a.rotation - b.rotation) > 18.0:
                continue
            dist = math.hypot(a.position.x - b.position.x, a.position.y - b.position.y)
            nb = _norm_text(b.text)
            if dist <= 10.0:
                if na and nb and (na in nb or nb in na):
                    loser = a if len(a.text) < len(b.text) else b
                    drop_ids.add(loser.id)
                    resolved += 1
                else:
                    # Nudge second label perpendicular to baseline so neither overlaps
                    offset = max(10.0, min(a.height, b.height) * 1.25)
                    if abs(b.rotation) >= 45.0:
                        b.position = Point(x=round(b.position.x + offset, 1), y=b.position.y)
                    else:
                        b.position = Point(x=b.position.x, y=round(b.position.y + offset, 1))
                    resolved += 1
    if drop_ids:
        ir.entities = [e for e in ir.entities if e.id not in drop_ids]
    return resolved


async def refine_flat_texts_with_vlm(
    ir: CadIR,
    cleaned_image_bytes: bytes,
    *,
    max_crops: int = 160,
    batch_size: int = 12,
) -> int:
    """Re-read major Cyrillic/phrase labels on cropped source regions via local VLM.

    Uses numbered contact-sheet batches (up to 16 crops per VLM call, ``thinking=False``,
    valid ``AIRequest`` fields) so up to 160 labels complete in <=10 fast calls while
    keeping exact coordinates intact. Raster-detected placeholder candidates that VLM
    returns as ``null`` (non-text) are dropped cleanly.
    """
    from app.ai.gpu_runtime import GpuRuntimeUnavailable
    from app.ai.router import AIConfidentialityPolicyError, AIGpuBusyError, ai_router
    from app.ai.schemas import AIRequest, AITask, ChatMessage

    merge_split_text_lines(ir)

    arr = np.frombuffer(cleaned_image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return 0
    h, w = img.shape[:2]

    # Pick major text labels (phrases, titles, rotated callouts, dimensions, raster candidates)
    candidates: list[TextEntity] = [
        e
        for e in ir.entities
        if isinstance(e, TextEntity)
        and (
            len(e.text.strip()) >= 2
            or e.height >= 16.0
            or "raster_text_candidate" in (e.evidence or [])
        )
    ]
    # Prioritize largest / longest labels first (titles, legend lines, major callouts)
    candidates.sort(key=lambda t: t.height * math.sqrt(max(1, len(t.text))), reverse=True)
    candidates = candidates[:max_crops]

    prepared: list[tuple[TextEntity, np.ndarray]] = []
    for ent in candidates:
        box = ent.source_region
        if box is None:
            x0, y0, x1, y1 = _estimate_text_bbox(ent, w, h)
        else:
            x0, y0, x1, y1 = box.x0, box.y0, box.x1, box.y1

        pad_x = min(14, max(5, int(ent.height * 0.65)))
        pad_y = min(6, max(3, int(ent.height * 0.30)))
        cx0 = max(0, int(math.floor(x0)) - pad_x)
        cy0 = max(0, int(math.floor(y0)) - pad_y)
        cx1 = min(w, int(math.ceil(x1)) + pad_x)
        cy1 = min(h, int(math.ceil(y1)) + pad_y)
        if cx1 - cx0 < 16 or cy1 - cy0 < 12:
            continue

        crop = img[cy0:cy1, cx0:cx1]
        if crop.shape[0] < 96:
            scale = 96.0 / max(1, crop.shape[0])
            crop = cv2.resize(
                crop,
                (int(round(crop.shape[1] * scale)), int(round(crop.shape[0] * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        prepared.append((ent, crop))

    if not prepared:
        return 0

    # Build reference list of existing non-placeholder labels to reject duplicate raster candidates.
    existing_non_placeholders = [
        e
        for e in ir.entities
        if (isinstance(e, TextEntity) and "raster_text_candidate" not in (e.evidence or []))
        or isinstance(e, DimensionEntity)
    ]

    updated = 0
    drop_ids: set[str] = set()
    for start in range(0, len(prepared), max(1, batch_size)):
        chunk = prepared[start : start + max(1, batch_size)]
        sheet_png = _build_text_contact_sheet([c for _e, c in chunk])
        if not sheet_png:
            continue
        try:
            req = AIRequest(
                task=AITask.DRAWING_ANALYSIS_VLM,
                messages=[ChatMessage(role="user", content=_BATCH_OCR_PROMPT)],
                images=[base64.b64encode(sheet_png).decode("ascii")],
                confidential=True,
                allow_cloud=False,
                thinking=False,
                max_output_tokens=1200,
                inference_params={"temperature": 0.0},
                metadata={"json_schema": _BATCH_OCR_SCHEMA},
            )
            resp = await ai_router.run(req)
            parsed = _parse_batch_ocr_json(resp.text or getattr(resp, "content", "") or "")
            for idx, (ent, _crop) in enumerate(chunk, start=1):
                new_text = parsed.get(idx)
                is_placeholder = "raster_text_candidate" in (ent.evidence or [])
                if new_text and is_placeholder:
                    # Drop candidate if an existing label within 75 px already has matching text.
                    norm_new = _norm_text(new_text)
                    is_dup = False
                    for other in existing_non_placeholders:
                        if other.id == ent.id:
                            continue
                        if isinstance(other, DimensionEntity):
                            ox = 0.5 * (other.p1.x + other.p2.x)
                            oy = 0.5 * (other.p1.y + other.p2.y)
                        else:
                            ox, oy = other.position.x, other.position.y
                        if math.hypot(ent.position.x - ox, ent.position.y - oy) > 75.0:
                            continue
                        norm_o = _norm_text(other.text)
                        if norm_new and norm_o and (norm_new in norm_o or norm_o in norm_new):
                            is_dup = True
                            break
                    if is_dup:
                        drop_ids.add(ent.id)
                        continue
                if new_text and new_text != ent.text:
                    ent.text = new_text
                    ent.origin = "vlm"
                    ent.assurance = "observed"
                    if is_placeholder:
                        ent.evidence = [
                            ev for ev in (ent.evidence or []) if ev != "raster_text_candidate"
                        ]
                        existing_non_placeholders.append(ent)
                    updated += 1
                elif is_placeholder and not new_text:
                    drop_ids.add(ent.id)
        except (GpuRuntimeUnavailable, AIGpuBusyError, AIConfidentialityPolicyError):
            raise
        except Exception as exc:  # noqa: BLE001 — keep original Unlimited-SVG text on batch error
            logger.warning("cad_flat_crop_ocr_batch_failed", error=str(exc)[:200])
            continue

    # Drop unconfirmed raster placeholder candidates.
    for ent in ir.entities:
        if (
            isinstance(ent, TextEntity)
            and "raster_text_candidate" in (ent.evidence or [])
            and ent.text.strip() in ("", "?")
        ):
            drop_ids.add(ent.id)
    if drop_ids:
        ir.entities = [e for e in ir.entities if e.id not in drop_ids]

    resolve_text_collisions(ir)
    return updated
