"""Deterministic ESKD sheet frame, ГОСТ 2.104 title-block & table grid reconstruction.

Detects long horizontal/vertical frame and table grid lines on the raster,
identifies the bottom-right ГОСТ 2.104 title-block region (aspect ~185:55 = 3.36),
snaps orthogonal grid segments to exact mutual intersections (0 px drift), and
populates ``ir.sheet.title_block["region"]``.
"""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np

from app.ai.cad_ir.schema import CadIR, Point, Segment


def _cluster_coords(vals: list[float], tol: float = 4.0) -> list[float]:
    if not vals:
        return []
    ordered = sorted(vals)
    groups: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [round(sum(g) / len(g), 1) for g in groups]


def reconstruct_sheet_structure(ir: CadIR, cleaned_png: bytes) -> dict[str, Any]:
    """Detect ESKD frame / title-block / table grid lines and snap orthogonal grid corners."""
    arr = np.frombuffer(cleaned_png, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return {"frame_detected": False, "title_block_detected": False, "snapped_grid": 0}
    h, w = gray.shape[:2]
    ink = (gray < 205).astype(np.uint8)
    if not ink.any():
        return {"frame_detected": False, "title_block_detected": False, "snapped_grid": 0}

    min_h_len = max(60, int(0.18 * w))
    min_v_len = max(40, int(0.10 * h))
    h_mask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, min_h_len), np.uint8))
    v_mask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((min_v_len, 1), np.uint8))

    # Extract canonical horizontal y-coordinates and vertical x-coordinates of long grid lines.
    h_rows = np.where(h_mask.sum(axis=1) >= min_h_len)[0].tolist()
    v_cols = np.where(v_mask.sum(axis=0) >= min_v_len)[0].tolist()
    grid_ys = _cluster_coords([float(y) for y in h_rows], tol=5.0)
    grid_xs = _cluster_coords([float(x) for x in v_cols], tol=5.0)

    # Detect outer frame rectangle (near sheet margins).
    frame_box: tuple[float, float, float, float] | None = None
    if len(grid_xs) >= 2 and len(grid_ys) >= 2:
        fx0, fx1 = grid_xs[0], grid_xs[-1]
        fy0, fy1 = grid_ys[0], grid_ys[-1]
        if (fx1 - fx0) >= 0.72 * w and (fy1 - fy0) >= 0.72 * h:
            frame_box = (fx0, fy0, fx1, fy1)

    # Detect bottom-right ГОСТ 2.104 title block (aspect ~3.36, bottom-right quadrant).
    tb_region: dict[str, float] | None = None
    right_x = frame_box[2] if frame_box else (grid_xs[-1] if grid_xs else float(w))
    bot_y = frame_box[3] if frame_box else (grid_ys[-1] if grid_ys else float(h))
    best_tb: tuple[float, dict[str, float]] | None = None
    for x0 in grid_xs:
        bw = right_x - x0
        if not (0.18 * w <= bw <= 0.65 * w):
            continue
        for y0 in grid_ys:
            bh = bot_y - y0
            if not (0.06 * h <= bh <= 0.35 * h):
                continue
            aspect = bw / max(1.0, bh)
            if 2.4 <= aspect <= 4.4:
                err = abs(aspect - (185.0 / 55.0))
                cand = {
                    "x0": round(x0, 1),
                    "y0": round(y0, 1),
                    "x1": round(right_x, 1),
                    "y1": round(bot_y, 1),
                }
                if best_tb is None or err < best_tb[0]:
                    best_tb = (err, cand)
    if best_tb is not None:
        tb_region = best_tb[1]
        tb_dict = dict(ir.sheet.title_block or {})
        tb_dict["region"] = tb_region
        ir.sheet.title_block = tb_dict

    # Snap existing near-orthogonal long segments onto exact detected grid coordinates (0 px drift).
    snapped_grid = 0
    snap_tol = 4.5
    for ent in ir.entities:
        if not isinstance(ent, Segment):
            continue
        dx = abs(ent.p2.x - ent.p1.x)
        dy = abs(ent.p2.y - ent.p1.y)
        length = math.hypot(dx, dy)
        if length < 30.0:
            continue
        if dy <= 2.5 and grid_ys:
            mid_y = 0.5 * (ent.p1.y + ent.p2.y)
            near_y = min(grid_ys, key=lambda y: abs(y - mid_y))
            if abs(near_y - mid_y) <= snap_tol:
                nx1 = min(grid_xs, key=lambda x: abs(x - ent.p1.x)) if grid_xs else ent.p1.x
                nx2 = min(grid_xs, key=lambda x: abs(x - ent.p2.x)) if grid_xs else ent.p2.x
                p1x = nx1 if abs(nx1 - ent.p1.x) <= snap_tol else ent.p1.x
                p2x = nx2 if abs(nx2 - ent.p2.x) <= snap_tol else ent.p2.x
                ent.p1 = Point(x=round(p1x, 1), y=round(near_y, 1))
                ent.p2 = Point(x=round(p2x, 1), y=round(near_y, 1))
                snapped_grid += 1
        elif dx <= 2.5 and grid_xs:
            mid_x = 0.5 * (ent.p1.x + ent.p2.x)
            near_x = min(grid_xs, key=lambda x: abs(x - mid_x))
            if abs(near_x - mid_x) <= snap_tol:
                ny1 = min(grid_ys, key=lambda y: abs(y - ent.p1.y)) if grid_ys else ent.p1.y
                ny2 = min(grid_ys, key=lambda y: abs(y - ent.p2.y)) if grid_ys else ent.p2.y
                p1y = ny1 if abs(ny1 - ent.p1.y) <= snap_tol else ent.p1.y
                p2y = ny2 if abs(ny2 - ent.p2.y) <= snap_tol else ent.p2.y
                ent.p1 = Point(x=round(near_x, 1), y=round(p1y, 1))
                ent.p2 = Point(x=round(near_x, 1), y=round(p2y, 1))
                snapped_grid += 1

    return {
        "frame_detected": frame_box is not None,
        "title_block_detected": tb_region is not None,
        "snapped_grid": snapped_grid,
    }


__all__ = ["reconstruct_sheet_structure"]
