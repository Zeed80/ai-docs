"""Этап E1: перепроекция собранного тела обратно на исходный лист + наложение.

Замыкает контур «лист → 3D-тело → проекция ↔ лист»:
- ``body_supported`` — доля рёбер проекции тела, подтверждённых основными
  линиями исходного вида (ловит выдуманные ступени и неверную длину);
- ``sheet_explained`` — доля основных линий вида, объяснённых телом (ловит
  пропущенные ступени, фланцы, отверстия);
- ``overlay_png`` — наглядное наложение на вырез главного вида:
  зелёный = совпало, красный = лишнее на теле, оранжевый = пропущено на листе.
"""

from __future__ import annotations

import io
from typing import Any


def _draw_revolve_edges(
    shape: tuple[int, int],
    outer: list[dict[str, float]],
    bore: list[dict[str, float]],
    z0_px: float,
    axis_px: float,
    px_per_mm_z: float,
    px_per_mm_r: float,
    thickness: int,
    *,
    flipped: bool = False,
    vertical: bool = False,
    features: list[dict[str, Any]] | None = None,
) -> Any:
    import cv2
    import numpy as np

    h, w = shape
    mask = np.zeros((h, w), dtype=np.uint8)
    length_mm = max((float(p["z"]) for p in outer), default=0.0)

    def pt(z_mm: float, r_mm: float, sign: int) -> tuple[int, int]:
        z_eff = (length_mm - z_mm) if flipped else z_mm
        u = int(round(z0_px + z_eff * px_per_mm_z))
        v = int(round(axis_px + sign * r_mm * px_per_mm_r))
        return (v, u) if vertical else (u, v)

    def draw_polyline(points: list[dict[str, float]], close_ends: bool) -> None:
        if len(points) < 2:
            return
        for sign in (+1, -1):
            for a, b in zip(points, points[1:]):
                p1 = pt(float(a["z"]), float(a["r"]), sign)
                p2 = pt(float(b["z"]), float(b["r"]), sign)
                cv2.line(mask, p1, p2, 1, thickness)
        if close_ends:
            for a, b in zip(points, points[1:]):
                if (
                    abs(float(a["z"]) - float(b["z"])) <= 1e-3
                    and abs(float(a["r"]) - float(b["r"])) > 1e-3
                ):
                    p1 = pt(float(a["z"]), max(float(a["r"]), float(b["r"])), +1)
                    p2 = pt(float(a["z"]), max(float(a["r"]), float(b["r"])), -1)
                    cv2.line(mask, p1, p2, 1, thickness)
            for end in (points[0], points[-1]):
                if float(end["r"]) > 1e-3:
                    cv2.line(
                        mask,
                        pt(float(end["z"]), float(end["r"]), +1),
                        pt(float(end["z"]), float(end["r"]), -1),
                        1,
                        thickness,
                    )

    draw_polyline(outer, close_ends=True)
    if bore:
        draw_polyline(bore, close_ends=False)
    for feat in features or []:
        if feat.get("keyway") and len(feat["keyway"]) == 2:
            z_a, z_b = float(feat["keyway"][0]), float(feat["keyway"][1])
            half_w = 0.5 * float(feat.get("height_mm") or feat.get("width_mm") or 0.0)
            if half_w > 0.5 and z_b > z_a:
                cv2.line(mask, pt(z_a, half_w, +1), pt(z_b, half_w, +1), 1, thickness)
                cv2.line(mask, pt(z_a, half_w, -1), pt(z_b, half_w, -1), 1, thickness)
                cv2.line(mask, pt(z_a, half_w, +1), pt(z_a, half_w, -1), 1, thickness)
                cv2.line(mask, pt(z_b, half_w, +1), pt(z_b, half_w, -1), 1, thickness)
        elif feat.get("kind") == "hole" and feat.get("diameter_mm") and feat.get("origin_mm"):
            d = float(feat["diameter_mm"])
            z_c = float(feat["origin_mm"][2])
            r_px = max(2, int(round(0.5 * d * 0.5 * (px_per_mm_z + px_per_mm_r))))
            cv2.circle(mask, pt(z_c, 0.0, 1), r_px, 1, thickness)
    return mask


