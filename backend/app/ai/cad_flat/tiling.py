"""Adaptive overlapping tiling and CadIR stitching for dense/large sheets."""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Circle,
    Entity,
    HatchRegion,
    Point,
    Polyline,
    Segment,
    SourceInfo,
    TextEntity,
)


@dataclass(frozen=True)
class TileBox:
    row: int
    col: int
    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0


def should_use_tiling(decoded_gray: np.ndarray) -> bool:
    """Detect large/dense sheets (e.g. P&ID / GRS schemes with >150 small labels)
    where a single 2048px Unlimited-SVG pass overflows its 30k token budget."""
    h, w = decoded_gray.shape[:2]
    max_dim = max(h, w)
    if max_dim < 1500:
        return False
    ink = (decoded_gray < 210).astype(np.uint8)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    # Count distinct small-to-medium ink components (labels, symbols, fittings)
    meaningful = 0
    for lbl in range(1, num_labels):
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if 8 <= area <= 4000:
            meaningful += 1
    if max_dim >= 2200:
        return meaningful >= 220
    return meaningful >= 260


def compute_tile_grid(w: int, h: int, *, overlap_frac: float = 0.08) -> list[TileBox]:
    """Split (w, h) into 2x2 or 3x2 overlapping tiles."""
    cols = 3 if (w >= 2600 and w / max(1, h) >= 1.35) else 2
    rows = 3 if (h >= 2600 and h / max(1, w) >= 1.35) else 2

    base_w = w / cols
    base_h = h / rows
    ov_x = int(round(base_w * overlap_frac))
    ov_y = int(round(base_h * overlap_frac))

    tiles: list[TileBox] = []
    for r in range(rows):
        for c in range(cols):
            x0 = max(0, int(round(c * base_w)) - (ov_x if c > 0 else 0))
            x1 = min(w, int(round((c + 1) * base_w)) + (ov_x if c < cols - 1 else 0))
            y0 = max(0, int(round(r * base_h)) - (ov_y if r > 0 else 0))
            y1 = min(h, int(round((r + 1) * base_h)) + (ov_y if r < rows - 1 else 0))
            tiles.append(TileBox(row=r, col=c, x0=x0, y0=y0, x1=x1, y1=y1))
    return tiles


def _shift_point(pt: Point, dx: float, dy: float) -> Point:
    return Point(x=round(pt.x + dx, 2), y=round(pt.y + dy, 2))


def _shift_entity(entity: Entity, dx: float, dy: float) -> Entity:
    if isinstance(entity, Segment):
        return entity.model_copy(
            update={
                "p1": _shift_point(entity.p1, dx, dy),
                "p2": _shift_point(entity.p2, dx, dy),
            }
        )
    if isinstance(entity, Polyline):
        return entity.model_copy(
            update={"points": [_shift_point(p, dx, dy) for p in entity.points]}
        )
    if isinstance(entity, Circle):
        return entity.model_copy(update={"center": _shift_point(entity.center, dx, dy)})
    if isinstance(entity, Arc):
        return entity.model_copy(update={"center": _shift_point(entity.center, dx, dy)})
    if isinstance(entity, TextEntity):
        return entity.model_copy(update={"position": _shift_point(entity.position, dx, dy)})
    if isinstance(entity, HatchRegion):
        return entity.model_copy(
            update={
                "boundary": [_shift_point(p, dx, dy) for p in entity.boundary],
                "holes": [[_shift_point(p, dx, dy) for p in hole] for hole in entity.holes],
            }
        )
    return entity


def _entity_anchor(entity: Entity) -> tuple[float, float]:
    if isinstance(entity, Segment):
        return (0.5 * (entity.p1.x + entity.p2.x), 0.5 * (entity.p1.y + entity.p2.y))
    if isinstance(entity, Polyline):
        xs = [p.x for p in entity.points]
        ys = [p.y for p in entity.points]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    if isinstance(entity, (Circle, Arc)):
        return (entity.center.x, entity.center.y)
    if isinstance(entity, TextEntity):
        return (entity.position.x, entity.position.y)
    if isinstance(entity, HatchRegion):
        xs = [p.x for p in entity.boundary]
        ys = [p.y for p in entity.boundary]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    return (0.0, 0.0)


def _is_duplicate(candidate: Entity, existing: list[Entity]) -> bool:
    cx, cy = _entity_anchor(candidate)
    if isinstance(candidate, TextEntity):
        cw = max(12.0, len(candidate.text) * candidate.height * 0.55)
        ch = max(10.0, candidate.height)
        for other in existing:
            if not isinstance(other, TextEntity):
                continue
            ox, oy = other.position.x, other.position.y
            if math.hypot(cx - ox, cy - oy) <= 18.0:
                return True
            # Also catch overlapping long text lines split across a tile seam
            if abs(cy - oy) <= max(ch, other.height) * 0.65:
                ow = max(12.0, len(other.text) * other.height * 0.55)
                x_overlap = min(cx + cw, ox + ow) - max(cx, ox)
                if x_overlap > min(cw, ow) * 0.35:
                    return True
        return False

    if isinstance(candidate, Segment):
        c_len = math.hypot(candidate.p2.x - candidate.p1.x, candidate.p2.y - candidate.p1.y)
        for other in existing:
            if not isinstance(other, Segment):
                continue
            ox, oy = _entity_anchor(other)
            if math.hypot(cx - ox, cy - oy) > 10.0:
                continue
            o_len = math.hypot(other.p2.x - other.p1.x, other.p2.y - other.p1.y)
            if abs(c_len - o_len) <= max(10.0, 0.2 * max(c_len, o_len)):
                return True
        return False

    if isinstance(candidate, Circle):
        for other in existing:
            if not isinstance(other, Circle):
                continue
            if math.hypot(cx - other.center.x, cy - other.center.y) <= 10.0 and abs(
                candidate.radius - other.radius
            ) <= max(6.0, 0.2 * other.radius):
                return True
        return False

    if isinstance(candidate, Polyline):
        for other in existing:
            if not isinstance(other, Polyline):
                continue
            if abs(len(candidate.points) - len(other.points)) > 2:
                continue
            ox, oy = _entity_anchor(other)
            if math.hypot(cx - ox, cy - oy) <= 10.0:
                return True
        return False

    return False


def merge_tile_irs(
    tile_results: list[tuple[TileBox, CadIR]],
    *,
    image_width: int,
    image_height: int,
    generation_id: str | None = None,
    source_kind: str = "scan",
) -> CadIR:
    """Shift tile CadIRs into full-sheet pixel space and deduplicate overlap zones."""
    merged: list[Entity] = []
    seen_ids: set[str] = set()

    for tile, tile_ir in tile_results:
        for ent in tile_ir.entities:
            shifted = _shift_entity(ent, float(tile.x0), float(tile.y0))
            if _is_duplicate(shifted, merged):
                continue
            if shifted.id in seen_ids:
                from app.ai.cad_ir.schema import new_entity_id

                shifted = shifted.model_copy(update={"id": new_entity_id()})
            seen_ids.add(shifted.id)
            merged.append(shifted)

    return CadIR(
        source=SourceInfo(
            generation_id=generation_id,
            image_width=image_width,
            image_height=image_height,
            kind=source_kind
            if source_kind in ("scan", "photo", "blank", "spec", "import")
            else "scan",
        ),
        entities=merged,
        digitization_status="review_required",
        recognizer_used="unlimited_svg_tiled",
    )
