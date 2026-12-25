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


def _rebind_labels_to_views(ws: CadAgentWorkspace) -> None:
    for entry in ws.label_registry:
        bbox = entry.get("bbox_px")
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        cx = 0.5 * (float(bbox[0]) + float(bbox[2]))
        cy = 0.5 * (float(bbox[1]) + float(bbox[3]))
        best_vid: str | None = None
        best_area = float("inf")
        for v in ws.view_registry:
            if v.role in ("title_block", "notes", "ignore"):
                continue
            vx0, vy0, vx1, vy1 = v.bbox_px
            if vx0 <= cx <= vx1 and vy0 <= cy <= vy1:
                area = max(1.0, (vx1 - vx0) * (vy1 - vy0))
                if area < best_area:
                    best_area = area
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
        return ToolEnvelope(
            ok=True,
            summary=f"Вырез [{x0},{y0},{x1},{y1}] (scale={args.scale:g}, rotate={args.rotate}°) готов.",
            data={"bbox_px": [x0, y0, x1, y1], "scale": args.scale, "rotate": args.rotate},
            image_b64=b64,
        )

    # --- P3.2: views.detect & views.set ---
    async def _views_detect(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_views.pipeline import _line_px
        from app.ai.cad_views.section_material import hatch_strokes, ink_mask, symmetry_axis
        from app.ai.cad_views.sheet_reading import propose_regions

        loaded = _load_sheet_images(ws)
        if loaded is None:
            return ToolEnvelope(
                ok=False,
                summary="Подготовленное изображение листа отсутствует.",
                warnings=["missing_prepared_png"],
            )
        pil_rgb, gray = loaded
        h, w = gray.shape[:2]
        boxes = propose_regions(gray)
        if not boxes:
            boxes = [(0, 0, w, h)]

        existing = list(ws.view_registry)
        candidates: list[ViewEntry] = []
        geom_indices: list[tuple[int, int]] = []

        for idx, (x0, y0, x1, y1) in enumerate(boxes, start=1):
            crop = gray[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            line = _line_px(crop)
            ink = ink_mask(crop, line)
            ink_sum = max(1.0, float(ink.sum()))
            h_strokes = hatch_strokes(ink, line)
            hatch_share = float(h_strokes.sum()) / ink_sum
            has_hatch = hatch_share >= 0.08
            sym_y = int(y0 + symmetry_axis(ink))

            # Bottom-right title block candidate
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
            # Preserve prior model-confirmed role/axis/scale if matching box exists
            for prev in existing:
                if _box_iou(prev.bbox_px, entry.bbox_px) >= 0.7:
                    entry.role = prev.role
                    entry.axis = prev.axis
                    entry.scale = prev.scale
                    entry.projection_of = prev.projection_of
                    break
            candidates.append(entry)
            if entry.role not in ("title_block", "notes", "ignore"):
                geom_indices.append((len(candidates) - 1, (x1 - x0) * (y1 - y0)))

        # Mark largest unconfirmed non-section geometry view as front candidate
        if geom_indices and not any(c.role == "front" for c in candidates):
            largest_idx = max(geom_indices, key=lambda t: t[1])[0]
            if candidates[largest_idx].role == "view":
                candidates[largest_idx].role = "front"

        ws.view_registry = candidates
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
            except Exception:  # noqa: BLE001
                pass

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
        from app.ai.cad_views.dimension_lines import axial_spans
        from app.ai.cad_views.pipeline import _line_px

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
        lb = entry.get("bbox_px") or [0, 0, w, h]
        lcx = 0.5 * (float(lb[0]) + float(lb[2]))
        lcy = 0.5 * (float(lb[1]) + float(lb[3]))

        view = _find_view(ws, entry.get("view_id"))
        if view is not None:
            vx0, vy0, vx1, vy1 = (int(round(v)) for v in view.bbox_px)
        else:
            vx0, vy0, vx1, vy1 = 0, 0, w, h
        vx0, vy0 = max(0, vx0), max(0, vy0)
        vx1, vy1 = min(w, vx1), min(h, vy1)

        line = _line_px(gray[vy0:vy1, vx0:vx1]) if (vx1 > vx0 and vy1 > vy0) else 3.0
        axis_y = 0.5 * (vy0 + vy1)
        reach_y = max(40.0, 0.65 * (vy1 - vy0))
        h_spans = axial_spans(
            gray,
            float(vx0),
            float(vx1),
            axis_y,
            lambda _x: 0.25 * (vy1 - vy0),
            line,
            reach_y,
        )
        # Transpose for vertical dimension lines
        gray_t = np.ascontiguousarray(gray.T)
        axis_x = 0.5 * (vx0 + vx1)
        reach_x = max(40.0, 0.65 * (vx1 - vx0))
        v_spans = axial_spans(
            gray_t,
            float(vy0),
            float(vy1),
            axis_x,
            lambda _y: 0.25 * (vx1 - vx0),
            line,
            reach_x,
        )

        val_mm = (entry.get("parsed") or {}).get("value")
        candidates: list[dict[str, Any]] = []
        for sp in h_spans:
            dx = 0.0 if sp.a <= lcx <= sp.b else min(abs(lcx - sp.a), abs(lcx - sp.b))
            dist = math.hypot(dx, lcy - sp.row)
            candidates.append(
                {
                    "orientation": "horizontal",
                    "span_px": [round(sp.a, 1), round(sp.b, 1)],
                    "line_coord_px": round(sp.row, 1),
                    "length_px": round(sp.length, 1),
                    "distance_to_label_px": round(dist, 1),
                    "implied_px_per_mm": round(sp.length / float(val_mm), 4)
                    if isinstance(val_mm, (int, float)) and val_mm > 0
                    else None,
                }
            )
        for sp in v_spans:
            dy = 0.0 if sp.a <= lcy <= sp.b else min(abs(lcy - sp.a), abs(lcy - sp.b))
            dist = math.hypot(lcx - sp.row, dy)
            candidates.append(
                {
                    "orientation": "vertical",
                    "span_px": [round(sp.a, 1), round(sp.b, 1)],
                    "line_coord_px": round(sp.row, 1),
                    "length_px": round(sp.length, 1),
                    "distance_to_label_px": round(dist, 1),
                    "implied_px_per_mm": round(sp.length / float(val_mm), 4)
                    if isinstance(val_mm, (int, float)) and val_mm > 0
                    else None,
                }
            )
        candidates.sort(key=lambda c: c["distance_to_label_px"])
        top = candidates[:5]

        # Overlay label box (green) + candidate dimension spans (blue/orange)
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
            data={"label": entry, "candidates": top, "origin": "measured"},
            image_b64=ov_b64,
        )

    # --- P3.4: measure.scale, measure.distance, measure.revolve_profile, measure.contour, measure.nominals ---
    async def _measure_scale(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_views.dimension_lines import axial_spans, match_spans, scale_from_spans
        from app.ai.cad_views.extrude_body import fit_plan_scale, outlines
        from app.ai.cad_views.pipeline import _line_px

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

        view = _find_view(ws, args.view_id)
        crop_box = _clamp_bbox(view.bbox_px, w, h) if view is not None else (0, 0, w, h)
        if crop_box is None:
            crop_box = (0, 0, w, h)
        vx0, vy0, vx1, vy1 = crop_box
        line = _line_px(gray[vy0:vy1, vx0:vx1])

        linear_labels = _numeric_labels_for_view(
            ws, view.view_id if view else None, kind_filter={"linear", "diameter", "radius"}
        )
        if not linear_labels:
            linear_labels = _numeric_labels_for_view(ws, None)

        px_per_mm: float | None = None
        method_used = "stamp_only"
        supporting: list[dict[str, Any]] = []

        spans = axial_spans(
            gray,
            float(vx0),
            float(vx1),
            0.5 * (vy0 + vy1),
            lambda _x: 0.25 * (vy1 - vy0),
            line,
            max(40.0, 0.65 * (vy1 - vy0)),
        )
        if spans and linear_labels:
            try:
                sc = scale_from_spans(spans, linear_labels)
                if isinstance(sc, (int, float)) and sc > 0:
                    px_per_mm = float(sc)
                    method_used = "axial_spans"
                    matched = match_spans(spans, linear_labels, px_per_mm)
                    for sp, val in matched[:6]:
                        supporting.append(
                            {
                                "span_px": [round(sp.a, 1), round(sp.b, 1)],
                                "row_px": round(sp.row, 1),
                                "value_mm": float(val),
                            }
                        )
            except Exception:  # noqa: BLE001
                pass

        if px_per_mm is None and linear_labels:
            try:
                found_outlines = outlines(gray, [crop_box])
                if found_outlines:
                    sc_plan = fit_plan_scale(found_outlines[0], linear_labels)
                    if isinstance(sc_plan, (int, float)) and sc_plan > 0:
                        px_per_mm = float(sc_plan)
                        method_used = "plan_outline"
            except Exception:  # noqa: BLE001
                pass

        if px_per_mm is None and view is not None and view.scale:
            px_per_mm = float(view.scale)
            method_used = "cached_view_scale"

        if px_per_mm is not None and view is not None:
            view.scale = round(px_per_mm, 5)

        stamp_scale = ws.seed_passport.get("scale")
        stamp_ratio = _parse_stamp_scale(stamp_scale)

        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        for sup in supporting:
            a, b = sup["span_px"]
            r = sup["row_px"]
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
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Масштаб вида {view.view_id if view else 'sheet'}: "
                + (
                    f"{px_per_mm:.4f} px/мм ({method_used})"
                    if px_per_mm
                    else "не определён по надписям"
                )
                + (f", штамп {stamp_scale}" if stamp_scale else "")
            ),
            data={
                "view_id": view.view_id if view else None,
                "stamp_scale": stamp_scale,
                "stamp_ratio": stamp_ratio,
                "px_per_mm": round(px_per_mm, 5) if px_per_mm else None,
                "mm_per_px": round(1.0 / px_per_mm, 5) if px_per_mm else None,
                "method": method_used,
                "supporting_spans": supporting,
                "origin": "measured",
            },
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
        pil_rgb, _gray = loaded
        w, h = pil_rgb.size
        x1, y1 = float(args.p1_px[0]), float(args.p1_px[1])
        x2, y2 = float(args.p2_px[0]), float(args.p2_px[1])
        dx, dy = x2 - x1, y2 - y1
        dist_px = math.hypot(dx, dy)

        view = _find_view(ws, args.view_id)
        if view is None:
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            for v in ws.view_registry:
                if v.bbox_px[0] <= mx <= v.bbox_px[2] and v.bbox_px[1] <= my <= v.bbox_px[3]:
                    view = v
                    break
        px_per_mm = view.scale if (view is not None and view.scale and view.scale > 0) else None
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
                f" ({dist_mm:.2f} мм по масштабу {view.view_id})"
                if dist_mm is not None
                else " (масштаб вида не задан)."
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
                "px_per_mm": px_per_mm,
                "origin": "measured",
            },
            image_b64=ov_b64,
        )

    async def _measure_revolve_profile(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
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

        px_per_mm = view.scale if (view.scale and view.scale > 0) else None
        outer_steps: list[dict[str, Any]] = []
        inner_steps: list[dict[str, Any]] = []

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

            for xa, xb, r_px in plateaus(prof.outer, 2.0 * line):
                item: dict[str, Any] = {
                    "x0_px": round(vx0 + xa, 1),
                    "x1_px": round(vx0 + xb, 1),
                    "length_px": round(xb - xa, 1),
                    "radius_px": round(r_px, 1),
                    "diameter_px": round(2.0 * r_px, 1),
                }
                if px_per_mm:
                    item["length_mm"] = round((xb - xa) / px_per_mm, 2)
                    item["diameter_mm"] = round((2.0 * r_px) / px_per_mm, 2)
                outer_steps.append(item)
            for xa, xb, r_px in plateaus(prof.inner, 2.0 * line):
                item = {
                    "x0_px": round(vx0 + xa, 1),
                    "x1_px": round(vx0 + xb, 1),
                    "length_px": round(xb - xa, 1),
                    "radius_px": round(r_px, 1),
                    "diameter_px": round(2.0 * r_px, 1),
                }
                if px_per_mm:
                    item["length_mm"] = round((xb - xa) / px_per_mm, 2)
                    item["diameter_mm"] = round((2.0 * r_px) / px_per_mm, 2)
                inner_steps.append(item)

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
                f"наружных ступеней {len(outer_steps)}, внутренних {len(inner_steps)}. "
                "Проверь по наложению, не захвачены ли размерные линии."
            ),
            data={
                "view_id": view.view_id,
                "source_mode": source_mode,
                "axis_y_px": round(vy0 + float(axis_y), 1),
                "outer_plateaus": outer_steps,
                "inner_plateaus": inner_steps,
                "px_per_mm": px_per_mm,
                "origin": "measured",
            },
            image_b64=ov_b64,
        )

    async def _measure_contour(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_views.extrude_body import outlines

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

        found = outlines(gray, [crop_box])
        px_per_mm = view.scale if (view.scale and view.scale > 0) else None

        overlay = pil_rgb.crop(crop_box).copy()
        draw = ImageDraw.Draw(overlay)
        contours_out: list[dict[str, Any]] = []

        for ol in found[:6]:
            pts = [(float(px), float(py)) for px, py in ol.points]
            if len(pts) >= 2:
                local_pts = [(px - vx0, py - vy0) for px, py in pts] + [
                    (pts[0][0] - vx0, pts[0][1] - vy0)
                ]
                draw.line(local_pts, fill=(20, 175, 50), width=3)
            holes_out: list[dict[str, Any]] = []
            for cx, cy, r in ol.holes[:24]:
                draw.ellipse(
                    [cx - r - vx0, cy - r - vy0, cx + r - vx0, cy + r - vy0],
                    outline=(200, 30, 180),
                    width=2,
                )
                h_item: dict[str, Any] = {
                    "cx_px": round(float(cx), 1),
                    "cy_px": round(float(cy), 1),
                    "diameter_px": round(2.0 * float(r), 1),
                }
                if px_per_mm:
                    h_item["diameter_mm"] = round((2.0 * float(r)) / px_per_mm, 2)
                holes_out.append(h_item)

            bx, by, bw, bh = ol.box
            c_item: dict[str, Any] = {
                "bbox_px": [bx, by, bx + bw, by + bh],
                "width_px": bw,
                "height_px": bh,
                "vertex_count": len(pts),
                "points_px": [[round(px, 1), round(py, 1)] for px, py in pts[:40]],
                "holes": holes_out,
            }
            if px_per_mm:
                c_item["width_mm"] = round(bw / px_per_mm, 2)
                c_item["height_mm"] = round(bh / px_per_mm, 2)
            contours_out.append(c_item)

        _raw_ov, ov_b64 = render_coordinate_frame_png(
            overlay,
            sheet_bbox=crop_box,
            max_side=1024,
            title=f"CONTOUR {view.view_id} ({len(contours_out)} outlines)",
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Найдено замкнутых контуров на виде {view.view_id}: {len(contours_out)}.",
            data={
                "view_id": view.view_id,
                "contours": contours_out,
                "px_per_mm": px_per_mm,
                "origin": "measured",
            },
            image_b64=ov_b64,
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
        px_per_mm = view.scale if (view.scale and view.scale > 0) else 1.0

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