def _cluster_discrepancy_boxes(
    mask_bool: Any, offset_x: int, offset_y: int, min_area: int = 80, limit: int = 5
) -> list[list[int]]:
    import cv2
    import numpy as np

    u8 = (mask_bool.astype(np.uint8)) * 255
    if not u8.any():
        return []
    dilated = cv2.dilate(u8, np.ones((11, 11), np.uint8))
    count, _labels, stats, _c = cv2.connectedComponentsWithStats(dilated, 8)
    boxes: list[tuple[int, list[int]]] = []
    for idx in range(1, count):
        bx, by, bw, bh, area = (int(v) for v in stats[idx])
        if area < min_area:
            continue
        boxes.append((area, [offset_x + bx, offset_y + by, offset_x + bx + bw, offset_y + by + bh]))
    boxes.sort(key=lambda item: -item[0])
    return [b for _a, b in boxes[:limit]]


def _score_and_overlay(
    crop: Any,
    sheet_main: Any,
    body_mask: Any,
    tol_px: float,
    *,
    render_overlay: bool = True,
    offset: tuple[int, int] = (0, 0),
) -> tuple[float, float, bytes | None, list[list[int]], list[list[int]]]:
    import cv2
    import numpy as np
    from PIL import Image

    # Расстояние от каждой точки до ближайшего пикселя основной линии листа / тела.
    inv_sheet = (1 - (sheet_main > 0).astype(np.uint8)) * 255
    inv_body = (1 - (body_mask > 0).astype(np.uint8)) * 255
    dist_to_sheet = cv2.distanceTransform(inv_sheet, cv2.DIST_L2, 3)
    dist_to_body = cv2.distanceTransform(inv_body, cv2.DIST_L2, 3)

    body_pts = body_mask > 0
    body_total = int(body_pts.sum())
    body_ok = body_pts & (dist_to_sheet <= tol_px)
    body_bad = body_pts & (dist_to_sheet > tol_px)
    body_supported = float(body_ok.sum()) / max(1, body_total)

    # Основные линии листа оцениваем в пределах расширенного bbox проекции тела,
    # чтобы случайные фрагменты соседнего вида или рамки в углу выреза не портили метрику.
    ys, xs = np.nonzero(body_pts)
    if ys.size and xs.size:
        pad = int(max(12, 3 * tol_px))
        y0, y1 = max(0, int(ys.min()) - pad), min(crop.shape[0], int(ys.max()) + pad)
        x0, x1 = max(0, int(xs.min()) - pad), min(crop.shape[1], int(xs.max()) + pad)
        roi = np.zeros_like(body_pts, dtype=bool)
        roi[y0:y1, x0:x1] = True
    else:
        roi = np.ones_like(body_pts, dtype=bool)

    sheet_pts = (sheet_main > 0) & roi
    sheet_total = int(sheet_pts.sum())
    sheet_ok = sheet_pts & (dist_to_body <= tol_px)
    sheet_miss = sheet_pts & (dist_to_body > tol_px)
    sheet_explained = float(sheet_ok.sum()) / max(1, sheet_total)

    ox, oy = offset
    red_boxes = _cluster_discrepancy_boxes(body_bad, ox, oy)
    orange_boxes = _cluster_discrepancy_boxes(sheet_miss, ox, oy)

    if not render_overlay:
        return body_supported, sheet_explained, None, red_boxes, orange_boxes

    # Рендерим RGB-наложение для оператора.
    overlay = cv2.cvtColor(crop, cv2.COLOR_GRAY2RGB)
    # Оранжевый: основные линии листа, не объяснённые телом.
    overlay[sheet_miss] = (245, 158, 11)
    # Красный: рёбра тела, которых нет на листе.
    overlay[body_bad] = (239, 68, 68)
    # Зелёный: совпавшие рёбра тела и листа.
    overlay[body_ok] = (34, 197, 94)

    img = Image.fromarray(overlay)
    img.thumbnail((1600, 1600))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return body_supported, sheet_explained, buf.getvalue(), red_boxes, orange_boxes


