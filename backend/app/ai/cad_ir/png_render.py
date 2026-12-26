"""Deterministic raster render of CAD IR geometry (preview + verification).

The same rasterizer serves the pipeline's PNG preview and the coverage
verifier — determinism is the point: what the user previews is exactly what
was scored. Text/dimension labels are drawn by the SVG/DXF renders; in the
raster they normally arrive through ``keep_raster`` (original text pixels are
excluded from re-stroking and copied through).
"""

from __future__ import annotations

from typing import Any

from app.ai.cad_ir.schema import (
    AnnotationEntity,
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    HatchRegion,
    Polyline,
    Segment,
    TextEntity,
)


def _draw_hatch_lines(canvas, boundary, holes, thin_px: int, spacing_px: int = 12) -> None:
    """ГОСТ 2.306 hatching: 45-degree lines clipped to the cut material.

    The preview drew only the region's OUTLINE, so a sectioned part looked
    exactly like an unsectioned one — the single most recognizable feature of
    a machine drawing was missing from the picture the user is shown.
    """
    import cv2
    import numpy as np

    mask = np.zeros(canvas.shape[:2], dtype=np.uint8)
    cv2.fillPoly(mask, [boundary], 255)
    for hole in holes:
        cv2.fillPoly(mask, [hole], 0)
    if not mask.any():
        return
    lines = np.zeros_like(mask)
    x0, y0, width, height = cv2.boundingRect(boundary)
    # y = x + c across the region: c runs from -(x0+width) to (y0+height).
    start = -(x0 + width)
    stop = y0 + height
    for offset in range(start, stop + spacing_px, spacing_px):
        cv2.line(lines, (x0, x0 + offset), (x0 + width, x0 + width + offset), 255, thin_px)
    canvas[(lines > 0) & (mask > 0)] = 0


# ГОСТ 2.303: штриховая (невидимый контур) — штрих 2…8 мм, промежуток 1…2 мм;
# штрихпунктирная (осевая) — штрих 5…30 мм, промежуток 3…5 мм с точкой.
# PNG рисовал обе сплошными: невидимые отверстия на виде пластины читались
# видимыми кромками (SVG и DXF штрихуют давно).
DASH_MM: dict[str, tuple[float, ...]] = {"hidden": (5.0, 1.5), "axis": (12.0, 3.0, 0.5, 3.0)}


