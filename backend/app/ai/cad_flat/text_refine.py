"""Targeted VLM text refinement for flat_svg CadIR.

Instead of asking a VLM to guess bounding boxes on dense 1024px tiles (which
causes labels to drift hundreds of pixels into empty space), we keep the exact
positions found by Unlimited-SVG, merge horizontal fragments split across tile
seams, and ask the local VLM to transcribe clean crops of each major label.
"""

from __future__ import annotations

import base64
import math

import cv2
import numpy as np
import structlog

from app.ai.cad_ir.schema import CadIR, SourceRegion, TextEntity

logger = structlog.get_logger()

_CROP_OCR_PROMPT = (
    "Прочитай точно текст с этого фрагмента инженерного чертежа/схемы (русский/латиница/цифры/знаки ГОСТ). "
    "Верни ТОЛЬКО сам прочитанный текст одной строкой, без кавычек, без пояснений и без markdown."
)


def _estimate_text_bbox(ent: TextEntity, w: int, h: int) -> tuple[float, float, float, float]:
    est_w = max(24.0, len(ent.text) * ent.height * 0.62)
    est_h = max(14.0, ent.height * 1.35)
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


def merge_split_text_lines(ir: CadIR) -> int:
    """Merge horizontal TextEntity fragments on the same baseline (e.g. split across tile seams)."""
    w = ir.source.image_width
    h = ir.source.image_height
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    non_texts = [e for e in ir.entities if not isinstance(e, TextEntity)]
    if len(texts) < 2:
        return 0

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
        if (
            same_line
            and similar_size
            and looks_like_phrase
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


async def refine_flat_texts_with_vlm(
    ir: CadIR,
    cleaned_image_bytes: bytes,
    *,
    max_crops: int = 24,
) -> int:
    """Re-read major Cyrillic/phrase labels on cropped source regions via local VLM.

    Keeps exact Unlimited-SVG coordinates intact (no floating text in empty space).
    """
    from app.ai.router import ai_router
    from app.ai.schemas import AIRequest, AITask, ChatMessage

    merge_split_text_lines(ir)

    arr = np.frombuffer(cleaned_image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return 0
    h, w = img.shape[:2]

    # Pick major text labels (phrases, titles, rotated callouts like "на свечу")
    candidates: list[TextEntity] = [
        e
        for e in ir.entities
        if isinstance(e, TextEntity) and (len(e.text.strip()) >= 4 or e.height >= 26.0)
    ]
    # Prioritize largest / longest labels first (titles, legend lines, major callouts)
    candidates.sort(key=lambda t: t.height * math.sqrt(max(1, len(t.text))), reverse=True)
    candidates = candidates[:max_crops]

    updated = 0
    for ent in candidates:
        box = ent.source_region
        if box is None:
            x0, y0, x1, y1 = _estimate_text_bbox(ent, w, h)
        else:
            x0, y0, x1, y1 = box.x0, box.y0, box.x1, box.y1

        pad_x = max(24, int(ent.height * 1.4))
        pad_y = max(14, int(ent.height * 0.7))
        cx0 = max(0, int(math.floor(x0)) - pad_x)
        cy0 = max(0, int(math.floor(y0)) - pad_y)
        cx1 = min(w, int(math.ceil(x1)) + pad_x)
        cy1 = min(h, int(math.ceil(y1)) + pad_y)
        if cx1 - cx0 < 16 or cy1 - cy0 < 12:
            continue

        crop = img[cy0:cy1, cx0:cx1]
        # Upscale small crops so GOST italic Cyrillic is crisp
        if crop.shape[0] < 96:
            scale = 96.0 / max(1, crop.shape[0])
            crop = cv2.resize(
                crop,
                (int(round(crop.shape[1] * scale)), int(round(crop.shape[0] * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        ok, buf = cv2.imencode(".png", crop)
        if not ok:
            continue

        try:
            req = AIRequest(
                task=AITask.DRAWING_ANALYSIS_VLM,
                messages=[ChatMessage(role="user", content=_CROP_OCR_PROMPT)],
                images=[base64.b64encode(buf.tobytes()).decode("ascii")],
                confidential=True,
                allow_cloud=False,
                temperature=0.0,
                max_tokens=96,
            )
            resp = await ai_router.run(req)
            raw_txt = (resp.content or "").strip()
            # Take first non-empty line, strip stray markdown quotes
            clean_lines = [ln.strip().strip("`\"'") for ln in raw_txt.splitlines() if ln.strip()]
            if not clean_lines:
                continue
            new_text = clean_lines[0]
            if 1 <= len(new_text) <= 120 and new_text != ent.text:
                ent.text = new_text
                ent.origin = "vlm"
                ent.assurance = "observed"
                updated += 1
        except Exception as exc:  # noqa: BLE001 — keep original Unlimited-SVG text on failure
            logger.warning("cad_flat_crop_ocr_failed", error=str(exc)[:200])
            continue

    return updated