def _evaluate_revolve(gray: Any, result: Any, *, render_overlay: bool = True) -> dict[str, Any]:
    import cv2
    import numpy as np

    from app.ai.cad_views.extrude_body import main_line_mask
    from app.ai.cad_views.pipeline import tolerant_axis

    profile = result.profile or {}
    outer = profile.get("outer") or []
    bore = profile.get("bore") or []
    box = profile.get("source_box")
    scales = result.scales or {}
    axial = float(scales.get("axial_mm_per_px") or 0.0)
    radial = float(scales.get("radial_mm_per_px") or 0.0)
    if len(outer) < 2 or not box or len(box) != 4 or axial <= 0 or radial <= 0:
        return {"ok": False, "status": "skipped", "reason": "недостаточно данных для перепроекции"}

    g = np.asarray(gray)
    height, width = g.shape[:2]
    x0, y0, x1, y1 = (int(v) for v in box)
    pad = int(0.06 * max(x1 - x0, y1 - y0))
    cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
    cx1, cy1 = min(width, x1 + pad), min(height, y1 + pad)
    crop = g[cy0:cy1, cx0:cx1]
    if crop.size == 0:
        return {"ok": False, "status": "skipped", "reason": "пустой вырез главного вида"}

    _ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    tol_px = max(2.2 * line_px, 4.5)

    # Определяем ориентацию вида и грубое положение торца по основным линиям.
    length_mm = max(float(p["z"]) for p in outer)
    max_d_mm = 2.0 * max(float(p["r"]) for p in outer)
    px_z = 1.0 / axial
    px_r = 1.0 / radial
    expected_len_px = length_mm * px_z
    expected_w_px = max_d_mm * px_r

    # Проверяем обе ориентации (горизонтальная/вертикальная ось) и оба направления (normal/flipped).
    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        return {"ok": False, "status": "skipped", "reason": "на вырезе не найдены основные линии"}

    horiz_fit = abs((xs.max() - xs.min()) - expected_len_px) + abs(
        (ys.max() - ys.min()) - expected_w_px
    )
    vert_fit = abs((ys.max() - ys.min()) - expected_len_px) + abs(
        (xs.max() - xs.min()) - expected_w_px
    )
    vertical = vert_fit < 0.85 * horiz_fit

    work_main = np.ascontiguousarray(np.rot90(sheet_main)) if vertical else sheet_main
    axis_est = float(tolerant_axis(work_main, line_px))
    if vertical:
        # В повёрнутых координатах ось — строка; переводим обратно в столбец выреза.
        axis_px = float(crop.shape[1] - 1 - axis_est)
        z_start_base = float(ys.min())
        z_end_base = float(ys.max())
    else:
        axis_px = axis_est
        z_start_base = float(xs.min())
        z_end_base = float(xs.max())

    # Подбираем точный сдвиг торца (от левого края, от правого края, по центру) и направление.
    z_candidates = [
        z_start_base,
        z_end_base - expected_len_px,
        0.5 * (z_start_base + z_end_base - expected_len_px),
    ]
    inv_sheet = (1 - (sheet_main > 0).astype(np.uint8)) * 255
    dist_to_sheet = cv2.distanceTransform(inv_sheet, cv2.DIST_L2, 3)
    draw_w = max(2, int(round(line_px * 0.6)))

    best_cfg = None
    best_score = -1.0
    for flipped in (False, True):
        for z0_px in z_candidates:
            mask = _draw_revolve_edges(
                crop.shape[:2],
                outer,
                bore,
                z0_px,
                axis_px,
                px_z,
                px_r,
                draw_w,
                flipped=flipped,
                vertical=vertical,
                features=result.features,
            )
            pts = mask > 0
            if not pts.any():
                continue
            sup = float((dist_to_sheet[pts] <= tol_px).mean())
            if sup > best_score:
                best_score = sup
                best_cfg = (flipped, z0_px, mask)

    if best_cfg is None:
        return {"ok": False, "status": "skipped", "reason": "не удалось спроецировать профиль"}

    flipped, _z0, body_mask = best_cfg
    body_supported, sheet_explained, overlay_png, red_boxes, orange_boxes = _score_and_overlay(
        crop, sheet_main, body_mask, tol_px, render_overlay=render_overlay, offset=(cx0, cy0)
    )
    ok = bool(body_supported >= 0.72 and sheet_explained >= 0.50)
    return {
        "ok": ok,
        "status": "passed" if ok else "mismatch",
        "body_supported": round(float(body_supported), 3),
        "sheet_explained": round(float(sheet_explained), 3),
        "flipped": bool(flipped),
        "vertical": bool(vertical),
        "red_boxes": red_boxes,
        "orange_boxes": orange_boxes,
        "overlay_png": overlay_png,
    }


