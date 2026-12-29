"""Perception tools (P3.1–P3.4) wrapping deterministic ``cad_views/*`` modules.

Every visual perception/measurement tool returns an image with a prepared-sheet
coordinate frame and measurement overlay (``<= 1024 px``, ``<= 2048 px`` for
``sheet.overview``) so the model can verify what the code actually measured.
"""

from __future__ import annotations

import base64
import io
import math
import re
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
from app.ai.cad_agent.workspace import CadAgentWorkspace, ViewEntry

_SCALE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*:\s*(\d+(?:[.,]\d+)?)")


def _load_sheet_images(ws: CadAgentWorkspace) -> tuple[Image.Image, np.ndarray] | None:
    if not ws.prepared_png:
        return None
    pil_rgb = Image.open(io.BytesIO(ws.prepared_png)).convert("RGB")
    gray = np.asarray(pil_rgb.convert("L"))
    ws.sheet_width_px = pil_rgb.width
    ws.sheet_height_px = pil_rgb.height
    return pil_rgb, gray


def _choose_tick_step(span_px: float) -> int:
    for step in (25, 50, 100, 200, 250, 500, 1000):
        if span_px / step <= 9.0:
            return step
    return 1000


def render_coordinate_frame_png(
    crop_rgb: Image.Image,
    *,
    sheet_bbox: tuple[int, int, int, int],
    max_side: int = 1024,
    title: str = "",
    draw_grid: bool = True,
    rotated_deg: int = 0,
) -> tuple[bytes, str]:
    """Wrap ``crop_rgb`` in a clean pixel-coordinate frame capped at ``max_side``.

    Tick labels along the left/top margins always report coordinates in the
    **prepared-sheet pixel space** (unless rotated, where the badge documents the
    source ``sheet_bbox``).
    """
    margin_l, margin_t, margin_r, margin_b = 48, 28, 14, 22
    inner_max_w = max(64, max_side - margin_l - margin_r)
    inner_max_h = max(64, max_side - margin_t - margin_b)

    img = crop_rgb.convert("RGB")
    if img.width > inner_max_w or img.height > inner_max_h:
        img = img.copy()
        img.thumbnail((inner_max_w, inner_max_h), Image.Resampling.LANCZOS)

    cw, ch = img.width + margin_l + margin_r, img.height + margin_t + margin_b
    canvas = Image.new("RGB", (cw, ch), (255, 255, 255))
    canvas.paste(img, (margin_l, margin_t))
    draw = ImageDraw.Draw(canvas)

    # Outer border around crop area
    x_left, y_top = margin_l, margin_t
    x_right, y_bot = margin_l + img.width - 1, margin_t + img.height - 1
    draw.rectangle([x_left, y_top, x_right, y_bot], outline=(60, 90, 160), width=1)

    sx0, sy0, sx1, sy1 = sheet_bbox
    span_x = max(1.0, float(sx1 - sx0))
    span_y = max(1.0, float(sy1 - sy0))

    if rotated_deg == 0:
        step_x = _choose_tick_step(span_x)
        first_x = int(math.ceil(sx0 / step_x) * step_x)
        for tx in range(first_x, sx1 + 1, step_x):
            px = x_left + int(round((tx - sx0) / span_x * (img.width - 1)))
            if draw_grid and x_left < px < x_right:
                for gy in range(y_top + 2, y_bot, 8):
                    draw.line([(px, gy), (px, min(gy + 3, y_bot))], fill=(210, 225, 245), width=1)
            draw.line([(px, y_top - 4), (px, y_top)], fill=(60, 90, 160), width=1)
            draw.text((max(margin_l, px - 12), y_top - 16), str(tx), fill=(40, 60, 120))

        step_y = _choose_tick_step(span_y)
        first_y = int(math.ceil(sy0 / step_y) * step_y)
        for ty in range(first_y, sy1 + 1, step_y):
            py = y_top + int(round((ty - sy0) / span_y * (img.height - 1)))
            if draw_grid and y_top < py < y_bot:
                for gx in range(x_left + 2, x_right, 8):
                    draw.line([(gx, py), (min(gx + 3, x_right), py)], fill=(210, 225, 245), width=1)
            draw.line([(x_left - 4, py), (x_left, py)], fill=(60, 90, 160), width=1)
            draw.text((4, max(margin_t, py - 5)), str(ty), fill=(40, 60, 120))

    badge = title or f"px [{sx0},{sy0}]..[{sx1},{sy1}]"
    if rotated_deg:
        badge = f"ROT {rotated_deg}° | {badge}"
    draw.text((margin_l, 2), badge[:80], fill=(30, 50, 110))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    raw = buf.getvalue()
    return raw, base64.b64encode(raw).decode("ascii")


def _clamp_bbox(
    bbox: list[float] | tuple[float, float, float, float],
    w: int,
    h: int,
) -> tuple[int, int, int, int] | None:
    x0, y0, x1, y1 = (float(v) for v in bbox[:4])
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    ix0 = max(0, min(w - 1, int(round(x0))))
    iy0 = max(0, min(h - 1, int(round(y0))))
    ix1 = max(ix0 + 1, min(w, int(round(x1))))
    iy1 = max(iy0 + 1, min(h, int(round(y1))))
    if (ix1 - ix0) < 8 or (iy1 - iy0) < 8:
        return None
    return ix0, iy0, ix1, iy1