def dash_runs(
    points: list[tuple[float, float]], line_class: str, px_per_mm: float
) -> list[list[tuple[float, float]]]:
    """Ломаная → куски, которые рисуются (штрихи и точки) для класса линии.

    Для сплошных классов — сама ломаная одним куском.
    """
    import math

    pattern = DASH_MM.get(line_class)
    if not pattern or len(points) < 2 or px_per_mm <= 0:
        return [points]
    lengths = [max(0.5, value * px_per_mm) for value in pattern]
    runs: list[list[tuple[float, float]]] = []
    index, left, drawing = 0, lengths[0], True
    current: list[tuple[float, float]] = [points[0]]
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        segment = math.hypot(x1 - x0, y1 - y0)
        position = 0.0
        while segment - position > left:
            position += left
            t = position / segment
            point = (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
            if drawing:
                current.append(point)
                runs.append(current)
            current = [point]
            drawing = not drawing
            index = (index + 1) % len(lengths)
            left = lengths[index]
        left -= segment - position
        if drawing:
            current.append((x1, y1))
        else:
            current = [(x1, y1)]
    if drawing and len(current) >= 2:
        runs.append(current)
    return runs


def arc_points(
    cx: float, cy: float, radius: float, start: float, end: float
) -> list[tuple[float, float]]:
    """Дуга (углы в градусах, как у cv2.ellipse) → ломаная для штриховки."""
    import math

    low, high = sorted((start, end))
    steps = max(8, int((high - low) / 3.0))
    return [
        (
            cx + radius * math.cos(math.radians(low + (high - low) * k / steps)),
            cy + radius * math.sin(math.radians(low + (high - low) * k / steps)),
        )
        for k in range(steps + 1)
    ]


def rasterize_entities(
    entities: list[Entity],
    width: int,
    height: int,
    thin_px: int = 1,
    thick_px: int = 2,
    px_per_mm: float | None = None,
):
    """Draw IR geometry onto a white uint8 canvas (0 = ink). Text and
    dimension labels are skipped — they are OCR/VLM artifacts, not stroke
    geometry (dimension leader lines ARE drawn).

    ``px_per_mm`` — масштаб листа для длин штрихов; без него — как у листа
    A4 по длинной стороне (длина штриха — оформление, не данные).
    """
    import cv2
    import numpy as np

    canvas = np.full((height, width), 255, dtype=np.uint8)
    scale = px_per_mm or max(width, height) / 297.0
    for entity in entities:
        t = thick_px if entity.width_class == "main" else thin_px
        if entity.line_class in DASH_MM and isinstance(entity, (Segment, Circle, Arc, Polyline)):
            if isinstance(entity, Segment):
                points = [(entity.p1.x, entity.p1.y), (entity.p2.x, entity.p2.y)]
            elif isinstance(entity, Circle):
                points = arc_points(entity.center.x, entity.center.y, entity.radius, 0.0, 360.0)
            elif isinstance(entity, Arc):
                points = arc_points(
                    entity.center.x,
                    entity.center.y,
                    entity.radius,
                    entity.start_angle,
                    entity.end_angle,
                )
            else:
                points = [(p.x, p.y) for p in entity.points]
                if entity.closed and points:
                    points.append(points[0])
            for run in dash_runs(points, entity.line_class, scale):
                arr = np.array([[int(round(x)), int(round(y))] for x, y in run], dtype=np.int32)
                cv2.polylines(canvas, [arr], False, 0, t, cv2.LINE_AA)
            continue
        if isinstance(entity, Segment):
            cv2.line(
                canvas,
                (int(round(entity.p1.x)), int(round(entity.p1.y))),
                (int(round(entity.p2.x)), int(round(entity.p2.y))),
                0,
                t,
                cv2.LINE_AA,
            )
        elif isinstance(entity, Circle):
            cv2.circle(
                canvas,
                (int(round(entity.center.x)), int(round(entity.center.y))),
                int(round(entity.radius)),
                0,
                t,
                cv2.LINE_AA,
            )
        elif isinstance(entity, Arc):
            cv2.ellipse(
                canvas,
                (int(round(entity.center.x)), int(round(entity.center.y))),
                (int(round(entity.radius)), int(round(entity.radius))),
                0.0,
                entity.start_angle,
                entity.end_angle,
                0,
                t,
                cv2.LINE_AA,
            )
        elif isinstance(entity, Polyline):
            arr = np.array(
                [[int(round(p.x)), int(round(p.y))] for p in entity.points], dtype=np.int32
            )
            cv2.polylines(canvas, [arr], entity.closed, 0, t, cv2.LINE_AA)
        elif isinstance(entity, HatchRegion):
            arr = np.array(
                [[int(round(p.x)), int(round(p.y))] for p in entity.boundary], dtype=np.int32
            )
            cv2.polylines(canvas, [arr], True, 0, t, cv2.LINE_AA)
            for hole in entity.holes:
                harr = np.array([[int(round(p.x)), int(round(p.y))] for p in hole], dtype=np.int32)
                cv2.polylines(canvas, [harr], True, 0, t, cv2.LINE_AA)
            _draw_hatch_lines(
                canvas,
                arr,
                [
                    np.array([[int(round(p.x)), int(round(p.y))] for p in hole], dtype=np.int32)
                    for hole in entity.holes
                ],
                thin_px,
            )
        elif isinstance(entity, DimensionEntity):
            if getattr(entity, "geometry_expanded", False):
                continue
            cv2.line(
                canvas,
                (int(round(entity.p1.x)), int(round(entity.p1.y))),
                (int(round(entity.p2.x)), int(round(entity.p2.y))),
                0,
                thin_px,
                cv2.LINE_AA,
            )
        elif isinstance(entity, (TextEntity, AnnotationEntity)):
            continue  # annotations/text are not stroke geometry
    return canvas


_TEXT_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)