def _evaluate_extrude(gray: Any, result: Any, *, render_overlay: bool = True) -> dict[str, Any]:
    import math

    import cv2
    import numpy as np

    from app.ai.cad_views.extrude_body import main_line_mask

    profile = result.profile or {}
    sketch = profile.get("sketch") or []
    scales = result.scales or {}
    sx = float(scales.get("x_mm_per_px") or scales.get("mm_per_px") or 0.0)
    sy = float(scales.get("y_mm_per_px") or scales.get("mm_per_px") or sx)
    if not sketch or sx <= 0 or sy <= 0:
        return {
            "ok": False,
            "status": "skipped",
            "reason": "нет эскиза или масштаба для перепроекции",
        }

    g = np.asarray(gray)
    height, width = g.shape[:2]
    box = profile.get("source_box")
    if box and len(box) == 4:
        x0, y0, x1, y1 = (int(v) for v in box)
        pad = int(0.06 * max(x1 - x0, y1 - y0))
        cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
        cx1, cy1 = min(width, x1 + pad), min(height, y1 + pad)
        crop = g[cy0:cy1, cx0:cx1]
    else:
        cx0, cy0 = 0, 0
        crop = g

    _ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    tol_px = max(2.5 * line_px, 5.0)
    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        return {"ok": False, "status": "skipped", "reason": "на вырезе не найдены основные линии"}

    px_x = 1.0 / sx
    px_y = 1.0 / sy

    # Expand both line and arc sketch segments into dense 2D contour polylines in mm.
    pts_mm: list[tuple[float, float]] = [(0.0, 0.0)]
    for seg in sketch:
        to = seg.get("to")
        if not (to and len(to) == 2):
            continue
        x_end, y_end = float(to[0]), float(to[1])
        if seg.get("kind") == "arc" and seg.get("center") and len(seg["center"]) == 2:
            cx_m, cy_m = float(seg["center"][0]), float(seg["center"][1])
            x_st, y_st = pts_mm[-1]
            r_m = math.hypot(x_st - cx_m, y_st - cy_m)
            if r_m > 1e-6:
                a0 = math.atan2(y_st - cy_m, x_st - cx_m)
                a1 = math.atan2(y_end - cy_m, x_end - cx_m)
                cw = bool(seg.get("clockwise"))
                span = (a0 - a1) % (2.0 * math.pi) if cw else (a1 - a0) % (2.0 * math.pi)
                if span < 1e-3:
                    span = math.pi
                sign = -1.0 if cw else 1.0
                steps = max(12, int(round(span / (math.pi / 24.0))))
                for k in range(1, steps + 1):
                    ang = a0 + sign * span * (k / steps)
                    pts_mm.append((cx_m + r_m * math.cos(ang), cy_m + r_m * math.sin(ang)))
                continue
        pts_mm.append((x_end, y_end))

    min_x = min(p[0] for p in pts_mm)
    min_y = min(p[1] for p in pts_mm)
    ox = float(xs.min()) - min_x * px_x
    oy = float(ys.min()) - min_y * px_y

    body_mask = np.zeros(crop.shape[:2], dtype=np.uint8)
    draw_w = max(2, int(round(line_px * 0.6)))
    for a, b in zip(pts_mm, pts_mm[1:]):
        p1 = (int(round(ox + a[0] * px_x)), int(round(oy + a[1] * px_y)))
        p2 = (int(round(ox + b[0] * px_x)), int(round(oy + b[1] * px_y)))
        cv2.line(body_mask, p1, p2, 1, draw_w)
    for feat in result.features or []:
        params = feat.get("params") or {}
        d = float(params.get("diameter_mm") or 0.0)
        if d > 0 and "center_x_mm" in params and "center_y_mm" in params:
            cx = int(round(ox + float(params["center_x_mm"]) * px_x))
            cy = int(round(oy + float(params["center_y_mm"]) * px_y))
            rx = max(2, int(round(0.5 * d * px_x)))
            ry = max(2, int(round(0.5 * d * px_y)))
            cv2.ellipse(body_mask, (cx, cy), (rx, ry), 0.0, 0.0, 360.0, 1, draw_w)

    body_supported, sheet_explained, overlay_png, red_boxes, orange_boxes = _score_and_overlay(
        crop, sheet_main, body_mask, tol_px, render_overlay=render_overlay, offset=(cx0, cy0)
    )
    ok = bool(body_supported >= 0.70 and sheet_explained >= 0.50)
    return {
        "ok": ok,
        "status": "passed" if ok else "mismatch",
        "body_supported": round(float(body_supported), 3),
        "sheet_explained": round(float(sheet_explained), 3),
        "red_boxes": red_boxes,
        "orange_boxes": orange_boxes,
        "overlay_png": overlay_png,
    }