def _box_iou(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0:
        return 0.0
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def compute_rect_union_coverage(
    target_box: list[int] | list[float] | tuple[float, ...],
    prev_boxes: list[list[float]] | list[list[int]],
) -> float:
    """Return exact fraction (0.0..1.0) of ``target_box`` covered by the union of ``prev_boxes`` (R6.1.2)."""
    tx0, ty0, tx1, ty1 = (float(v) for v in target_box[:4])
    target_area = max(0.0, tx1 - tx0) * max(0.0, ty1 - ty0)
    if target_area <= 0.0 or not prev_boxes:
        return 0.0

    clipped: list[tuple[float, float, float, float]] = []
    xs_set: set[float] = {tx0, tx1}
    ys_set: set[float] = {ty0, ty1}
    for pb in prev_boxes:
        if not (isinstance(pb, (list, tuple)) and len(pb) >= 4):
            continue
        cx0 = max(tx0, float(pb[0]))
        cy0 = max(ty0, float(pb[1]))
        cx1 = min(tx1, float(pb[2]))
        cy1 = min(ty1, float(pb[3]))
        if cx1 > cx0 and cy1 > cy0:
            clipped.append((cx0, cy0, cx1, cy1))
            xs_set.add(cx0)
            xs_set.add(cx1)
            ys_set.add(cy0)
            ys_set.add(cy1)

    if not clipped:
        return 0.0

    xs = np.array(sorted(xs_set), dtype=np.float64)
    ys = np.array(sorted(ys_set), dtype=np.float64)
    covered = np.zeros((len(ys) - 1, len(xs) - 1), dtype=bool)
    for cx0, cy0, cx1, cy1 in clipped:
        ix0 = int(np.searchsorted(xs, cx0))
        ix1 = int(np.searchsorted(xs, cx1))
        iy0 = int(np.searchsorted(ys, cy0))
        iy1 = int(np.searchsorted(ys, cy1))
        if iy1 > iy0 and ix1 > ix0:
            covered[iy0:iy1, ix0:ix1] = True

    dx = np.diff(xs)
    dy = np.diff(ys)
    covered_area = float(np.sum((dy[:, None] * dx[None, :]) * covered))
    return min(1.0, max(0.0, covered_area / target_area))


def _rebind_labels_to_views(ws: CadAgentWorkspace) -> None:
    valid_vids = {v.view_id for v in ws.view_registry}
    geom_views = [v for v in ws.view_registry if v.role not in ("title_block", "notes", "ignore")]
    for entry in ws.label_registry:
        if entry.get("view_id") not in valid_vids:
            entry["view_id"] = None
        bbox = entry.get("bbox_px")
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        cx = 0.5 * (float(bbox[0]) + float(bbox[2]))
        cy = 0.5 * (float(bbox[1]) + float(bbox[3]))
        best_vid: str | None = None
        best_area = float("inf")
        for v in geom_views:
            vx0, vy0, vx1, vy1 = v.bbox_px[:4]
            if vx0 <= cx <= vx1 and vy0 <= cy <= vy1:
                area = max(1.0, (vx1 - vx0) * (vy1 - vy0))
                if area < best_area:
                    best_area = area
                    best_vid = v.view_id
        if best_vid is None and geom_views:
            best_score = float("inf")
            for v in geom_views:
                vx0, vy0, vx1, vy1 = v.bbox_px[:4]
                dx = 0.0 if vx0 <= cx <= vx1 else min(abs(cx - vx0), abs(cx - vx1))
                dy = 0.0 if vy0 <= cy <= vy1 else min(abs(cy - vy0), abs(cy - vy1))
                dist = math.hypot(dx, dy)
                max_span = max(vx1 - vx0, vy1 - vy0, 240.0)
                if dist <= 0.75 * max_span:
                    score = dist + 0.35 * min(dx, dy)
                    if score < best_score:
                        best_score = score
                        best_vid = v.view_id
        if best_vid is not None:
            entry["view_id"] = best_vid


def _find_view(ws: CadAgentWorkspace, view_id: str | None) -> ViewEntry | None:
    if view_id:
        for v in ws.view_registry:
            if v.view_id == view_id:
                return v
        return None
    for v in ws.view_registry:
        if v.role in ("front", "section", "view"):
            return v
    return ws.view_registry[0] if ws.view_registry else None


def _unrotate_norm_bbox(
    bbox_norm: list[float],
    rotate_cw_deg: int,
) -> list[float]:
    """Map a normalized [0..1000] bbox from a clockwise-rotated crop back to upright [0..1000]."""
    x0, y0, x1, y1 = (max(0.0, min(1000.0, float(v))) for v in bbox_norm[:4])
    if rotate_cw_deg == 0:
        return [x0, y0, x1, y1]
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    mapped: list[tuple[float, float]] = []
    for rx, ry in corners:
        if rotate_cw_deg == 90:
            # PIL rotate(-90) = 90° CW: (u, v) -> (1000 - v, u), inverse: (rx, ry) -> (ry, 1000 - rx)
            mapped.append((ry, 1000.0 - rx))
        elif rotate_cw_deg == 180:
            mapped.append((1000.0 - rx, 1000.0 - ry))
        elif rotate_cw_deg == 270:
            # 270° CW (= 90° CCW): (u, v) -> (v, 1000 - u), inverse: (rx, ry) -> (1000 - ry, rx)
            mapped.append((1000.0 - ry, rx))
        else:
            mapped.append((rx, ry))
    xs = [p[0] for p in mapped]
    ys = [p[1] for p in mapped]
    return [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]


def _parse_stamp_scale(raw: str | None) -> float | None:
    m = _SCALE_RE.search(str(raw or ""))
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", "."))
        den = float(m.group(2).replace(",", "."))
        if den > 0 and num > 0:
            return round(num / den, 4)
    except ValueError:
        return None
    return None


def _numeric_labels_for_view(
    ws: CadAgentWorkspace,
    view_id: str | None,
    *,
    kind_filter: set[str] | None = None,
) -> list[float]:
    vals: list[float] = []
    for entry in ws.label_registry:
        if view_id and entry.get("view_id") not in (None, view_id):
            continue
        parsed = entry.get("parsed") or {}
        k = str(parsed.get("kind") or entry.get("kind") or "")
        if kind_filter and k not in kind_filter:
            continue
        val = parsed.get("value")
        if isinstance(val, (int, float)) and float(val) > 0:
            vals.append(float(val))
    return sorted(set(vals))


# ---------------------------------------------------------------------------
# Tool Argument Schemas
# ---------------------------------------------------------------------------


class _EmptyArgs(BaseModel):
    pass


class _ZoomArgs(BaseModel):
    bbox: list[float] = Field(
        ...,
        min_length=4,
        max_length=4,
        description="Рамка [x0, y0, x1, y1] в пикселях подготовленного листа",
    )
    scale: float = Field(default=2.0, ge=1.0, le=4.0, description="Коэффициент увеличения 1..4")
    rotate: Literal[0, 90, 180, 270] = Field(
        default=0, description="Поворот выреза по часовой стрелке (0/90/180/270)"
    )


class _SetViewArgs(BaseModel):
    view_id: str = Field(..., description="Идентификатор вида (например, v1)")
    role: Literal[
        "front",
        "top",
        "side",
        "section",
        "cross_section",
        "detail_view",
        "isometric",
        "title_block",
        "notes",
        "ignore",
    ] = Field(..., description="Подтверждённая роль области")
    axis: str | None = Field(default=None, description="Главная ось вида (X/Y/Z/XY/XZ/YZ)")
    projection_of: str | None = Field(default=None, description="Родительский view_id")
    bbox_px: list[float] | None = Field(
        default=None,
        min_length=4,
        max_length=4,
        description="Уточнённая рамка [x0, y0, x1, y1] в пикселях листа",
    )
    scale: float | None = Field(default=None, gt=0.0, description="Масштаб вида в px/мм")


class _ReadLabelsArgs(BaseModel):
    bbox: list[float] | None = Field(
        default=None,
        min_length=4,
        max_length=4,
        description="Рамка [x0, y0, x1, y1] в пикселях листа (опционально)",
    )
    view_id: str | None = Field(default=None, description="Идентификатор вида из views.detect")
    rotate: Literal[0, 90, 180, 270] = Field(
        default=0, description="Поворот выреза перед чтением (90/270 для вертикальных размеров)"
    )


class _ListLabelsArgs(BaseModel):
    view_id: str | None = Field(default=None, description="Фильтр по view_id")
    kind: str | None = Field(
        default=None,
        description="Фильтр по типу (diameter, radius, thread, linear, chamfer, angle, roughness)",
    )


class _BindLabelArgs(BaseModel):
    label_id: str = Field(..., description="Идентификатор надписи из labels.list (например, lbl_1)")


class _MeasureScaleArgs(BaseModel):
    view_id: str | None = Field(
        default=None, description="Идентификатор вида (по умолчанию главный)"
    )


class _MeasureDistanceArgs(BaseModel):
    p1_px: list[float] = Field(..., min_length=2, max_length=2, description="Точка 1 [x, y] в px")
    p2_px: list[float] = Field(..., min_length=2, max_length=2, description="Точка 2 [x, y] в px")
    view_id: str | None = Field(default=None, description="Вид для пересчёта px → мм")


class _MeasureViewArgs(BaseModel):
    view_id: str = Field(..., description="Идентификатор вида из ViewRegistry")


class _MeasureNominalsArgs(BaseModel):
    view_id: str = Field(..., description="Идентификатор вида из ViewRegistry")
    axis: Literal["horizontal", "vertical", "radial"] = Field(
        default="horizontal", description="Ось привязки замеров к номиналам"
    )


# ---------------------------------------------------------------------------
# R1.1 / R1.2 Deterministic sheet views, shared sheet scale (px/mm), label bind
# ---------------------------------------------------------------------------

_GEOMETRY_VIEW_ROLES: frozenset[str] = frozenset(
    {
        "front",
        "main",
        "view",
        "top",
        "bottom",
        "left",
        "right",
        "side",
        "section",
        "section_full",
        "section_half",
        "cross_section",
    }
)


def _extract_main_and_work_masks(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Return ``(work_ink, main_contour, thin_px, thick_px)`` with sheet frame removed."""
    import cv2

    from app.ai.cad_views.sheet_reading import _frame_lines

    g = np.asarray(gray)
    height, width = g.shape[:2]
    border_px = np.concatenate(
        [g[:2, :].ravel(), g[-2:, :].ravel(), g[:, :2].ravel(), g[:, -2:].ravel()]
    )
    border_mean = float(border_px.mean())
    is_clean_digital = border_mean >= 242.0
    threshold, _ = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = (g < max(1.0, min(float(threshold), 200.0))).astype(np.uint8)

    work = ink & (1 - cv2.dilate(_frame_lines(ink), np.ones((5, 5), np.uint8)))
    runs: list[int] = []
    for y in range(0, height, max(1, height // 200)):
        edges = np.diff(np.concatenate([[0], work[y], [0]]))
        starts, ends = np.where(edges == 1)[0], np.where(edges == -1)[0]
        runs.extend(int(r) for r in ends - starts if 1 <= r <= 14)
    thin = float(np.percentile(runs, 30)) if runs else 2.0
    thick = min(9.0, float(np.percentile(runs, 85))) if runs else 4.0
    kernel = max(2, min(5, int(round((thin + thick) / 2.0))))
    if max(height, width) < 1600 or not is_clean_digital:
        # Photographed/downscaled/SeedVR2-upscaled sheets have anti-aliased contours
        # where morphological opening erases valid geometry; keep connected ink structures.
        min_cc_area = 40 if max(height, width) < 1600 else max(40, int(0.000015 * width * height))
        cnt_w, lbl_w, st_w, _ = cv2.connectedComponentsWithStats(work, 8)
        main = np.zeros_like(work)
        for ci in range(1, cnt_w):
            if int(st_w[ci, cv2.CC_STAT_AREA]) >= min_cc_area:
                main[lbl_w == ci] = 1
        if int(main.sum()) < int(0.10 * work.sum()):
            main = work.copy()
    elif thick > thin + 0.8:
        dist = cv2.distanceTransform(work, cv2.DIST_L2, 3)
        thick_radius = min(2.2, max(1.05, 0.35 * thick))
        seeds = (dist >= thick_radius).astype(np.uint8)
        main = cv2.dilate(seeds, np.ones((3, 3), np.uint8)) & work
        if int(main.sum()) < int(0.08 * work.sum()):
            main = cv2.morphologyEx(work, cv2.MORPH_OPEN, np.ones((kernel, kernel), np.uint8))
    else:
        opened = cv2.morphologyEx(
            work, cv2.MORPH_OPEN, np.ones((max(2, kernel - 1), max(2, kernel - 1)), np.uint8)
        )
        main = opened if int(opened.sum()) >= int(0.15 * work.sum()) else work.copy()
    return work, main, thin, thick


def _split_box_on_whitespace(
    main_mask: np.ndarray,
    box: tuple[int, int, int, int],
    *,
    min_gap_px: int,
    min_box_area: float,
    depth: int = 0,
) -> list[tuple[int, int, int, int]]:
    """Split a box along internal zero-main-line bands so stacked GOST views stay separate."""
    if depth >= 4:
        return [box]
    x0, y0, x1, y1 = box
    sub = main_mask[y0:y1, x0:x1]
    if sub.size == 0:
        return []
    bh, bw = sub.shape[:2]

    for axis in (
        0,
        1,
    ):  # 0 = horizontal band (split vertically), 1 = vertical band (split horizontally)
        proj = (sub > 0).any(axis=1) if axis == 0 else (sub > 0).any(axis=0)
        length = len(proj)
        if length < 3 * min_gap_px:
            continue
        # Find the widest interior zero run
        best_run = (0, 0, 0)  # (run_len, start, end)
        i = 0
        while i < length:
            if not proj[i]:
                j = i
                while j < length and not proj[j]:
                    j += 1
                if i > 0 and j < length and (j - i) > best_run[0]:
                    best_run = (j - i, i, j)
                i = j
            else:
                i += 1
        run_len, r0, r1 = best_run
        if run_len < min_gap_px:
            continue
        if axis == 0:
            parts_raw = [(x0, y0, x1, y0 + r0), (x0, y0 + r1, x1, y1)]
        else:
            parts_raw = [(x0, y0, x0 + r0, y1), (x0 + r1, y0, x1, y1)]
        tight_parts: list[tuple[int, int, int, int]] = []
        for px0, py0, px1, py1 in parts_raw:
            ys, xs = np.nonzero(main_mask[py0:py1, px0:px1] > 0)
            if not ys.size:
                continue
            tx0, ty0 = px0 + int(xs.min()), py0 + int(ys.min())
            tx1, ty1 = px0 + int(xs.max()) + 1, py0 + int(ys.max()) + 1
            if (tx1 - tx0) * (ty1 - ty0) >= min_box_area:
                tight_parts.append((tx0, ty0, tx1, ty1))
        if len(tight_parts) >= 2:
            out: list[tuple[int, int, int, int]] = []
            for part in tight_parts:
                out.extend(
                    _split_box_on_whitespace(
                        main_mask,
                        part,
                        min_gap_px=min_gap_px,
                        min_box_area=min_box_area,
                        depth=depth + 1,
                    )
                )
            return out
    return [box]


def _bridge_wall_coverage(
    work: np.ndarray,
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
    *,
    vertical: bool,
) -> float:
    """Check whether BOTH outer walls bridge the gap between two aligned section halves."""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    band = 6
    if vertical:
        top, bot = (a, b) if ay1 <= by0 else (b, a)
        gy0, gy1 = top[3], bot[1]
        if gy1 <= gy0:
            return 1.0
        gx0 = min(top[0], bot[0])
        gx1 = max(top[2], bot[2])
        left_strip = work[gy0:gy1, max(0, gx0 - band) : gx0 + band + 1]
        right_strip = work[gy0:gy1, max(0, gx1 - band) : gx1 + band + 1]
        if left_strip.size == 0 or right_strip.size == 0:
            return 0.0
        cov_l = float((left_strip > 0).any(axis=1).mean())
        cov_r = float((right_strip > 0).any(axis=1).mean())
        return min(cov_l, cov_r)
    left, right = (a, b) if ax1 <= bx0 else (b, a)
    gx0, gx1 = left[2], right[0]
    if gx1 <= gx0:
        return 1.0
    gy0 = min(left[1], right[1])
    gy1 = max(left[3], right[3])
    top_strip = work[max(0, gy0 - band) : gy0 + band + 1, gx0:gx1]
    bot_strip = work[max(0, gy1 - band) : gy1 + band + 1, gx0:gx1]
    if top_strip.size == 0 or bot_strip.size == 0:
        return 0.0
    cov_t = float((top_strip > 0).any(axis=0).mean())
    cov_b = float((bot_strip > 0).any(axis=0).mean())
    return min(cov_t, cov_b)


def detect_sheet_views(
    gray: np.ndarray,
    *,
    existing: list[ViewEntry] | None = None,
) -> list[ViewEntry]:
    """Detect clean orthographic/section views on a prepared sheet (R1.1 / D-R1b).

    Fixes three prior defects:
    1) ``hatch_share`` is computed on boolean masks (``(h_strokes > 0).sum() / (ink > 0).sum()``)
       instead of mixing uint8 ``{0, 255}`` with ``{0, 1}``.
    2) Thin-only dimension/text clusters (``rest``) are never emitted as geometry views.
    3) Nested inner holes are absorbed into their enclosing view, stacked GOST views are
       split on whitespace bands, and split hollow-section halves connected by continuous
       outer bore walls are merged back into a single section view.
    """
    import cv2

    from app.ai.cad_views.extrude_body import main_line_mask
    from app.ai.cad_views.pipeline import _line_px
    from app.ai.cad_views.section_material import hatch_strokes, ink_mask, symmetry_axis

    h, w = gray.shape[:2]
    sheet_area = float(max(1, w * h))
    work, main, _thin, thick = _extract_main_and_work_masks(gray)
    gap = max(6, int(0.008 * float(np.hypot(h, w))))
    grouped = cv2.dilate(main, np.ones((gap, gap), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, 8)

    raw_boxes: list[tuple[int, int, int, int]] = []
    min_box_area = 0.002 * sheet_area
    for idx in range(1, count):
        x, y, bw, bh, _area = (int(v) for v in stats[idx])
        if bw * bh < min_box_area or (bw >= 0.92 * w and bh >= 0.92 * h):
            continue
        ys, xs = np.nonzero(
            (labels[y : y + bh, x : x + bw] == idx) & (main[y : y + bh, x : x + bw] > 0)
        )
        if not ys.size:
            continue
        bx0, by0 = x + int(xs.min()), y + int(ys.min())
        bx1, by1 = x + int(xs.max()) + 1, y + int(ys.max()) + 1
        if (bx1 - bx0) < max(16, int(0.015 * w)) or (by1 - by0) < max(16, int(0.015 * h)):
            continue
        if (bx1 - bx0) * (by1 - by0) >= min_box_area:
            raw_boxes.append((bx0, by0, bx1, by1))

    # 1. Split clusters that accidentally glued two GOST views across an empty main-line band
    min_split_gap = max(14, int(round(3.5 * max(thick, 3.0))))
    split_boxes: list[tuple[int, int, int, int]] = []
    for box in raw_boxes:
        split_boxes.extend(
            _split_box_on_whitespace(main, box, min_gap_px=min_split_gap, min_box_area=min_box_area)
        )

    # 2. Absorb nested sub-boxes (inner bores / bolt holes inside a view)
    split_boxes.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
    absorbed: list[tuple[int, int, int, int]] = []
    for box in split_boxes:
        bx0, by0, bx1, by1 = box
        b_area = max(1.0, float((bx1 - bx0) * (by1 - by0)))
        inside_parent = False
        for i, parent in enumerate(absorbed):
            px0, py0, px1, py1 = parent
            ix = max(0, min(bx1, px1) - max(bx0, px0))
            iy = max(0, min(by1, py1) - max(by0, py0))
            if (ix * iy) / b_area >= 0.80:
                absorbed[i] = (min(px0, bx0), min(py0, by0), max(px1, bx1), max(py1, by1))
                inside_parent = True
                break
        if not inside_parent:
            absorbed.append(box)

    # 3. Merge split halves of a single hollow section view bridged by continuous outer walls
    merged = list(absorbed)
    changed = True
    while changed:
        changed = False
        i = 0
        while i < len(merged):
            a = merged[i]
            aw, ah = max(1, a[2] - a[0]), max(1, a[3] - a[1])
            j = i + 1
            while j < len(merged):
                b = merged[j]
                bw, bh = max(1, b[2] - b[0]), max(1, b[3] - b[1])
                ov_x = min(a[2], b[2]) - max(a[0], b[0])
                ov_y = min(a[3], b[3]) - max(a[1], b[1])
                dy = max(0, max(a[1] - b[3], b[1] - a[3]))
                dx = max(0, max(a[0] - b[2], b[0] - a[2]))
                vert_aligned = (
                    ov_x >= 0.78 * min(aw, bw)
                    and max(aw, bw) <= 1.25 * min(aw, bw)
                    and dy <= min(0.12 * h, 0.65 * max(ah, bh))
                    and _bridge_wall_coverage(main, a, b, vertical=True) >= 0.65
                )
                horiz_aligned = (
                    ov_y >= 0.78 * min(ah, bh)
                    and max(ah, bh) <= 1.25 * min(ah, bh)
                    and dx <= min(0.12 * w, 0.65 * max(aw, bw))
                    and _bridge_wall_coverage(main, a, b, vertical=False) >= 0.65
                )
                if vert_aligned or horiz_aligned:
                    merged[i] = (
                        min(a[0], b[0]),
                        min(a[1], b[1]),
                        max(a[2], b[2]),
                        max(a[3], b[3]),
                    )
                    a = merged[i]
                    aw, ah = max(1, a[2] - a[0]), max(1, a[3] - a[1])
                    merged.pop(j)
                    changed = True
                    continue
                j += 1
            i += 1

    # Filter out non-view text/dimension-callout clusters:
    # A real geometry view has at least one substantial structural connected component in `main`
    # (not just small isolated text glyphs or a thin horizontal dimension bar).
    filtered_merged: list[tuple[int, int, int, int]] = []
    for x0, y0, x1, y1 in merged:
        bw_m, bh_m = x1 - x0, y1 - y0
        if min(bw_m, bh_m) < max(24, int(0.025 * min(w, h))):
            continue
        sub_main = main[y0:y1, x0:x1]
        n_cc, _lbl_c, st_c, _ = cv2.connectedComponentsWithStats((sub_main > 0).astype(np.uint8), 8)
        max_cc_span = 0
        for ci in range(1, n_cc):
            cw_c, ch_c = int(st_c[ci, cv2.CC_STAT_WIDTH]), int(st_c[ci, cv2.CC_STAT_HEIGHT])
            span_c = max(cw_c, ch_c)
            if span_c > max_cc_span:
                max_cc_span = span_c
        # Reject clusters composed only of small disconnected glyphs/arrowheads
        if max_cc_span < max(40, int(0.45 * max(bw_m, bh_m))):
            continue
        filtered_merged.append((x0, y0, x1, y1))
    merged = filtered_merged or merged

    # Filter out tiny non-view artifacts (e.g. text callout blocks with very low contour aspect)
    band = max(1, h // 12)
    merged.sort(key=lambda b: (b[1] // band, b[0]))
    if not merged:
        merged = [(0, 0, w, h)]

    hatch_thresh = 0.12

    prev_list = list(existing or [])
    candidates: list[ViewEntry] = []
    for idx, (x0, y0, x1, y1) in enumerate(merged, start=1):
        crop = gray[y0:y1, x0:x1]
        if crop.size == 0:
            continue
        line = _line_px(crop)
        ink_c = ink_mask(crop, line)
        ink_cnt = max(1.0, float((ink_c > 0).sum()))
        # Run hatch_strokes strictly on THIN lines so thick 45-deg circular contours
        # are never misclassified as section hatching (GOST 2.303: hatch = thin s/3..s/2).
        thick_c = main[y0:y1, x0:x1] if max(h, w) >= 1600 else main_line_mask(crop)[1]
        thin_c = ((ink_c > 0) & ~(thick_c > 0)).astype(np.uint8)
        h_strokes = hatch_strokes(thin_c, line)
        hatch_share = float((h_strokes > 0).sum()) / ink_cnt
        has_hatch = hatch_share >= hatch_thresh
        sym_y = int(y0 + symmetry_axis(ink_c))
        is_tb = (x0 > 0.52 * w and y0 > 0.72 * h) and not has_hatch
        role = "title_block" if is_tb else ("section" if has_hatch else "view")
        entry = ViewEntry(
            view_id=f"v{idx}",
            bbox_px=[float(x0), float(y0), float(x1), float(y1)],
            role=role,
            axis=None,
            has_hatch=has_hatch,
            label=f"sym_y={sym_y}px, hatch={hatch_share:.2f}",
        )
        for prev in prev_list:
            if _box_iou(prev.bbox_px, entry.bbox_px) >= 0.7:
                entry.role = prev.role
                entry.axis = prev.axis
                entry.scale = prev.scale
                entry.projection_of = prev.projection_of
                break
        candidates.append(entry)

    # Assign main view ("front") and GOST 2.305 relative roles for aligned projections
    geom_views = [c for c in candidates if c.role not in ("title_block", "notes", "ignore")]
    if geom_views and not any(c.role in ("front", "main") for c in geom_views):
        # Prefer the view at the intersection of horizontal + vertical GOST projection rows/cols,
        # breaking ties by non-section preference and largest area.
        def _main_priority(v: ViewEntry) -> tuple[int, int, float]:
            vx0, vy0, vx1, vy1 = v.bbox_px
            vw, vh = max(1.0, vx1 - vx0), max(1.0, vy1 - vy0)
            neighbors = 0
            for o in geom_views:
                if o.view_id == v.view_id:
                    continue
                ox0, oy0, ox1, oy1 = o.bbox_px
                ow, oh = max(1.0, ox1 - ox0), max(1.0, oy1 - oy0)
                if min(vy1, oy1) - max(vy0, oy0) >= 0.50 * min(vh, oh):
                    neighbors += 1
                elif min(vx1, ox1) - max(vx0, ox0) >= 0.50 * min(vw, ow):
                    neighbors += 1
            return (neighbors, 0 if v.has_hatch else 1, vw * vh)

        main_v = max(geom_views, key=_main_priority)
        main_v.role = "front"

    main_view = next((c for c in geom_views if c.role in ("front", "main")), None)
    if main_view is not None:
        mx0, my0, mx1, my1 = main_view.bbox_px
        mcx, mcy = 0.5 * (mx0 + mx1), 0.5 * (my0 + my1)
        mw, mh = max(1.0, mx1 - mx0), max(1.0, my1 - my0)
        for v in geom_views:
            if v.view_id == main_view.view_id:
                continue
            vx0, vy0, vx1, vy1 = v.bbox_px
            vcx, vcy = 0.5 * (vx0 + vx1), 0.5 * (vy0 + vy1)
            vw, vh = max(1.0, vx1 - vx0), max(1.0, vy1 - vy0)
            if v.projection_of is None:
                v.projection_of = main_view.view_id
            if v.role == "view":
                ov_y = min(my1, vy1) - max(my0, vy0)
                ov_x = min(mx1, vx1) - max(mx0, vx0)
                if ov_y >= 0.45 * min(mh, vh) and abs(vcx - mcx) > 0.3 * mw:
                    v.role = "left" if vcx > mcx else "right"
                elif ov_x >= 0.45 * min(mw, vw) and abs(vcy - mcy) > 0.3 * mh:
                    v.role = "top" if vcy > mcy else "bottom"
    return candidates


def _stamp_px_per_mm(ws: CadAgentWorkspace, width: int, height: int) -> float | None:
    """Estimate px/mm from GOST paper format aspect (A4/A3/A2/A1) and stamp scale."""
    stamp_ratio = _parse_stamp_scale(ws.seed_passport.get("scale"))
    if stamp_ratio is None or stamp_ratio <= 0:
        return None
    long_px, short_px = float(max(width, height)), float(min(width, height))
    if short_px <= 0:
        return None
    aspect = long_px / short_px
    if abs(aspect - 1.4142) > 0.08:
        return None
    fmt = str(ws.seed_passport.get("sheet_format") or ws.seed_passport.get("format") or "").upper()
    fmt_long_mm = {"A4": 297.0, "A3": 420.0, "A2": 594.0, "A1": 841.0, "A0": 1189.0}.get(fmt)
    if fmt_long_mm is None:
        # Infer standard 300 DPI format when stamp scale is known
        fmt_long_mm = 420.0 if long_px >= 4200 else 297.0
    px_per_sheet_mm = long_px / fmt_long_mm
    return px_per_sheet_mm * stamp_ratio


def resolve_sheet_px_per_mm(
    ws: CadAgentWorkspace,
    gray: np.ndarray,
    *,
    view_id: str | None = None,
) -> dict[str, Any]:
    """Deterministically estimate shared sheet scale in ``px/mm`` from sheet evidence ONLY.

    Never fits to a 3D body. Combines:
    1) Horizontal and vertical dimension spans matched to ``LabelRegistry``;
    2) Main-contour outer widths/heights of geometry views matched to view/sheet labels;
    3) GOST stamp scale + sheet format fallback.
    """
    from app.ai.cad_views.dimension_lines import axial_spans
    from app.ai.cad_views.labels import parse_label
    from app.ai.cad_views.pipeline import _line_px

    h, w = gray.shape[:2]
    if not ws.view_registry:
        ws.view_registry = detect_sheet_views(gray)
    if ws.view_registry:
        _rebind_labels_to_views(ws)

    geom_views = [v for v in ws.view_registry if v.role in _GEOMETRY_VIEW_ROLES]
    if not geom_views:
        geom_views = list(ws.view_registry)

    # Collect all measurable linear/diameter labels with optional bboxes
    labels_info: list[tuple[float, list[float] | None, str | None, str]] = []
    seen_unloc: set[tuple[float, str | None]] = set()
    for entry in ws.label_registry or []:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        parsed = parse_label(text)
        kind = str(entry.get("kind") or parsed.kind or "unknown")
        val = entry.get("value")
        if val is None:
            val = (entry.get("parsed") or {}).get("value")
        if val is None:
            val = parsed.value
        if kind not in ("linear", "diameter", "thickness", "square", "pcd") or val is None:
            continue
        fval = float(val)
        if 3.0 <= fval <= 5000.0:
            lb = entry.get("bbox_px")
            lb_list = (
                [float(x) for x in lb[:4]]
                if isinstance(lb, (list, tuple)) and len(lb) >= 4
                else None
            )
            lvid = entry.get("view_id")
            if lb_list is None:
                ukey = (round(fval, 2), lvid)
                if ukey in seen_unloc:
                    continue
                seen_unloc.add(ukey)
            labels_info.append((fval, lb_list, lvid, kind))

    # Candidate (px_per_mm, weight, span_px, val_mm, source, meta)
    scale_votes: list[tuple[float, float, float, float, str, dict[str, Any]]] = []
    all_measured_spans: list[float] = []

    if labels_info:
        gray_t = np.ascontiguousarray(gray.T)
        _work, main_mask, _thin, _thick = _extract_main_and_work_masks(gray)
        for v in geom_views:
            bx0, by0, bx1, by1 = (int(round(x)) for x in v.bbox_px[:4])
            bx0, by0 = max(0, bx0), max(0, by0)
            bx1, by1 = min(w, bx1), min(h, by1)
            if bx1 <= bx0 + 10 or by1 <= by0 + 10:
                continue
            pad_x = int(0.45 * (bx1 - bx0))
            pad_y = int(0.45 * (by1 - by0))
            ex0, ey0 = max(0, bx0 - pad_x), max(0, by0 - pad_y)
            ex1, ey1 = min(w, bx1 + pad_x), min(h, by1 + pad_y)
            line = _line_px(gray[by0:by1, bx0:bx1])

            # 1) Dimension lines (horizontal & vertical) matched to nearest labels
            h_spans = axial_spans(
                gray,
                float(ex0),
                float(ex1),
                0.5 * (by0 + by1),
                lambda _x: 0.25 * (by1 - by0),
                line,
                max(50.0, 0.75 * (by1 - by0)),
            )
            v_spans = axial_spans(
                gray_t,
                float(ey0),
                float(ey1),
                0.5 * (bx0 + bx1),
                lambda _y: 0.25 * (bx1 - bx0),
                line,
                max(50.0, 0.75 * (bx1 - bx0)),
            )
            for orient, spans in (("horizontal", h_spans), ("vertical", v_spans)):
                valid_spans = [sp for sp in spans if sp.length >= 20.0]
                for sp in valid_spans:
                    all_measured_spans.append(float(sp.length))
                # Located labels: bind each label to its single closest physical dimension line
                # (tight perpendicular tolerance prevents cross-talk between stacked GOST chains).
                for fval, lb, lvid, _kind in labels_info:
                    if lb is not None:
                        lcx = 0.5 * (lb[0] + lb[2])
                        lcy = 0.5 * (lb[1] + lb[3])
                        lw = max(12.0, lb[2] - lb[0])
                        lh = max(12.0, lb[3] - lb[1])
                        best_sp = None
                        best_d = float("inf")
                        for sp in valid_spans:
                            if orient == "horizontal":
                                along_d = (
                                    0.0
                                    if sp.a <= lcx <= sp.b
                                    else min(abs(lcx - sp.a), abs(lcx - sp.b))
                                )
                                perp_d = abs(lcy - sp.row)
                                if along_d > max(36.0, 1.25 * lw) or perp_d > max(42.0, 1.45 * lh):
                                    continue
                            else:
                                along_d = (
                                    0.0
                                    if sp.a <= lcy <= sp.b
                                    else min(abs(lcy - sp.a), abs(lcy - sp.b))
                                )
                                perp_d = abs(lcx - sp.row)
                                if along_d > max(36.0, 1.25 * lh) or perp_d > max(42.0, 1.45 * lw):
                                    continue
                            d = math.hypot(along_d, perp_d)
                            if d < best_d:
                                best_d = d
                                best_sp = sp
                        if best_sp is not None:
                            cand_s = best_sp.length / fval
                            if 0.4 <= cand_s <= 80.0:
                                w_vote = 4.5 if best_sp.length >= 60.0 else 2.5
                                scale_votes.append(
                                    (
                                        cand_s,
                                        w_vote,
                                        float(best_sp.length),
                                        fval,
                                        f"dim_{orient}",
                                        {
                                            "span_px": [round(best_sp.a, 1), round(best_sp.b, 1)],
                                            "row_px": round(best_sp.row, 1),
                                            "value_mm": fval,
                                            "view_id": v.view_id,
                                        },
                                    )
                                )
                    else:
                        if lvid is not None and lvid != v.view_id:
                            continue
                        for sp in valid_spans:
                            cand_s = sp.length / fval
                            if 0.4 <= cand_s <= 80.0:
                                scale_votes.append(
                                    (
                                        cand_s,
                                        1.0,
                                        float(sp.length),
                                        fval,
                                        f"dim_{orient}",
                                        {
                                            "span_px": [round(sp.a, 1), round(sp.b, 1)],
                                            "row_px": round(sp.row, 1),
                                            "value_mm": fval,
                                            "view_id": v.view_id,
                                        },
                                    )
                                )

            # 2) Pure main-contour outer width & height of the view vs major labels
            import cv2

            sub_m = (main_mask[by0:by1, bx0:bx1] > 0).astype(np.uint8)
            ys_m, xs_m = np.nonzero(sub_m > 0)
            if ys_m.size:
                cw = float(xs_m.max() - xs_m.min())
                ch = float(ys_m.max() - ys_m.min())
                n_cm, _l_cm, st_cm, _ = cv2.connectedComponentsWithStats(sub_m, 8)
                if n_cm > 1:
                    mi_c = max(range(1, n_cm), key=lambda ci: int(st_cm[ci, cv2.CC_STAT_AREA]))
                    mc_w = float(st_cm[mi_c, cv2.CC_STAT_WIDTH])
                    mc_h = float(st_cm[mi_c, cv2.CC_STAT_HEIGHT])
                    if mc_w >= 0.70 * cw:
                        cw = mc_w
                    if mc_h >= 0.70 * ch:
                        ch = mc_h
                view_vals = [
                    fval
                    for fval, lb, lvid, _kind in labels_info
                    if lvid == v.view_id
                    or (
                        lb is not None
                        and ex0 <= 0.5 * (lb[0] + lb[2]) <= ex1
                        and ey0 <= 0.5 * (lb[1] + lb[3]) <= ey1
                    )
                    or lb is None
                ]
                for span_px, tag in ((cw, "contour_w"), (ch, "contour_h")):
                    if span_px < 30.0:
                        continue
                    all_measured_spans.append(span_px)
                    for fval in view_vals:
                        cand_s = span_px / fval
                        if 0.5 <= cand_s <= 80.0:
                            scale_votes.append(
                                (
                                    cand_s,
                                    1.5 if span_px >= 100.0 else 1.0,
                                    span_px,
                                    fval,
                                    tag,
                                    {
                                        "span_px": [0.0, round(span_px, 1)],
                                        "row_px": 0.0,
                                        "value_mm": fval,
                                        "view_id": v.view_id,
                                    },
                                )
                            )

    px_per_mm: float | None = None
    method_used = "unresolved"
    supporting: list[dict[str, Any]] = []

    if scale_votes:
        # Deduplicate repeated votes from the same (view_id, source, val_mm, ~scale)
        dedup_map: dict[
            tuple[Any, ...], tuple[float, float, float, float, str, dict[str, Any]]
        ] = {}
        for item in scale_votes:
            dkey = (
                item[5].get("view_id"),
                item[4],
                round(item[3], 2),
                round(item[0], 2),
            )
            prev = dedup_map.get(dkey)
            if prev is None or item[1] > prev[1]:
                dedup_map[dkey] = item
        dedup_votes = list(dedup_map.values())

        # Physical envelope invariant: the largest geometry-view contour extent V_max (px)
        # divided by sheet px/mm must be compatible with the largest plausible label L_max (mm).
        v_max = max(
            (
                max(float(v.bbox_px[2] - v.bbox_px[0]), float(v.bbox_px[3] - v.bbox_px[1]))
                for v in geom_views
            ),
            default=0.0,
        )
        in_range_vals = [
            fval for fval, *_ in labels_info if v_max <= 0.0 or (0.30 <= (v_max / fval) <= 85.0)
        ]
        l_max = max(in_range_vals, default=max((fval for fval, *_ in labels_info), default=0.0))
        plausible_votes = dedup_votes
        if l_max > 0.0 and v_max > 0.0:
            filt = [it for it in dedup_votes if 0.65 * l_max <= (v_max / it[0]) <= 2.2 * l_max]
            if filt:
                plausible_votes = filt
        # When title-block GOST scale + ISO paper aspect yields a clear physical scale band,
        # prefer votes agreeing with it if at least 2 distinct dimension/contour votes exist there.
        stamp_band_est = _stamp_px_per_mm(ws, w, h)
        if stamp_band_est is not None and stamp_band_est > 0.0:
            band_votes = [
                it
                for it in plausible_votes
                if 0.55 * stamp_band_est <= it[0] <= 1.80 * stamp_band_est
            ]
            distinct_band = {(round(it[3], 1), it[4]) for it in band_votes}
            if len(distinct_band) >= 2:
                plausible_votes = band_votes

        # Consensus clustering within +/-2.5% relative band with Top-K Major-Label Coverage
        unique_vals = sorted({round(fval, 2) for fval, *_ in labels_info})
        major_vals = [fv for fv in unique_vals if l_max > 0.0 and fv >= 0.55 * l_max][-4:]
        best_score = -1.0
        best_cluster: list[tuple[float, float, float, float, str, dict[str, Any]]] = []
        for s_ref, *_ in plausible_votes:
            cluster = [item for item in plausible_votes if abs(item[0] - s_ref) <= 0.025 * s_ref]
            distinct_vals = {round(c[3], 1) for c in cluster}
            distinct_views = {c[5].get("view_id") for c in cluster}
            major_cov = sum(
                1
                for mv in major_vals
                if any(
                    abs(sp - mv * s_ref) <= max(4.0, 0.045 * mv * s_ref)
                    for sp in all_measured_spans
                )
            )
            major_bonus = 8.0 * (major_cov / max(1, len(major_vals))) if major_vals else 0.0
            score = (
                sum(c[1] for c in cluster)
                + 2.5 * len(distinct_vals)
                + 1.0 * len(distinct_views)
                + major_bonus
            )
            if score > best_score:
                best_score = score
                best_cluster = cluster
        if best_cluster:
            # Weighted median preferring larger spans (higher pixel precision)
            long_items = [c for c in best_cluster if c[2] >= 60.0] or best_cluster
            px_per_mm = float(np.median([c[0] for c in long_items]))
            method_used = "sheet_consensus"
            for c in best_cluster[:6]:
                supporting.append(c[5])

            # Refine to exact GOST 2.302 ISO A-format scale on clean white-border drawings
            # ONLY when sheet_consensus is already within +/-3.8% of a discrete GOST scale.
            border_px = np.concatenate(
                [
                    gray[:2, :].ravel(),
                    gray[-2:, :].ravel(),
                    gray[:, :2].ravel(),
                    gray[:, -2:].ravel(),
                ]
            )
            aspect_wh = float(max(w, h)) / float(max(1, min(w, h)))
            if float(border_px.mean()) >= 245.0 and 1.39 <= aspect_wh <= 1.44:
                gost_cands = [
                    (float(max(w, h)) / fmt_w) * ratio
                    for fmt_w in (297.0, 420.0)
                    for ratio in (0.2, 0.25, 0.4, 0.5, 1.0, 2.0, 2.5, 4.0, 5.0)
                ]
                near_gost = [gs for gs in gost_cands if abs(px_per_mm - gs) <= 0.038 * gs]
                if near_gost:
                    px_per_mm = min(near_gost, key=lambda gs: abs(px_per_mm - gs))

    stamp_scale = ws.seed_passport.get("scale")
    stamp_ratio = _parse_stamp_scale(stamp_scale)
    if px_per_mm is None:
        stamp_est = _stamp_px_per_mm(ws, w, h)
        if stamp_est is not None:
            px_per_mm = stamp_est
            method_used = "stamp_format"

    if px_per_mm is None and ws.sheet_px_per_mm and ws.sheet_px_per_mm > 0:
        px_per_mm = float(ws.sheet_px_per_mm)
        method_used = "cached_sheet_scale"

    target_view = _find_view(ws, view_id)
    if (
        px_per_mm is None
        and target_view is not None
        and target_view.scale
        and target_view.scale > 0
    ):
        px_per_mm = float(target_view.scale)
        method_used = "cached_view_scale"

    if px_per_mm is not None and px_per_mm > 0:
        ws.sheet_px_per_mm = round(float(px_per_mm), 5)
        ws.scale_unresolved_reason = None
        for v in geom_views:
            if v.role != "detail_view" and (v.scale is None or method_used == "sheet_consensus"):
                v.scale = round(float(px_per_mm), 5)
        if (
            target_view is not None
            and target_view.scale is None
            and target_view.role != "detail_view"
        ):
            target_view.scale = round(float(px_per_mm), 5)
    else:
        if not geom_views:
            ws.scale_unresolved_reason = "На листе не обнаружены геометрические виды детали."
        elif not labels_info and stamp_ratio is None:
            ws.scale_unresolved_reason = (
                "В реестре нет числовых размерных надписей (мм) и в штампе не указан масштаб ГОСТ."
            )
        elif not labels_info and stamp_ratio is not None:
            ws.scale_unresolved_reason = "В реестре нет числовых размерных надписей (мм), а формат листа нестандартный для вывода px/мм по штампу."
        else:
            ws.scale_unresolved_reason = (
                "Не удалось сопоставить числовые размеры из реестра с размерными линиями или контурами видов "
                "(прочитай размеры на главном виде через labels.read)."
            )

    return {
        "view_id": target_view.view_id if target_view else None,
        "stamp_scale": stamp_scale,
        "stamp_ratio": stamp_ratio,
        "px_per_mm": round(float(px_per_mm), 5) if px_per_mm else None,
        "mm_per_px": round(1.0 / float(px_per_mm), 5) if px_per_mm else None,
        "method": method_used,
        "supporting_spans": supporting,
        "unresolved_reason": ws.scale_unresolved_reason,
        "origin": "measured",
    }


def _ensure_view_scale(
    ws: CadAgentWorkspace,
    gray: np.ndarray,
    view: ViewEntry | None,
) -> tuple[float | None, str | None]:
    """Automatically resolve and cache px/mm scale for a view before any measure.* tool (R2.2)."""
    if view is not None and view.scale and view.scale > 0:
        ws.scale_unresolved_reason = None
        return float(view.scale), None
    if ws.sheet_px_per_mm and ws.sheet_px_per_mm > 0:
        if view is not None and view.role != "detail_view":
            view.scale = float(ws.sheet_px_per_mm)
        ws.scale_unresolved_reason = None
        return float(ws.sheet_px_per_mm), None
    info = resolve_sheet_px_per_mm(ws, gray, view_id=view.view_id if view else None)
    px_per_mm = info.get("px_per_mm")
    if isinstance(px_per_mm, (int, float)) and px_per_mm > 0:
        val = float(px_per_mm)
        if view is not None and view.scale is None and view.role != "detail_view":
            view.scale = val
        return val, None
    reason = str(
        info.get("unresolved_reason") or ws.scale_unresolved_reason or "Масштаб листа не определён."
    )
    return None, reason


def _compute_revolve_profile_data(
    gray: np.ndarray,
    crop_box: tuple[int, int, int, int],
    px_per_mm: float | None,
) -> tuple[dict[str, Any], np.ndarray, int, Any]:
    """Compute revolve profile plateaus in px (and mm if scale is known)."""
    from app.ai.cad_views.pipeline import _line_px
    from app.ai.cad_views.revolve_profile import (
        plateaus,
        profile_from_material,
        trim_silhouette_end_leaders,
    )
    from app.ai.cad_views.section_material import (
        ink_mask,
        material_by_outline,
        section_material,
        symmetry_axis,
    )

    vx0, vy0, vx1, vy1 = crop_box
    crop = gray[vy0:vy1, vx0:vx1]
    line = _line_px(crop)
    ink = ink_mask(crop, line)
    mat, axis_y = section_material(crop, line, revolve=True)
    source_mode = "section_material"
    if int(mat.sum()) < 200:
        mat = material_by_outline(crop, line)
        axis_y = symmetry_axis(mat) if int(mat.sum()) >= 50 else (crop.shape[0] // 2)
        source_mode = "material_by_outline"

    prof = profile_from_material(mat, axis_y, line, ink=ink)
    if prof is not None:
        prof = trim_silhouette_end_leaders(prof, ink, line)

    outer_steps: list[dict[str, Any]] = []
    inner_steps: list[dict[str, Any]] = []
    if prof is not None:
        for xa, xb, r_px in plateaus(prof.outer, 2.0 * line):
            item: dict[str, Any] = {
                "x0_px": round(float(vx0 + xa), 1),
                "x1_px": round(float(vx0 + xb), 1),
                "length_px": round(float(xb - xa), 1),
                "radius_px": round(float(r_px), 1),
                "diameter_px": round(float(2.0 * r_px), 1),
            }
            if px_per_mm:
                item["length_mm"] = round(float(xb - xa) / px_per_mm, 2)
                item["diameter_mm"] = round(float(2.0 * r_px) / px_per_mm, 2)
            outer_steps.append(item)
        for xa, xb, r_px in plateaus(prof.inner, 2.0 * line):
            item = {
                "x0_px": round(float(vx0 + xa), 1),
                "x1_px": round(float(vx0 + xb), 1),
                "length_px": round(float(xb - xa), 1),
                "radius_px": round(float(r_px), 1),
                "diameter_px": round(float(2.0 * r_px), 1),
            }
            if px_per_mm:
                item["length_mm"] = round(float(xb - xa) / px_per_mm, 2)
                item["diameter_mm"] = round(float(2.0 * r_px) / px_per_mm, 2)
            inner_steps.append(item)

    data = {
        "source_mode": source_mode,
        "axis_y_px": round(float(vy0 + axis_y), 1),
        "outer_plateaus": outer_steps,
        "inner_plateaus": inner_steps,
        "px_per_mm": round(float(px_per_mm), 5) if px_per_mm else None,
        "origin": "measured",
    }
    return data, mat, int(axis_y), prof


def _compute_contours_data(
    gray: np.ndarray,
    crop_box: tuple[int, int, int, int],
    px_per_mm: float | None,
    *,
    max_points: int = 40,
    max_holes: int = 24,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """Compute closed main-line outlines and holes in px (and mm if scale is known)."""
    from app.ai.cad_views.extrude_body import outlines

    found = outlines(gray, [crop_box])
    contours_out: list[dict[str, Any]] = []
    for ol in found[:6]:
        pts = [(float(px), float(py)) for px, py in ol.points]
        holes_out: list[dict[str, Any]] = []
        for cx, cy, r in ol.holes[:max_holes]:
            h_item: dict[str, Any] = {
                "cx_px": round(float(cx), 1),
                "cy_px": round(float(cy), 1),
                "diameter_px": round(2.0 * float(r), 1),
            }
            if px_per_mm:
                h_item["diameter_mm"] = round((2.0 * float(r)) / px_per_mm, 2)
            holes_out.append(h_item)

        bx, by, bw, bh = (int(v) for v in ol.box)
        c_item: dict[str, Any] = {
            "bbox_px": [bx, by, bx + bw, by + bh],
            "width_px": bw,
            "height_px": bh,
            "vertex_count": len(pts),
            "points_px": [[round(px, 1), round(py, 1)] for px, py in pts[:max_points]],
            "holes": holes_out,
        }
        if px_per_mm:
            c_item["width_mm"] = round(float(bw) / px_per_mm, 2)
            c_item["height_mm"] = round(float(bh) / px_per_mm, 2)
        contours_out.append(c_item)
    return contours_out, found[:6]


def prepare_turn0_start_packet(ws: CadAgentWorkspace) -> dict[str, Any]:
    """Deterministically build the turn-0 start packet (zero LLM calls, R2.1).

    Populates:
    - ``ws.view_registry`` via ``detect_sheet_views`` + ``_rebind_labels_to_views``;
    - ``ws.sheet_px_per_mm`` and per-view ``scale`` via ``resolve_sheet_px_per_mm``;
    - ``ws.start_packet_overview_b64`` (transient pinned overview with view boxes);
    - ``ws.start_packet`` (compact JSON with views, scale, Stage 1 labels, and
      main-view revolve profile & closed contours in mm/px).
    """
    loaded = _load_sheet_images(ws)
    if loaded is None:
        return {}
    pil_rgb, gray = loaded
    w, h = pil_rgb.size
    ws.sheet_width_px = w
    ws.sheet_height_px = h

    ws.view_registry = detect_sheet_views(gray, existing=ws.view_registry)
    _rebind_labels_to_views(ws)
    scale_info = resolve_sheet_px_per_mm(ws, gray)
    px_per_mm = (
        float(scale_info["px_per_mm"])
        if isinstance(scale_info.get("px_per_mm"), (int, float)) and scale_info["px_per_mm"] > 0
        else None
    )

    # Render one coordinate-framed overview with view boxes overlaid (<= 2048 px)
    overlay = pil_rgb.copy()
    draw = ImageDraw.Draw(overlay)
    palette = [(20, 140, 60), (30, 90, 210), (200, 90, 20), (150, 30, 170), (100, 100, 100)]
    for ci, v in enumerate(ws.view_registry):
        color = (140, 140, 140) if v.role == "title_block" else palette[ci % len(palette)]
        bx0, by0, bx1, by1 = (int(round(val)) for val in v.bbox_px[:4])
        draw.rectangle([bx0, by0, bx1, by1], outline=color, width=3)
        tag = f"{v.view_id}: {v.role}" + (" [hatch]" if v.has_hatch else "")
        draw.rectangle([bx0, max(0, by0 - 18), min(w, bx0 + len(tag) * 7 + 8), by0], fill=color)
        draw.text((bx0 + 4, max(0, by0 - 15)), tag, fill=(255, 255, 255))

    _raw_ov, ov_b64 = render_coordinate_frame_png(
        overlay,
        sheet_bbox=(0, 0, w, h),
        max_side=2048,
        title=f"SHEET OVERVIEW + VIEWS ({w}x{h} px)",
    )
    ws.start_packet_overview_b64 = ov_b64

    geom_views = [v for v in ws.view_registry if v.role in _GEOMETRY_VIEW_ROLES]
    main_view = next((v for v in geom_views if v.role in ("front", "main")), None)
    if main_view is None and geom_views:
        main_view = max(
            geom_views,
            key=lambda v: (v.bbox_px[2] - v.bbox_px[0]) * (v.bbox_px[3] - v.bbox_px[1]),
        )

    revolve_summary: dict[str, Any] = {}
    contours_summary: list[dict[str, Any]] = []
    if main_view is not None:
        crop_box = _clamp_bbox(main_view.bbox_px, w, h)
        if crop_box is not None:
            v_scale = (
                float(main_view.scale) if (main_view.scale and main_view.scale > 0) else px_per_mm
            )
            try:
                rev_data, _mat, _ay, _prof = _compute_revolve_profile_data(gray, crop_box, v_scale)
                revolve_summary = {
                    "view_id": main_view.view_id,
                    "source_mode": rev_data["source_mode"],
                    "axis_y_px": rev_data["axis_y_px"],
                    "outer_plateaus": rev_data["outer_plateaus"][:16],
                    "inner_plateaus": rev_data["inner_plateaus"][:16],
                    "origin": "measured",
                }
            except Exception as exc:  # noqa: BLE001 — record warning instead of failing turn 0
                revolve_summary = {"view_id": main_view.view_id, "error": str(exc)[:160]}
            try:
                c_list, _found = _compute_contours_data(
                    gray, crop_box, v_scale, max_points=16, max_holes=16
                )
                contours_summary = c_list
            except Exception as exc:  # noqa: BLE001
                contours_summary = [{"view_id": main_view.view_id, "error": str(exc)[:160]}]

    compact_labels: list[dict[str, Any]] = []
    for entry in (ws.label_registry or [])[:80]:
        if not isinstance(entry, dict):
            continue
        item_l: dict[str, Any] = {
            "id": str(entry.get("id") or ""),
            "text": str(entry.get("text") or ""),
            "kind": str(entry.get("kind") or (entry.get("parsed") or {}).get("kind") or "unknown"),
        }
        val = entry.get("value")
        if val is None:
            val = (entry.get("parsed") or {}).get("value")
        if val is not None:
            item_l["value"] = round(float(val), 3) if isinstance(val, (int, float)) else val
        if entry.get("view_id"):
            item_l["view_id"] = str(entry["view_id"])
        lb = entry.get("bbox_px")
        if isinstance(lb, (list, tuple)) and len(lb) >= 4:
            item_l["bbox_px"] = [int(round(float(x))) for x in lb[:4]]
        compact_labels.append(item_l)

    packet: dict[str, Any] = {
        "sheet_size_px": [int(w), int(h)],
        "views": [v.to_dict() for v in ws.view_registry],
        "scale": {
            "px_per_mm": scale_info.get("px_per_mm"),
            "mm_per_px": scale_info.get("mm_per_px"),
            "method": scale_info.get("method"),
            "stamp_scale": scale_info.get("stamp_scale"),
            "unresolved_reason": scale_info.get("unresolved_reason"),
        },
        "label_registry_total": len(ws.label_registry),
        "labels": compact_labels,
        "main_view_id": main_view.view_id if main_view is not None else None,
        "main_view_revolve_profile": revolve_summary,
        "main_view_contours": contours_summary,
    }
    ws.start_packet = packet
    return packet


def bind_label_to_view(
    ws: CadAgentWorkspace,
    gray: np.ndarray,
    entry: dict[str, Any],
    *,
    view_geom_cache: dict[tuple[str, int, int, int, int], Any] | None = None,
) -> dict[str, Any]:
    """Deterministically bind a ``LabelRegistry`` entry to dimension/contour geometry on its view."""
    import cv2

    from app.ai.cad_views.dimension_lines import axial_spans
    from app.ai.cad_views.labels import parse_label
    from app.ai.cad_views.pipeline import _line_px

    h, w = gray.shape[:2]
    lb = entry.get("bbox_px")
    if not (isinstance(lb, (list, tuple)) and len(lb) >= 4):
        return {"bound": False, "reason": "missing_bbox", "candidates": []}
    lx0, ly0, lx1, ly1 = (float(v) for v in lb[:4])
    if lx1 <= lx0 or ly1 <= ly0 or ((lx1 - lx0) >= 0.9 * w and (ly1 - ly0) >= 0.9 * h):
        return {"bound": False, "reason": "invalid_or_fullsheet_bbox", "candidates": []}
    lcx, lcy = 0.5 * (lx0 + lx1), 0.5 * (ly0 + ly1)
    lw, lh = max(12.0, lx1 - lx0), max(12.0, ly1 - ly0)

    view = _find_view(ws, entry.get("view_id"))
    if view is None:
        geom_views = [v for v in ws.view_registry if v.role in _GEOMETRY_VIEW_ROLES]
        best_d = float("inf")
        for v in geom_views:
            vx0, vy0, vx1, vy1 = v.bbox_px[:4]
            dx = 0.0 if vx0 <= lcx <= vx1 else min(abs(lcx - vx0), abs(lcx - vx1))
            dy = 0.0 if vy0 <= lcy <= vy1 else min(abs(lcy - vy0), abs(lcy - vy1))
            d = math.hypot(dx, dy)
            if d < best_d and d <= 0.65 * max(vx1 - vx0, vy1 - vy0, 200.0):
                best_d = d
                view = v
    if view is None:
        return {"bound": False, "reason": "no_matching_view", "candidates": []}

    vx0, vy0, vx1, vy1 = (int(round(v)) for v in view.bbox_px[:4])
    vx0, vy0 = max(0, vx0), max(0, vy0)
    vx1, vy1 = min(w, vx1), min(h, vy1)
    if vx1 <= vx0 + 5 or vy1 <= vy0 + 5:
        return {"bound": False, "reason": "empty_view_bbox", "candidates": []}

    text = str(entry.get("text") or "").strip()
    parsed = parse_label(text)
    kind = str(entry.get("kind") or parsed.kind or "unknown")
    val_mm = entry.get("value")
    if val_mm is None:
        val_mm = (entry.get("parsed") or {}).get("value")
    if val_mm is None:
        val_mm = parsed.value
    fval = float(val_mm) if isinstance(val_mm, (int, float)) and val_mm > 0 else None
    px_per_mm = float(view.scale or ws.sheet_px_per_mm or 0.0)
    expected_px = (fval * px_per_mm) if (fval and px_per_mm > 0) else None

    ckey = (view.view_id, vx0, vy0, vx1, vy1)
    cached_geom = view_geom_cache.get(ckey) if view_geom_cache is not None else None
    if cached_geom is None:
        pad_x = int(0.45 * (vx1 - vx0))
        pad_y = int(0.45 * (vy1 - vy0))
        ex0, ey0 = max(0, vx0 - pad_x), max(0, vy0 - pad_y)
        ex1, ey1 = min(w, vx1 + pad_x), min(h, vy1 + pad_y)
        line = _line_px(gray[vy0:vy1, vx0:vx1])

        h_spans = axial_spans(
            gray,
            float(ex0),
            float(ex1),
            0.5 * (vy0 + vy1),
            lambda _x: 0.25 * (vy1 - vy0),
            line,
            max(50.0, 0.75 * (vy1 - vy0)),
        )
        gray_t = np.ascontiguousarray(gray.T)
        v_spans = axial_spans(
            gray_t,
            float(ey0),
            float(ey1),
            0.5 * (vx0 + vx1),
            lambda _y: 0.25 * (vx1 - vx0),
            line,
            max(50.0, 0.75 * (vx1 - vx0)),
        )
        _w_m, main_m, _tn, _tk = _extract_main_and_work_masks(gray[vy0:vy1, vx0:vx1])
        cnts, _ = cv2.findContours(
            (main_m > 0).astype(np.uint8), cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE
        )
        circs: list[tuple[float, float, float]] = []
        for cnt in cnts:
            if len(cnt) < 12:
                continue
            (ccx, ccy), cr = cv2.minEnclosingCircle(cnt)
            if cr < 4.0:
                continue
            area = cv2.contourArea(cnt)
            circ = area / max(1.0, math.pi * cr * cr)
            if circ < 0.55:
                continue
            circs.append((vx0 + float(ccx), vy0 + float(ccy), float(cr)))
        cached_geom = (h_spans, v_spans, circs)
        if view_geom_cache is not None:
            view_geom_cache[ckey] = cached_geom
    h_spans, v_spans, circs = cached_geom

    candidates: list[dict[str, Any]] = []
    for sp in h_spans:
        dx = 0.0 if sp.a <= lcx <= sp.b else min(abs(lcx - sp.a), abs(lcx - sp.b))
        perp = abs(lcy - sp.row)
        if dx > max(36.0, 1.25 * lw) or perp > max(44.0, 1.50 * lh):
            continue
        dist = math.hypot(dx, perp)
        len_err = (
            abs(sp.length - expected_px) / max(1.0, expected_px) if expected_px is not None else 0.0
        )
        candidates.append(
            {
                "orientation": "horizontal",
                "span_px": [round(sp.a, 1), round(sp.b, 1)],
                "line_coord_px": round(sp.row, 1),
                "length_px": round(sp.length, 1),
                "distance_to_label_px": round(dist, 1),
                "length_rel_error": round(len_err, 4),
                "implied_px_per_mm": round(sp.length / fval, 4) if fval else None,
            }
        )
    for sp in v_spans:
        dy = 0.0 if sp.a <= lcy <= sp.b else min(abs(lcy - sp.a), abs(lcy - sp.b))
        perp = abs(lcx - sp.row)
        if dy > max(36.0, 1.25 * lh) or perp > max(44.0, 1.50 * lw):
            continue
        dist = math.hypot(dy, perp)
        len_err = (
            abs(sp.length - expected_px) / max(1.0, expected_px) if expected_px is not None else 0.0
        )
        candidates.append(
            {
                "orientation": "vertical",
                "span_px": [round(sp.a, 1), round(sp.b, 1)],
                "line_coord_px": round(sp.row, 1),
                "length_px": round(sp.length, 1),
                "distance_to_label_px": round(dist, 1),
                "length_rel_error": round(len_err, 4),
                "implied_px_per_mm": round(sp.length / fval, 4) if fval else None,
            }
        )

    # Also detect circular contours inside the view for diameter/radius/thread/pcd labels
    if kind in ("diameter", "radius", "thread", "pcd"):
        for abs_cx, abs_cy, cr in circs:
            diam_px = 2.0 * cr
            target_px = (
                expected_px * (2.0 if kind == "radius" else 1.0)
                if expected_px is not None
                else None
            )
            len_err = (
                abs(diam_px - target_px) / max(1.0, target_px) if target_px is not None else 0.0
            )
            dist_c = max(0.0, math.hypot(lcx - abs_cx, lcy - abs_cy) - cr)
            if dist_c > max(90.0, 1.25 * cr):
                continue
            candidates.append(
                {
                    "orientation": "planar_circle",
                    "center_px": [round(abs_cx, 1), round(abs_cy, 1)],
                    "radius_px": round(cr, 1),
                    "length_px": round(diam_px, 1),
                    "distance_to_label_px": round(dist_c, 1),
                    "length_rel_error": round(len_err, 4),
                    "implied_px_per_mm": round(diam_px / fval, 4) if fval else None,
                }
            )

    # Sort by length agreement (when scale is known) + distance to label bbox
    def _rank(c: dict[str, Any]) -> tuple[int, float]:
        scale_ok = 0 if (expected_px is None or c["length_rel_error"] <= 0.12) else 1
        return (scale_ok, float(c["distance_to_label_px"]) + 200.0 * float(c["length_rel_error"]))

    candidates.sort(key=_rank)
    top = candidates[:5]
    best = top[0] if top else None
    is_bound = bool(
        best is not None and (expected_px is None or float(best["length_rel_error"]) <= 0.12)
    )
    return {
        "bound": is_bound,
        "reason": "" if is_bound else "no_bound_dimension_or_contour",
        "view_id": view.view_id,
        "best": best if is_bound else None,
        "candidates": top,
    }


# ---------------------------------------------------------------------------
# Tool Registration
# ---------------------------------------------------------------------------


def register_perception_tools(
    registry: CadToolRegistry,
    *,
    router: Any | None = None,
) -> None:
    """Register P3.1–P3.4 perception and measurement tools on ``registry``."""

    # --- P3.1: sheet.overview & sheet.zoom ---
    async def _sheet_overview(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Подготовленное изображение листа отсутствует в рабочей области.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, _gray = loaded
        w, h = pil_rgb.size
        _raw, b64 = render_coordinate_frame_png(
            pil_rgb,
            sheet_bbox=(0, 0, w, h),
            max_side=2048,
            title=f"SHEET OVERVIEW ({w}x{h} px)",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Обзор листа ({w}×{h} px) с координатной рамкой прикреплён.",
            data={
                "width_px": w,
                "height_px": h,
                "sheet_bbox_px": [0, 0, w, h],
                "passport": ws.seed_passport,
            },
            image_b64=b64,
        )

    async def _sheet_zoom(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _ZoomArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Подготовленное изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, _gray = loaded
        clamped = _clamp_bbox(args.bbox, pil_rgb.width, pil_rgb.height)
        if clamped is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Некорректная или слишком малая рамка {args.bbox} для листа {pil_rgb.width}×{pil_rgb.height}.",
                warnings=["invalid_bbox"],
            )
        x0, y0, x1, y1 = clamped
        req_box = [int(x0), int(y0), int(x1), int(y1)]
        req_rot = int(args.rotate or 0)
        req_scale = round(float(args.scale), 3)

        # Collect known labels and views intersecting this crop for rich text summary
        labels_in_bbox: list[dict[str, Any]] = []
        for entry in ws.label_registry or []:
            if not isinstance(entry, dict):
                continue
            lb = entry.get("bbox_px")
            if isinstance(lb, (list, tuple)) and len(lb) >= 4:
                lcx = 0.5 * (float(lb[0]) + float(lb[2]))
                lcy = 0.5 * (float(lb[1]) + float(lb[3]))
                if x0 <= lcx <= x1 and y0 <= lcy <= y1:
                    labels_in_bbox.append(
                        {
                            "id": str(entry.get("id") or ""),
                            "text": str(entry.get("text") or ""),
                            "kind": str(entry.get("kind") or ""),
                            "value": entry.get("value"),
                            "bbox_px": [int(round(float(v))) for v in lb[:4]],
                        }
                    )
        views_in_bbox = [v.view_id for v in ws.view_registry if _box_iou(v.bbox_px, req_box) > 0.05]

        # R6.1.2: Content-based zoom cache using exact union coverage (>=85%) at comparable resolution
        def _effective_zoom_res(box: list[float] | list[int], scale: float) -> float:
            w_box = max(1.0, float(box[2]) - float(box[0]))
            h_box = max(1.0, float(box[3]) - float(box[1]))
            return min(float(scale), 1024.0 / max(w_box, h_box))

        req_eff_res = _effective_zoom_res(req_box, req_scale)
        qualifying_prevs: list[dict[str, Any]] = []
        for prev in ws.zoom_cache:
            pbox = prev.get("bbox_px")
            if not (isinstance(pbox, list) and len(pbox) == 4):
                continue
            if int(prev.get("rotate") or 0) != req_rot:
                continue
            prev_scale = float(prev.get("scale") or 1.0)
            prev_eff = float(prev.get("eff_res") or _effective_zoom_res(pbox, prev_scale))
            if req_eff_res > 1.15 * prev_eff:
                continue
            qualifying_prevs.append(prev)

        union_cov = compute_rect_union_coverage(req_box, [p["bbox_px"] for p in qualifying_prevs])
        single_hit_prev: dict[str, Any] | None = None
        for prev in qualifying_prevs:
            if _box_iou(prev["bbox_px"], req_box) >= 0.85:
                single_hit_prev = prev
                break

        if single_hit_prev is not None or union_cov >= 0.85:
            covering = [
                prev
                for prev in qualifying_prevs
                if compute_rect_union_coverage(req_box, [prev["bbox_px"]]) > 0.01
            ]
            ref_prev = single_hit_prev or (covering[-1] if covering else qualifying_prevs[-1])
            prev_id = str(ref_prev.get("zoom_id") or "zoom_cached")
            prev_step = ref_prev.get("step")
            covering_ids = [str(p.get("zoom_id") or "") for p in covering if p.get("zoom_id")]
            lbl_preview = (
                ", ".join(str(item["text"]) for item in labels_in_bbox[:25])
                if labels_in_bbox
                else "нет надписей в реестре (при необходимости вызови labels.read)"
            )
            cov_desc = (
                f"покрыт объединением прошлых вырезов ({', '.join(covering_ids[:6])}) на {union_cov:.0%}"
                if len(covering_ids) > 1 and single_hit_prev is None
                else f"совпадает с {prev_id} (шаг {prev_step}, покрытие {union_cov:.0%})"
            )
            return ToolEnvelope(
                ok=True,
                summary=(
                    f"Повторный вырез [{x0},{y0},{x1},{y1}] {cov_desc} — "
                    f"новое изображение не отправлено. Виды: {views_in_bbox or ['нет']}; "
                    f"надписи ({len(labels_in_bbox)}): {lbl_preview}."
                ),
                data={
                    "zoom_id": prev_id,
                    "cached": True,
                    "cached_from_step": prev_step,
                    "cached_bbox_px": list(ref_prev["bbox_px"]),
                    "covering_zoom_ids": covering_ids or [prev_id],
                    "union_coverage": round(float(union_cov), 4),
                    "bbox_px": req_box,
                    "scale": req_scale,
                    "rotate": req_rot,
                    "labels_in_bbox": labels_in_bbox,
                    "views_in_bbox": views_in_bbox,
                },
                image_b64=None,
                image_ref=prev_id,
                warnings=["zoom_cache_hit"],
            )

        crop = pil_rgb.crop((x0, y0, x1, y1))
        if args.scale > 1.01:
            new_w = max(1, int(round(crop.width * args.scale)))
            new_h = max(1, int(round(crop.height * args.scale)))
            crop = crop.resize((new_w, new_h), Image.Resampling.BICUBIC)
        if args.rotate:
            crop = crop.rotate(-int(args.rotate), expand=True)
        _raw, b64 = render_coordinate_frame_png(
            crop,
            sheet_bbox=(x0, y0, x1, y1),
            max_side=1024,
            title=f"ZOOM [{x0},{y0},{x1},{y1}] x{args.scale:g}",
            rotated_deg=int(args.rotate),
        )
        zoom_id = f"zoom_{len(ws.zoom_cache) + 1}"
        ws.zoom_cache.append(
            {
                "zoom_id": zoom_id,
                "step": ws.completed_steps + 1,
                "bbox_px": req_box,
                "scale": req_scale,
                "eff_res": round(req_eff_res, 4),
                "rotate": req_rot,
                "labels_count": len(labels_in_bbox),
                "views": views_in_bbox,
            }
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Вырез {zoom_id} [{x0},{y0},{x1},{y1}] (scale={args.scale:g}, rotate={args.rotate}°) готов.",
            data={
                "zoom_id": zoom_id,
                "cached": False,
                "bbox_px": req_box,
                "scale": req_scale,
                "rotate": req_rot,
                "labels_in_bbox": labels_in_bbox,
                "views_in_bbox": views_in_bbox,
            },
            image_b64=b64,
        )

    # --- P3.2: views.detect & views.set ---
    async def _views_detect(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Подготовленное изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]
        ws.view_registry = detect_sheet_views(gray, existing=ws.view_registry)
        _rebind_labels_to_views(ws)

        # Draw visual overlay of detected view candidates
        overlay = pil_rgb.copy()
        draw = ImageDraw.Draw(overlay)
        palette = [(20, 140, 60), (30, 90, 210), (200, 90, 20), (150, 30, 170), (100, 100, 100)]
        for ci, v in enumerate(ws.view_registry):
            color = (140, 140, 140) if v.role == "title_block" else palette[ci % len(palette)]
            bx0, by0, bx1, by1 = (int(round(val)) for val in v.bbox_px)
            draw.rectangle([bx0, by0, bx1, by1], outline=color, width=3)
            tag = f"{v.view_id}: {v.role}" + (" [hatch]" if v.has_hatch else "")
            draw.rectangle([bx0, max(0, by0 - 18), min(w, bx0 + len(tag) * 7 + 8), by0], fill=color)
            draw.text((bx0 + 4, max(0, by0 - 15)), tag, fill=(255, 255, 255))

        _raw, b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=(0, 0, w, h),
            max_side=1024,
            title=f"VIEWS DETECTED ({len(ws.view_registry)})",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Найдено областей/видов: {len(ws.view_registry)} (роли — кандидаты; уточни через views.set).",
            data={"views": [v.to_dict() for v in ws.view_registry]},
            image_b64=b64,
        )

    async def _views_set(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _SetViewArgs)
        target = _find_view(ws, args.view_id)
        if target is None:
            if args.bbox_px is None:
                return ToolEnvelope(
                    ok=False,
                    summary=f"Вид '{args.view_id}' не найден; укажи bbox_px для создания нового вида.",
                    warnings=["view_not_found"],
                )
            target = ViewEntry(
                view_id=args.view_id,
                bbox_px=[float(v) for v in args.bbox_px[:4]],
                role=args.role,
                axis=args.axis,
                scale=args.scale,
                projection_of=args.projection_of,
            )
            ws.view_registry.append(target)
        else:
            target.role = args.role
            if args.axis is not None:
                target.axis = args.axis
            if args.projection_of is not None:
                target.projection_of = args.projection_of
            if args.bbox_px is not None:
                target.bbox_px = [float(v) for v in args.bbox_px[:4]]
            if args.scale is not None:
                target.scale = float(args.scale)
        _rebind_labels_to_views(ws)
        return ToolEnvelope(
            ok=True,
            summary=f"Вид {target.view_id} обновлён: role={target.role}, axis={target.axis}, scale={target.scale}.",
            data={"view": target.to_dict(), "views": [v.to_dict() for v in ws.view_registry]},
        )

    # --- P3.3: labels.read, labels.list, labels.bind ---
    async def _labels_read(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        from app.ai.agent_config import get_builtin_agent_config, thinking_enabled_for
        from app.ai.cad_api_constructor.pipeline import (
            _ZONE_READ_PROMPT,
            ZONE_READING_JSON_SCHEMA,
            LabelEntry,
            _dedup_label_registry,
            _parse_zone_readout,
        )
        from app.ai.router import ai_router
        from app.ai.schemas import AIRequest, AITask, ChatMessage, ImagePart, TextPart

        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Подготовленное изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        assert isinstance(args, _ReadLabelsArgs)
        pil_rgb, _gray = loaded
        w, h = pil_rgb.size

        if args.bbox is not None:
            crop_box = _clamp_bbox(args.bbox, w, h)
            if crop_box is None:
                return ToolEnvelope(
                    ok=False, summary=f"Некорректная рамка {args.bbox}.", warnings=["invalid_bbox"]
                )
            zone_title = f"BBOX {list(crop_box)}"
        elif args.view_id is not None:
            view = _find_view(ws, args.view_id)
            if view is None:
                return ToolEnvelope(
                    ok=False,
                    summary=f"Вид '{args.view_id}' не найден.",
                    warnings=["view_not_found"],
                )
            crop_box = _clamp_bbox(view.bbox_px, w, h) or (0, 0, w, h)
            zone_title = f"VIEW {view.view_id}"
        else:
            crop_box = (0, 0, w, h)
            zone_title = "ВЕСЬ ЛИСТ"

        x0, y0, x1, y1 = crop_box
        crop = pil_rgb.crop(crop_box)
        if args.rotate:
            crop = crop.rotate(-int(args.rotate), expand=True)
        send_img = crop.copy()
        if max(send_img.size) > 1800:
            send_img.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        send_img.save(buf, format="PNG", optimize=True)
        crop_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        cfg = get_builtin_agent_config()
        t_cfg = thinking_enabled_for(cfg, "cad_agent")
        eff_thinking = True if t_cfg is None else bool(t_cfg)

        req = AIRequest(
            task=AITask.CAD_SPEC_READ,
            messages=[
                ChatMessage(
                    role="user",
                    content=[
                        TextPart(text=_ZONE_READ_PROMPT),
                        ImagePart(b64=crop_b64, media_type="image/png"),
                    ],
                )
            ],
            confidential=True,
            allow_cloud=False,
            thinking=eff_thinking,
            max_output_tokens=8192 if eff_thinking else 4096,
            inference_params={"temperature": 0.1, "reasoning_budget_tokens": 2048},
            metadata={"json_schema": ZONE_READING_JSON_SCHEMA},
        )
        active_router = router or ai_router
        resp = await active_router.run(req)
        raw_txt = (resp.text or "").strip()

        detected_region_dicts = [
            {"id": v.view_id, "bbox_px": list(v.bbox_px), "role": v.role} for v in ws.view_registry
        ]
        # If rotated, un-rotate normalized bbox_in_zone coordinates in JSON before mapping to sheet px
        unrotate_warn = False
        if args.rotate:
            import json as _json

            try:
                parsed_json = _json.loads(raw_txt)
                if isinstance(parsed_json, dict) and isinstance(parsed_json.get("labels"), list):
                    for item in parsed_json["labels"]:
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("bbox_in_zone"), list)
                            and len(item["bbox_in_zone"]) >= 4
                        ):
                            item["bbox_in_zone"] = _unrotate_norm_bbox(
                                item["bbox_in_zone"], int(args.rotate)
                            )
                    raw_txt = _json.dumps(parsed_json, ensure_ascii=False)
            except Exception as exc:  # noqa: BLE001
                ws.add_warning(f"labels.read unrotate_bbox: {type(exc).__name__}: {str(exc)[:160]}")
                unrotate_warn = True

        _formatted, new_entries, _sheet_kind, _used_json = _parse_zone_readout(
            raw_txt,
            zone_title=zone_title,
            zone_box=crop_box,
            enc_size=(x1 - x0, y1 - y0),
            sheet_size=(w, h),
            detected_regions=detected_region_dicts,
            next_label_idx=len(ws.label_registry) + 1,
        )

        # Merge with existing workspace LabelRegistry and deduplicate within 28 px
        existing_objs = [LabelEntry.from_dict(d) for d in ws.label_registry if isinstance(d, dict)]
        merged = _dedup_label_registry([*existing_objs, *new_entries])
        ws.label_registry = merged.to_dict()
        _rebind_labels_to_views(ws)

        # Overlay newly read boxes on the upright crop
        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        for ent in new_entries:
            lx0 = max(0, int(round(ent.bbox_px[0] - x0)))
            ly0 = max(0, int(round(ent.bbox_px[1] - y0)))
            lx1 = min(overlay.width - 1, int(round(ent.bbox_px[2] - x0)))
            ly1 = min(overlay.height - 1, int(round(ent.bbox_px[3] - y0)))
            if lx1 > lx0 and ly1 > ly0:
                draw.rectangle([lx0, ly0, lx1, ly1], outline=(20, 160, 60), width=2)
                draw.text((lx0 + 2, max(0, ly0 - 12)), ent.text[:24], fill=(10, 120, 40))

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"LABELS READ ({len(new_entries)})",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Прочитано надписей в области {zone_title}: {len(new_entries)} (всего в реестре: {len(ws.label_registry)}).",
            data={
                "read_labels": [e.to_dict() for e in new_entries],
                "total_labels": len(ws.label_registry),
            },
            image_b64=ov_b64,
            warnings=["unrotate_bbox_failed"] if unrotate_warn else [],
        )

    async def _labels_list(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _ListLabelsArgs)
        items: list[dict[str, Any]] = []
        for entry in ws.label_registry:
            if args.view_id and entry.get("view_id") != args.view_id:
                continue
            if args.kind:
                ek = str(entry.get("kind") or "").lower()
                pk = str((entry.get("parsed") or {}).get("kind") or "").lower()
                if args.kind.lower() not in (ek, pk):
                    continue
            items.append(entry)
        return ToolEnvelope(
            ok=True,
            summary=f"Надписей в реестре по фильтру: {len(items)} из {len(ws.label_registry)}.",
            data={"labels": items, "total": len(ws.label_registry)},
        )

    async def _labels_bind(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _BindLabelArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]

        entry = next((e for e in ws.label_registry if str(e.get("id")) == args.label_id), None)
        if entry is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Надпись '{args.label_id}' не найдена в LabelRegistry.",
                warnings=["label_not_found"],
            )
        res = bind_label_to_view(ws, gray, entry)
        top = list(res.get("candidates") or [])
        view = _find_view(ws, res.get("view_id") or entry.get("view_id"))
        if view is not None:
            vx0, vy0, vx1, vy1 = (int(round(v)) for v in view.bbox_px[:4])
        else:
            vx0, vy0, vx1, vy1 = 0, 0, w, h
        vx0, vy0 = max(0, vx0), max(0, vy0)
        vx1, vy1 = min(w, vx1), min(h, vy1)
        lb = entry.get("bbox_px") or [vx0, vy0, vx1, vy1]

        # Overlay label box (green) + candidate dimension spans / circles (blue/orange)
        crop_box = (vx0, vy0, vx1, vy1)
        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        draw.rectangle(
            [lb[0] - vx0, lb[1] - vy0, lb[2] - vx0, lb[3] - vy0],
            outline=(20, 170, 50),
            width=3,
        )
        for ci, cand in enumerate(top):
            color = (30, 100, 230) if ci == 0 else (230, 130, 20)
            if cand.get("orientation") == "planar_circle" and cand.get("center_px"):
                ccx, ccy = cand["center_px"]
                cr = float(cand.get("radius_px") or 10.0)
                draw.ellipse(
                    [ccx - cr - vx0, ccy - cr - vy0, ccx + cr - vx0, ccy + cr - vy0],
                    outline=color,
                    width=3,
                )
            elif cand.get("span_px"):
                a, b = cand["span_px"]
                rc = cand["line_coord_px"]
                if cand["orientation"] == "horizontal":
                    draw.line([(a - vx0, rc - vy0), (b - vx0, rc - vy0)], fill=color, width=3)
                else:
                    draw.line([(rc - vx0, a - vy0), (rc - vx0, b - vy0)], fill=color, width=3)

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"BIND {args.label_id}: {entry.get('text', '')}",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Для надписи {args.label_id} ('{entry.get('text')}') найдено {len(top)} кандидатов размерных линий.",
            data={
                "label": entry,
                "bound": bool(res.get("bound")),
                "view_id": res.get("view_id"),
                "best": res.get("best"),
                "candidates": top,
                "origin": "measured",
            },
            image_b64=ov_b64,
        )

    # --- P3.4: measure.scale, measure.distance, measure.revolve_profile, measure.contour, measure.nominals ---
    async def _measure_scale(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _MeasureScaleArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]

        scale_info = resolve_sheet_px_per_mm(ws, gray, view_id=args.view_id)
        px_per_mm = scale_info.get("px_per_mm")
        method_used = str(scale_info.get("method") or "unresolved")
        supporting = list(scale_info.get("supporting_spans") or [])
        stamp_scale = scale_info.get("stamp_scale")

        view = _find_view(ws, args.view_id)
        crop_box = _clamp_bbox(view.bbox_px, w, h) if view is not None else (0, 0, w, h)
        if crop_box is None:
            crop_box = (0, 0, w, h)
        vx0, vy0, vx1, vy1 = crop_box

        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        for sup in supporting:
            a, b = sup.get("span_px") or (0.0, 0.0)
            r = float(sup.get("row_px") or 0.0)
            if r > 0 and b > a:
                draw.line([(a - vx0, r - vy0), (b - vx0, r - vy0)], fill=(20, 160, 60), width=3)
                draw.text(
                    (0.5 * (a + b) - vx0, max(0, r - vy0 - 14)),
                    f"{sup['value_mm']:g}mm",
                    fill=(10, 120, 40),
                )

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"SCALE {px_per_mm:.3f} px/mm ({method_used})"
            if px_per_mm
            else f"SCALE stamp={stamp_scale or '?'}",
        )
        unres = scale_info.get("unresolved_reason")
        if px_per_mm is None:
            return ToolEnvelope(
                ok=False,
                summary=(
                    f"Масштаб вида {view.view_id if view else 'sheet'} не определён: "
                    f"{unres or 'недостаточно данных на листе'}"
                ),
                data=scale_info,
                image_b64=ov_b64,
                warnings=["scale_unresolved"],
            )
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Масштаб вида {view.view_id if view else 'sheet'}: "
                f"{px_per_mm:.4f} px/мм ({method_used})"
                + (f", штамп {stamp_scale}" if stamp_scale else "")
            ),
            data=scale_info,
            image_b64=ov_b64,
        )

    async def _measure_distance(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _MeasureDistanceArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        w, h = pil_rgb.size
        x1, y1 = float(args.p1_px[0]), float(args.p1_px[1])
        x2, y2 = float(args.p2_px[0]), float(args.p2_px[1])
        dx, dy = x2 - x1, y2 - y1
        dist_px = math.hypot(dx, dy)

        if not ws.view_registry:
            ws.view_registry = detect_sheet_views(gray)
            _rebind_labels_to_views(ws)

        view = _find_view(ws, args.view_id)
        if view is None:
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            for v in ws.view_registry:
                if v.bbox_px[0] <= mx <= v.bbox_px[2] and v.bbox_px[1] <= my <= v.bbox_px[3]:
                    view = v
                    break
        px_per_mm, unres = _ensure_view_scale(ws, gray, view)
        dist_mm = round(dist_px / px_per_mm, 3) if px_per_mm else None

        pad = max(60, int(round(0.35 * dist_px)))
        crop_box = (
            max(0, int(round(min(x1, x2) - pad))),
            max(0, int(round(min(y1, y2) - pad))),
            min(w, int(round(max(x1, x2) + pad))),
            min(h, int(round(max(y1, y2) + pad))),
        )
        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        lx1, ly1 = x1 - crop_box[0], y1 - crop_box[1]
        lx2, ly2 = x2 - crop_box[0], y2 - crop_box[1]
        draw.line([(lx1, ly1), (lx2, ly2)], fill=(220, 40, 40), width=3)
        for lx, ly in ((lx1, ly1), (lx2, ly2)):
            draw.ellipse([lx - 5, ly - 5, lx + 5, ly + 5], outline=(20, 120, 220), width=2)
        lbl = f"{dist_px:.1f}px" + (f" / {dist_mm:.2f}mm" if dist_mm is not None else "")
        draw.text((0.5 * (lx1 + lx2) + 4, 0.5 * (ly1 + ly2) - 12), lbl, fill=(200, 20, 20))

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"DIST {lbl}",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Расстояние между точками: {dist_px:.1f} px"
            + (
                f" ({dist_mm:.2f} мм по масштабу {view.view_id if view else 'sheet'})"
                if dist_mm is not None
                else f" (масштаб не определён: {unres})."
            ),
            data={
                "p1_px": [x1, y1],
                "p2_px": [x2, y2],
                "dx_px": round(dx, 2),
                "dy_px": round(dy, 2),
                "distance_px": round(dist_px, 2),
                "distance_mm": dist_mm,
                "dx_mm": round(dx / px_per_mm, 3) if px_per_mm else None,
                "dy_mm": round(dy / px_per_mm, 3) if px_per_mm else None,
                "px_per_mm": round(float(px_per_mm), 5) if px_per_mm else None,
                "scale_unresolved_reason": unres,
                "origin": "measured",
            },
            image_b64=ov_b64,
            warnings=["scale_unresolved"] if px_per_mm is None else [],
        )

    async def _measure_revolve_profile(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _MeasureViewArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]

        if not ws.view_registry:
            ws.view_registry = detect_sheet_views(gray)
            _rebind_labels_to_views(ws)

        view = _find_view(ws, args.view_id)
        if view is None:
            return ToolEnvelope(
                ok=False, summary=f"Вид '{args.view_id}' не найден.", warnings=["view_not_found"]
            )
        crop_box = _clamp_bbox(view.bbox_px, w, h)
        if crop_box is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Некорректная рамка вида '{args.view_id}'.",
                warnings=["invalid_bbox"],
            )
        px_per_mm, unres = _ensure_view_scale(ws, gray, view)
        rev_data, mat, axis_y, prof = _compute_revolve_profile_data(gray, crop_box, px_per_mm)
        source_mode = rev_data["source_mode"]
        outer_steps = rev_data["outer_plateaus"]
        inner_steps = rev_data["inner_plateaus"]

        # Build visual overlay (cyan material tint + red symmetry axis + green outer + magenta inner)
        ov_np = np.asarray(pil_rgb.crop(crop_box)).copy()
        if mat.shape[:2] == ov_np.shape[:2]:
            mask_bool = mat > 0
            ov_np[mask_bool] = (0.72 * ov_np[mask_bool] + 0.28 * np.array([0, 210, 230])).astype(
                np.uint8
            )
        overlay = Image.fromarray(ov_np)
        draw = ImageDraw.Draw(overlay)
        draw.line([(0, axis_y), (overlay.width - 1, axis_y)], fill=(220, 40, 40), width=2)

        if prof is not None:
            if len(prof.outer) >= 2:
                pts_top = [(x, axis_y - r) for x, r in prof.outer]
                pts_bot = [(x, axis_y + r) for x, r in prof.outer]
                draw.line(pts_top, fill=(20, 180, 40), width=3)
                draw.line(pts_bot, fill=(20, 180, 40), width=2)
            if len(prof.inner) >= 2:
                pts_in_top = [(x, axis_y - r) for x, r in prof.inner]
                pts_in_bot = [(x, axis_y + r) for x, r in prof.inner]
                draw.line(pts_in_top, fill=(200, 30, 190), width=3)
                draw.line(pts_in_bot, fill=(200, 30, 190), width=2)

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"REVOLVE {view.view_id} ({source_mode}, outer={len(outer_steps)}, inner={len(inner_steps)})",
        )
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Профиль вращения вида {view.view_id} ({source_mode}): "
                f"наружных ступеней {len(outer_steps)}, внутренних {len(inner_steps)}."
                + (f" Масштаб не определён: {unres}" if px_per_mm is None else "")
                + " Проверь по наложению, не захвачены ли размерные линии."
            ),
            data={
                "view_id": view.view_id,
                **rev_data,
                "scale_unresolved_reason": unres,
            },
            image_b64=ov_b64,
            warnings=["scale_unresolved"] if px_per_mm is None else [],
        )

    async def _measure_contour(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _MeasureViewArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]

        if not ws.view_registry:
            ws.view_registry = detect_sheet_views(gray)
            _rebind_labels_to_views(ws)

        view = _find_view(ws, args.view_id)
        if view is None:
            return ToolEnvelope(
                ok=False, summary=f"Вид '{args.view_id}' не найден.", warnings=["view_not_found"]
            )
        crop_box = _clamp_bbox(view.bbox_px, w, h)
        if crop_box is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Некорректная рамка вида '{args.view_id}'.",
                warnings=["invalid_bbox"],
            )
        vx0, vy0, _vx1, _vy1 = crop_box
        px_per_mm, unres = _ensure_view_scale(ws, gray, view)
        contours_out, found = _compute_contours_data(gray, crop_box, px_per_mm)

        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        for ol in found:
            pts = [(float(px), float(py)) for px, py in ol.points]
            if len(pts) >= 2:
                local_pts = [(px - vx0, py - vy0) for px, py in pts] + [
                    (pts[0][0] - vx0, pts[0][1] - vy0)
                ]
                draw.line(local_pts, fill=(20, 175, 50), width=3)
            for cx, cy, r in ol.holes[:24]:
                draw.ellipse(
                    [cx - r - vx0, cy - r - vy0, cx + r - vx0, cy + r - vy0],
                    outline=(200, 30, 180),
                    width=2,
                )

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"CONTOUR {view.view_id} ({len(contours_out)} outlines)",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Найдено замкнутых контуров на виде {view.view_id}: {len(contours_out)}."
            + (f" Масштаб не определён: {unres}" if px_per_mm is None else ""),
            data={
                "view_id": view.view_id,
                "contours": contours_out,
                "px_per_mm": round(float(px_per_mm), 5) if px_per_mm else None,
                "scale_unresolved_reason": unres,
                "origin": "measured",
            },
            image_b64=ov_b64,
            warnings=["scale_unresolved"] if px_per_mm is None else [],
        )

    async def _measure_nominals(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_views.dimension_lines import axial_spans
        from app.ai.cad_views.nominals import snap_axis, snap_diameter
        from app.ai.cad_views.pipeline import _line_px

        assert isinstance(args, _MeasureNominalsArgs)
        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]

        if not ws.view_registry:
            ws.view_registry = detect_sheet_views(gray)
            _rebind_labels_to_views(ws)

        view = _find_view(ws, args.view_id)
        if view is None:
            return ToolEnvelope(
                ok=False, summary=f"Вид '{args.view_id}' не найден.", warnings=["view_not_found"]
            )
        crop_box = _clamp_bbox(view.bbox_px, w, h)
        if crop_box is None:
            return ToolEnvelope(
                ok=False,
                summary=f"Некорректная рамка вида '{args.view_id}'.",
                warnings=["invalid_bbox"],
            )
        vx0, vy0, vx1, vy1 = crop_box
        line = _line_px(gray[vy0:vy1, vx0:vx1])
        # R2.2 (D-R2b): Never fabricate px_per_mm = 1.0 when scale is unresolved.
        px_per_mm, unres = _ensure_view_scale(ws, gray, view)
        if px_per_mm is None or px_per_mm <= 0:
            return ToolEnvelope(
                ok=False,
                summary=f"Не удалось привязать станции вида {view.view_id} в мм: {unres}",
                data={
                    "view_id": view.view_id,
                    "axis": args.axis,
                    "px_per_mm": None,
                    "scale_unresolved_reason": unres,
                    "origin": "measured",
                },
                warnings=["scale_unresolved"],
            )

        labels_pool = _numeric_labels_for_view(ws, view.view_id)
        if not labels_pool:
            labels_pool = _numeric_labels_for_view(ws, None)

        # Gather station coordinates from dimension lines along the requested axis
        if args.axis == "vertical":
            spans = axial_spans(
                np.ascontiguousarray(gray.T),
                float(vy0),
                float(vy1),
                0.5 * (vx0 + vx1),
                lambda _y: 0.25 * (vx1 - vx0),
                line,
                max(40.0, 0.65 * (vx1 - vx0)),
            )
            origin_px = float(vy0)
        else:
            spans = axial_spans(
                gray,
                float(vx0),
                float(vx1),
                0.5 * (vy0 + vy1),
                lambda _x: 0.25 * (vy1 - vy0),
                line,
                max(40.0, 0.65 * (vy1 - vy0)),
            )
            origin_px = float(vx0)

        raw_stations_px = sorted(
            {round(sp.a, 1) for sp in spans} | {round(sp.b, 1) for sp in spans}
        )
        if raw_stations_px:
            origin_px = raw_stations_px[0]
        rel_mm = [round((s - origin_px) / px_per_mm, 3) for s in raw_stations_px]

        snapped_map: dict[float, float] = {}
        if args.axis == "radial":
            for v in rel_mm:
                if v > 0:
                    snapped_map[v] = snap_diameter(v, labels_pool)
        elif rel_mm and labels_pool:
            tol = max(1.0, 4.0 / px_per_mm)
            snapped_map = snap_axis(rel_mm, labels_pool, tolerance=tol, chain=True)

        snapped_rows: list[dict[str, Any]] = []
        unexplained_px: list[float] = []
        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)

        for sp_px, val_mm in zip(raw_stations_px, rel_mm):
            matched_nom = snapped_map.get(val_mm)
            is_snapped = matched_nom is not None
            color = (20, 170, 50) if is_snapped else (230, 130, 20)
            if args.axis == "vertical":
                y_loc = sp_px - vy0
                draw.line([(0, y_loc), (overlay.width - 1, y_loc)], fill=color, width=2)
            else:
                x_loc = sp_px - vx0
                draw.line([(x_loc, 0), (x_loc, overlay.height - 1)], fill=color, width=2)
            if is_snapped:
                snapped_rows.append(
                    {"station_px": sp_px, "measured_mm": val_mm, "nominal_mm": matched_nom}
                )
            else:
                unexplained_px.append(sp_px)

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"NOMINALS {view.view_id} ({args.axis}: {len(snapped_rows)}/{len(raw_stations_px)})",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Привязка станций вида {view.view_id} ({args.axis}): согласовано {len(snapped_rows)} из {len(raw_stations_px)}.",
            data={
                "view_id": view.view_id,
                "axis": args.axis,
                "snapped": snapped_rows,
                "unexplained_px": unexplained_px,
                "px_per_mm": view.scale,
                "origin": "measured",
            },
            image_b64=ov_b64,
        )

    # Register all P3.1–P3.4 tools (sheet.overview replaces plain P2.3 stub with coordinate-framed version)
    for tdef in (
        CadToolDef(
            name="sheet.overview",
            description="Получить обзорное изображение подготовленного чертежа (≤2048 px) с координатной рамкой в пикселях.",
            args_model=_EmptyArgs,
            handler=_sheet_overview,
            cost_class="cheap",
        ),
        CadToolDef(
            name="sheet.zoom",
            description="Увеличить фрагмент чертежа по рамке [x0,y0,x1,y1] с координатной рамкой и опциональным поворотом.",
            args_model=_ZoomArgs,
            handler=_sheet_zoom,
            cost_class="cheap",
        ),
        CadToolDef(
            name="views.detect",
            description="Найти рамки видов, разрезов (по штриховке) и штампа на листе; роли — кандидаты для views.set.",
            args_model=_EmptyArgs,
            handler=_views_detect,
            cost_class="cheap",
        ),
        CadToolDef(
            name="views.set",
            description="Подтвердить или уточнить роль, ось, масштаб и рамку вида в ViewRegistry.",
            args_model=_SetViewArgs,
            handler=_views_set,
            cost_class="cheap",
        ),
        CadToolDef(
            name="labels.read",
            description="Прочитать размеры и обозначения на вырезе или виде через VLM с рассуждением и разбором parse_label.",
            args_model=_ReadLabelsArgs,
            handler=_labels_read,
            cost_class="vlm",
        ),
        CadToolDef(
            name="labels.list",
            description="Получить текущий реестр надписей LabelRegistry с фильтрацией по виду или типу.",
            args_model=_ListLabelsArgs,
            handler=_labels_list,
            cost_class="cheap",
        ),
        CadToolDef(
            name="labels.bind",
            description="Найти кандидаты размерной линии и выносных для надписи label_id с наложением на чертёж.",
            args_model=_BindLabelArgs,
            handler=_labels_bind,
            cost_class="cheap",
        ),
        CadToolDef(
            name="measure.scale",
            description="Определить масштаб вида (px/мм) по штампу и размерным линиям с визуальным наложением.",
            args_model=_MeasureScaleArgs,
            handler=_measure_scale,
            cost_class="cheap",
        ),
        CadToolDef(
            name="measure.distance",
            description="Измерить расстояние в пикселях (и мм при известном масштабе) между двумя точками листа с наложением.",
            args_model=_MeasureDistanceArgs,
            handler=_measure_distance,
            cost_class="cheap",
        ),
        CadToolDef(
            name="measure.revolve_profile",
            description="Измерить наружный и внутренний полупрофиль тела вращения на виде с наложением маски материала и оси.",
            args_model=_MeasureViewArgs,
            handler=_measure_revolve_profile,
            cost_class="cheap",
        ),
        CadToolDef(
            name="measure.contour",
            description="Измерить замкнутые контуры основной линии и отверстия на виде (для выдавливания/призмы) с наложением.",
            args_model=_MeasureViewArgs,
            handler=_measure_contour,
            cost_class="cheap",
        ),
        CadToolDef(
            name="measure.nominals",
            description="Привязать замеренные станции вида к цепочкам надписей вдоль выбранной оси с визуальным наложением.",
            args_model=_MeasureNominalsArgs,
            handler=_measure_nominals,
            cost_class="cheap",
        ),
    ):
        registry.register(tdef)