def draw_text_entities(
    canvas,
    entities: list[Entity],
    *,
    scale: float | None = None,
) -> int:
    """Stamp TextEntity, DimensionEntity (arrows + labels), and AnnotationEntity
    labels onto a rasterized canvas. Returns how many labels were drawn.

    Deliberately absent from ``rasterize_entities``: that canvas is what the
    coverage verifier scores, and text there arrives as original pixels
    through ``keep_raster``, so drawing glyphs would double-count them. This
    is for the opposite direction — turning an IR back into a picture of a
    drawing, where a sheet with no lettering is not a drawing at all.

    OpenCV's Hershey fonts have no Cyrillic, so this goes through PIL with a
    real TrueType face; without one it draws nothing rather than mojibake.
    """
    import cv2
    import numpy as np

    from app.ai.cad_ir.annotations import annotation_text
    from app.ai.cad_ir.dim_render import dimension_arrows, dimension_label

    # First draw filled ГОСТ arrowheads for DimensionEntity + leaders for AnnotationEntity
    # (only when draw_text=True so coverage verification in rasterize_entities is unaffected).
    for entity in entities:
        if isinstance(entity, DimensionEntity):
            if getattr(entity, "geometry_expanded", False):
                continue
            for tri in dimension_arrows(entity, scale):
                pts = np.array([[int(round(x)), int(round(y))] for x, y in tri], dtype=np.int32)
                cv2.fillPoly(canvas, [pts], 0, cv2.LINE_AA)
        elif isinstance(entity, AnnotationEntity) and entity.leader is not None:
            cv2.line(
                canvas,
                (int(round(entity.position.x)), int(round(entity.position.y))),
                (int(round(entity.leader.x)), int(round(entity.leader.y))),
                0,
                1,
                cv2.LINE_AA,
            )

    label_items: list[tuple[float, float, str, float, float, str]] = []
    for entity in entities:
        if isinstance(entity, TextEntity) and (entity.text or "").strip():
            label_items.append(
                (
                    float(entity.position.x),
                    float(entity.position.y),
                    entity.text,
                    float(entity.height),
                    float(entity.rotation),
                    getattr(entity, "anchor", "start"),
                )
            )
        elif isinstance(entity, DimensionEntity):
            if getattr(entity, "geometry_expanded", False):
                continue
            lbl = dimension_label(entity)
            if lbl:
                mx = 0.5 * (entity.p1.x + entity.p2.x)
                my = 0.5 * (entity.p1.y + entity.p2.y)
                is_vert = abs(entity.p2.y - entity.p1.y) > abs(entity.p2.x - entity.p1.x)
                if is_vert:
                    label_items.append((mx - 4.0, my, lbl, 12.0, -90.0, "middle"))
                else:
                    label_items.append((mx, my - 4.0, lbl, 12.0, 0.0, "middle"))
        elif isinstance(entity, AnnotationEntity):
            lbl = entity.text or annotation_text(
                entity.kind, entity.value, entity.symbol, entity.datum_refs
            )
            if lbl:
                label_items.append(
                    (
                        float(entity.position.x),
                        float(entity.position.y),
                        lbl,
                        max(10.0, float(entity.height)),
                        0.0,
                        "start",
                    )
                )

    if not label_items:
        return 0
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return 0

    path = next((p for p in _TEXT_FONTS if __import__("os").path.exists(p)), None)
    if path is None:
        return 0

    image = Image.fromarray(canvas)
    draw = ImageDraw.Draw(image)
    drawn = 0
    for px, py, text, height, rotation, anchor in label_items:
        size = max(6, int(round(height)))
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            return drawn
        x, y = px, py - size
        middle = anchor == "middle"
        if abs(rotation) < 1.0:
            if middle:
                x -= draw.textlength(text, font=font) / 2.0
            draw.text((x, y), text, fill=0, font=font)
        else:
            box = draw.textbbox((0, 0), text, font=font)
            side = 2 * max(box[2] - box[0], box[3] - box[1]) + 8
            centre = side // 2
            tile = Image.new("L", (side, side), 255)
            ImageDraw.Draw(tile).text(
                (centre, centre), text, fill=0, font=font, anchor="ms" if middle else "ls"
            )
            tile = tile.rotate(-rotation, center=(centre, centre), fillcolor=255)
            image.paste(
                Image.eval(tile, lambda v: v),
                (int(round(px)) - centre, int(round(py)) - centre),
                Image.eval(tile, lambda v: 255 - v),
            )
        drawn += 1
    canvas[:, :] = np.asarray(image)
    return drawn


def render_ir_to_png(
    ir: CadIR,
    keep_raster: Any | None = None,
    thin_px: int = 1,
    thick_px: int = 2,
    draw_text: bool = False,
) -> bytes:
    """PNG preview: entities + passthrough raster regions.

    ``draw_text`` additionally stamps TextEntity labels — needed when the
    render has to stand in for a scanned sheet (benchmark ground truth),
    not when it is a preview of traced geometry.
    """
    import cv2
    import numpy as np

    from app.ai.cad_ir.dim_render import sync_associative_dimensions

    sync_associative_dimensions(ir)
    sheet_mm = max(ir.sheet.width_mm or 0.0, ir.sheet.height_mm or 0.0) if ir.sheet else 0.0
    canvas = rasterize_entities(
        ir.entities,
        ir.source.image_width,
        ir.source.image_height,
        thin_px,
        thick_px,
        px_per_mm=(max(ir.source.image_width, ir.source.image_height) / sheet_mm)
        if sheet_mm
        else None,
    )
    if draw_text:
        draw_text_entities(canvas, ir.entities, scale=ir.scale)
    if keep_raster is not None:
        canvas[np.asarray(keep_raster).astype(bool)] = 0
    ok, buf = cv2.imencode(".png", canvas)
    if not ok:
        raise RuntimeError("PNG encode failed")
    return buf.tobytes()
