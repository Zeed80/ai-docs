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
    return mask


def _score_and_overlay(
    crop: Any,
    sheet_main: Any,
    body_mask: Any,
    tol_px: float,
    *,
    render_overlay: bool = True,
) -> tuple[float, float, bytes | None]:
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

    if not render_overlay:
        return body_supported, sheet_explained, None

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
    return body_supported, sheet_explained, buf.getvalue()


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
    body_supported, sheet_explained, overlay_png = _score_and_overlay(
        crop, sheet_main, body_mask, tol_px, render_overlay=render_overlay
    )
    ok = body_supported >= 0.72 and sheet_explained >= 0.50
    return {
        "ok": ok,
        "status": "passed" if ok else "mismatch",
        "body_supported": round(body_supported, 3),
        "sheet_explained": round(sheet_explained, 3),
        "flipped": flipped,
        "vertical": vertical,
        "overlay_png": overlay_png,
    }


def _evaluate_extrude(gray: Any, result: Any, *, render_overlay: bool = True) -> dict[str, Any]:
    import cv2
    import numpy as np

    from app.ai.cad_views.extrude_body import main_line_mask

    profile = result.profile or {}
    sketch = profile.get("sketch") or []
    scales = result.scales or {}
    mm_per_px = float(scales.get("mm_per_px") or 0.0)
    if not sketch or mm_per_px <= 0:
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
        crop = g

    _ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    tol_px = max(2.5 * line_px, 5.0)
    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        return {"ok": False, "status": "skipped", "reason": "на вырезе не найдены основные линии"}

    px_per_mm = 1.0 / mm_per_px
    pts_mm: list[tuple[float, float]] = [(0.0, 0.0)]
    for seg in sketch:
        to = seg.get("to")
        if to and len(to) == 2:
            pts_mm.append((float(to[0]), float(to[1])))
    min_x = min(p[0] for p in pts_mm)
    min_y = min(p[1] for p in pts_mm)
    ox = float(xs.min()) - min_x * px_per_mm
    oy = float(ys.min()) - min_y * px_per_mm

    body_mask = np.zeros(crop.shape[:2], dtype=np.uint8)
    draw_w = max(2, int(round(line_px * 0.6)))
    for a, b in zip(pts_mm, pts_mm[1:]):
        p1 = (int(round(ox + a[0] * px_per_mm)), int(round(oy + a[1] * px_per_mm)))
        p2 = (int(round(ox + b[0] * px_per_mm)), int(round(oy + b[1] * px_per_mm)))
        cv2.line(body_mask, p1, p2, 1, draw_w)
    for feat in result.features or []:
        params = feat.get("params") or {}
        d = float(params.get("diameter_mm") or 0.0)
        if d > 0 and "center_x_mm" in params and "center_y_mm" in params:
            cx = int(round(ox + float(params["center_x_mm"]) * px_per_mm))
            cy = int(round(oy + float(params["center_y_mm"]) * px_per_mm))
            r = max(2, int(round(0.5 * d * px_per_mm)))
            cv2.circle(body_mask, (cx, cy), r, 1, draw_w)

    body_supported, sheet_explained, overlay_png = _score_and_overlay(
        crop, sheet_main, body_mask, tol_px, render_overlay=render_overlay
    )
    ok = body_supported >= 0.70 and sheet_explained >= 0.50
    return {
        "ok": ok,
        "status": "passed" if ok else "mismatch",
        "body_supported": round(body_supported, 3),
        "sheet_explained": round(sheet_explained, 3),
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
        return {
            "ok": False,
            "status": "skipped",
            "reason": "перепроекция призматики пока в разработке",
        }
    return _evaluate_revolve(gray, result, render_overlay=render_overlay)


__all__ = ["evaluate_reprojection"]
