"""Spatial end-face callout anchoring & detail-view feature extraction for cad_views.

Solves two systematic ESKD reading gaps:
1. End chamfers (e.g. ``1,6×45°`` on the left end vs ``3×45°`` on the right end)
   are tiny on full-sheet renders and lose their spatial side when flattened into
   an unordered label list. A single two-panel contact crop of the left and right
   end zones reads both ends at high resolution and anchors each callout to its
   true end (``left`` / ``right``).
2. Detail views (``role == "detail"``, e.g. ``В (4:1)``, ``Г (5:1)``) carry
   fillet radii (``R0,8``, ``R1``) and undercut relief dimensions that should
   be structured and exported into ``EngineeringDrawingSpec``.
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np
from PIL import Image

from app.ai.cad_views.labels import parse_label

END_CALLOUTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "left": {"type": "array", "items": {"type": "string"}},
        "right": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["left", "right"],
}

_END_CALLOUTS_PROMPT = (
    "На картинке — два увеличенных фрагмента торцов одной детали:\n"
    "- #1 (слева): ЛЕВЫЙ торец детали;\n"
    "- #2 (справа): ПРАВЫЙ торец детали.\n"
    "Для КАЖДОГО торца выпиши ВСЕ размерные надписи рядом с ним "
    "(фаски «1,6×45°», «3×45°», резьбы «M18×1,5-6g», диаметры «Ø22», радиусы «R1»). "
    "Переписывай точно цифра в цифру, не придумывай отсутствующие надписи. "
    'Ответ — ОДНОЙ строкой JSON: {"left": ["..."], "right": ["..."]}'
)


def _compose_end_contact_sheet(left_crop: np.ndarray, right_crop: np.ndarray) -> Image.Image:
    """Pack left and right end crops side by side with clear #1 / #2 badges."""
    tile_w, tile_h = 720, 720
    margin = 16
    canvas = np.full((tile_h + 2 * margin, 2 * tile_w + 3 * margin, 3), 245, dtype=np.uint8)
    for idx, (crop, badge) in enumerate(((left_crop, "#1 LEFT"), (right_crop, "#2 RIGHT"))):
        bgr = cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR) if crop.ndim == 2 else crop
        ch, cw = bgr.shape[:2]
        inner_w, inner_h = tile_w - 16, tile_h - 40
        scale = min(inner_w / max(1, cw), inner_h / max(1, ch))
        nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
        resized = cv2.resize(
            bgr,
            (nw, nh),
            interpolation=cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA,
        )
        tile = np.full((tile_h, tile_w, 3), 255, dtype=np.uint8)
        ox = (tile_w - nw) // 2
        oy = 32 + (inner_h - nh) // 2
        tile[oy : oy + nh, ox : ox + nw] = resized
        cv2.rectangle(tile, (0, 0), (tile_w - 1, tile_h - 1), (160, 160, 160), 2)
        cv2.rectangle(tile, (0, 0), (160, 30), (0, 0, 200), -1)
        cv2.putText(tile, badge, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        tx = margin + idx * (tile_w + margin)
        canvas[margin : margin + tile_h, tx : tx + tile_w] = tile
    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


async def read_end_callouts(
    gray: Any,
    main_box: tuple[int, int, int, int],
    *,
    vertical: bool = False,
    router: Any = None,
    confidential: bool = True,
) -> dict[str, Any]:
    """Read end-face callouts (chamfers, threads, end diameters) anchored to left/right ends."""
    from app.ai.cad_recognize.spec_fragments import _ask

    g = np.asarray(gray)
    if vertical:
        # Rotate 90° CCW so the shaft axis runs left->right consistently.
        h_orig, w_orig = g.shape[:2]
        x0, y0, x1, y1 = (int(v) for v in main_box)
        g = np.ascontiguousarray(np.rot90(g))
        # rot90 maps (r, c) -> (w_orig - 1 - c, r)
        nx0, nx1 = y0, y1
        ny0, ny1 = w_orig - 1 - x1, w_orig - 1 - x0
        x0, y0, x1, y1 = min(nx0, nx1), min(ny0, ny1), max(nx0, nx1), max(ny0, ny1)
    else:
        x0, y0, x1, y1 = (int(v) for v in main_box)

    h, w = g.shape[:2]
    bw = max(1, x1 - x0)
    bh = max(1, y1 - y0)
    zone_w = max(40, int(0.28 * bw))
    pad_x = int(0.22 * bw)
    pad_y = int(0.45 * bh)

    ly0, ly1 = max(0, y0 - pad_y), min(h, y1 + pad_y)
    left_crop = g[ly0:ly1, max(0, x0 - pad_x) : min(w, x0 + zone_w)]
    right_crop = g[ly0:ly1, max(0, x1 - zone_w) : min(w, x1 + pad_x)]
    if left_crop.size == 0 or right_crop.size == 0:
        return {"left": [], "right": [], "chamfer_map": {}, "all_labels": []}

    if router is None:
        from app.ai.router import ai_router

        router = ai_router

    contact = _compose_end_contact_sheet(left_crop, right_crop)
    answer = await _ask(
        _END_CALLOUTS_PROMPT,
        contact,
        router=router,
        confidential=confidential,
        num_predict=400,
        schema=END_CALLOUTS_SCHEMA,
        thinking=False,
        timeout_seconds=60.0,
    )
    left_labels = [str(t).strip() for t in (answer or {}).get("left") or [] if str(t).strip()]
    right_labels = [str(t).strip() for t in (answer or {}).get("right") or [] if str(t).strip()]

    chamfer_map: dict[str, float] = {}
    for side, texts in (("left", left_labels), ("right", right_labels)):
        c_vals = [
            float(lab.value)
            for lab in (parse_label(t) for t in texts)
            if lab.kind == "chamfer" and lab.value and abs((lab.angle or 45.0) - 45.0) < 1.5
        ]
        if c_vals:
            chamfer_map[side] = round(c_vals[0], 3)

    all_labels: list[str] = []
    seen: set[str] = set()
    for t in [*left_labels, *right_labels]:
        if t not in seen:
            seen.add(t)
            all_labels.append(t)

    return {
        "left": left_labels,
        "right": right_labels,
        "chamfer_map": chamfer_map,
        "all_labels": all_labels,
    }


def extract_fillets_and_grooves(
    all_labels: list[str],
    region_labels: dict[int, list[str]] | None = None,
    reading: Any = None,
) -> dict[str, Any]:
    """Extract shoulder fillet radii (R...) and detail-view groove metadata."""
    detail_ids = {
        r.n
        for r in (getattr(reading, "regions", None) or [])
        if getattr(r, "role", None) in ("detail", "detail_view")
    }
    pool: list[str] = list(all_labels or [])
    for rid, texts in (region_labels or {}).items():
        if rid in detail_ids:
            pool.extend(texts)

    fillets: list[dict[str, Any]] = []
    seen_r: set[float] = set()
    for text in pool:
        lab = parse_label(text)
        if lab.kind == "radius" and lab.value and 0.2 <= float(lab.value) <= 8.0:
            val = round(float(lab.value), 3)
            if val not in seen_r:
                seen_r.add(val)
                fillets.append({"radius_mm": val, "location": "shoulder"})

    return {"fillets": fillets}


__all__ = ["extract_fillets_and_grooves", "read_end_callouts"]