def _evaluate_prismatic(gray: Any, result: Any, *, render_overlay: bool = True) -> dict[str, Any]:
    """Reproject prismatic solid view contours + bounds + holes onto main view crop."""
    import cv2
    import numpy as np

    from app.ai.cad_views.extrude_body import main_line_mask

    profile = result.profile or {}
    scales = result.scales or {}
    mm_per_px = float(scales.get("mm_per_px") or 0.0)
    bounds = profile.get("bounds_mm") or []
    box = profile.get("source_box")
    if mm_per_px <= 0 or len(bounds) < 2:
        return {
            "ok": False,
            "status": "skipped",
            "reason": "нет масштаба или габаритов призматического тела",
        }

    g = np.asarray(gray)
    height, width = g.shape[:2]
    if box and len(box) == 4:
        x0, y0, x1, y1 = (int(v) for v in box)
        pad = int(0.06 * max(x1 - x0, y1 - y0))
        cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
        cx1, cy1 = min(width, x1 + pad), min(height, y1 + pad)
        crop = g[cy0:cy1, cx0:cx1]
    else:
        cx0, cy0 = 0, 0
        crop = g

    _ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    tol_px = max(2.5 * line_px, 5.0)
    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        return {"ok": False, "status": "skipped", "reason": "на вырезе не найдены основные линии"}

    px_per_mm = 1.0 / mm_per_px
    draw_w = max(2, int(round(line_px * 0.6)))
    body_mask = np.zeros(crop.shape[:2], dtype=np.uint8)

    # Project candidate sketch outlines if available in feature tree, otherwise outer bounds box.
    cand_features = ((result.candidate or {}).get("candidate") or {}).get("features") or []
    drew_outline = False
    for feat in cand_features:
        params = feat.get("params") or {}
        sketch = params.get("sketch") or params.get("profile")
        if isinstance(sketch, list) and len(sketch) >= 3:
            pts_mm: list[tuple[float, float]] = [(0.0, 0.0)]
            for seg in sketch:
                if isinstance(seg, dict) and seg.get("to") and len(seg["to"]) == 2:
                    pts_mm.append((float(seg["to"][0]), float(seg["to"][1])))
            if len(pts_mm) >= 3:
                min_x = min(p[0] for p in pts_mm)
                min_y = min(p[1] for p in pts_mm)
                ox = float(xs.min()) - min_x * px_per_mm
                oy = float(ys.min()) - min_y * px_per_mm
                for a, b in zip(pts_mm, pts_mm[1:]):
                    p1 = (int(round(ox + a[0] * px_per_mm)), int(round(oy + a[1] * px_per_mm)))
                    p2 = (int(round(ox + b[0] * px_per_mm)), int(round(oy + b[1] * px_per_mm)))
                    cv2.line(body_mask, p1, p2, 1, draw_w)
                drew_outline = True
                break

    if not drew_outline:
        # Fallback: project outer bounding rectangle (X x Z) onto main view anchor.
        bx_mm = float(bounds[0])
        bz_mm = float(bounds[2] if len(bounds) >= 3 else bounds[1])
        x_lo, y_lo = int(xs.min()), int(ys.min())
        x_hi = int(round(x_lo + bx_mm * px_per_mm))
        y_hi = int(round(y_lo + bz_mm * px_per_mm))
        cv2.rectangle(body_mask, (x_lo, y_lo), (x_hi, y_hi), 1, draw_w)

    body_supported, sheet_explained, overlay_png, red_boxes, orange_boxes = _score_and_overlay(
        crop, sheet_main, body_mask, tol_px, render_overlay=render_overlay, offset=(cx0, cy0)
    )
    ok = bool(body_supported >= 0.65 and sheet_explained >= 0.45)
    return {
        "ok": ok,
        "status": "passed" if ok else "mismatch",
        "body_supported": round(float(body_supported), 3),
        "sheet_explained": round(float(sheet_explained), 3),
        "red_boxes": red_boxes,
        "orange_boxes": orange_boxes,
        "overlay_png": overlay_png,
    }


def evaluate_reprojection(gray: Any, result: Any, *, render_overlay: bool = True) -> dict[str, Any]:
    """Сравнить проекцию собранного тела `ViewsResult` с основными линиями исходного листа."""
    if not getattr(result, "ok", False):
        return {"ok": False, "status": "skipped", "reason": "тело не построено"}
    profile = result.profile or {}
    if profile.get("broken_shaft"):
        return {
            "ok": True,
            "status": "skipped",
            "reason": "вал с разрывом (ГОСТ 2.305) — длина тела больше нарисованной",
        }
    kind = profile.get("kind")
    if kind == "extrude":
        return _evaluate_extrude(gray, result, render_overlay=render_overlay)
    if kind == "prismatic":
        return _evaluate_prismatic(gray, result, render_overlay=render_overlay)
    return _evaluate_revolve(gray, result, render_overlay=render_overlay)


__all__ = ["evaluate_reprojection"]
