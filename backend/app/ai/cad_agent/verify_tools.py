"""Deterministic geometric verification tools (P4.3, P4.4) for the CAD digitization agent.

All verification functions operate purely on compiled B-Rep artifacts and the prepared
drawing sheet — never trusting model self-certification. Both tool handlers and the
final deterministic arbiter call the same underlying ``run_verify_*`` coroutines.
"""

from __future__ import annotations

import io
import math
from typing import Any

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

from app.ai.cad_agent.build_tools import ensure_runtime_build
from app.ai.cad_agent.perception import render_coordinate_frame_png
from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

# Standard engineering material densities (g/cm³)
_MATERIAL_DENSITIES: tuple[tuple[tuple[str, ...], float, str], ...] = (
    (("титан", "вт1", "вт6", "ti", "titanium"), 4.50, "титан"),
    (("алюмин", "д16", "амг", "амц", "ак", "al", "alum", "6061", "7075"), 2.70, "алюминий"),
    (("чугун", "сч", "вч", "кч", "cast iron"), 7.20, "чугун"),
    (("латун", "л63", "лс59", "brass"), 8.50, "латунь"),
    (("бронз", "браж", "броцс", "bronze"), 8.80, "бронза"),
    (("мед", "м1", "м2", "copper"), 8.96, "медь"),
    (("нерж", "12х18н10т", "08х18н10", "aisi 304", "aisi 316", "stainless"), 7.90, "нерж. сталь"),
    (("капролон", "полиамид", "фторопласт", "abs", "pla", "nylon", "plastic"), 1.15, "полимер"),
    (("сталь", "ст3", "ст20", "ст45", "40х", "09г2с", "steel", "s235", "s355"), 7.85, "сталь"),
)


def resolve_material_density(material: str | None) -> tuple[float, str, bool]:
    """Return ``(density_g_cm3, matched_name, guessed)``."""
    raw = (material or "").strip().lower()
    if raw:
        for tokens, dens, label in _MATERIAL_DENSITIES:
            if any(tok in raw for tok in tokens):
                return dens, label, False
    return 7.85, "сталь (по умолчанию)", True


def _update_deterministic_score(ws: CadAgentWorkspace, rec: BuildRecord) -> float:
    """Recompute deterministic score for ``rec`` from stored verification metrics."""
    from app.ai.cad_agent.arbiter import _NON_GEOM_VIEW_ROLES

    ks = rec.kernel_summary or {}
    if not rec.ok or int(ks.get("solid_count") or 0) != 1:
        rec.deterministic_score = 0.0
        return 0.0

    score = 0.15
    lv = ks.get("label_verification")
    if isinstance(lv, dict):
        if int(lv.get("measurable_total") or 0) > 0:
            score += 0.35 * float(lv.get("label_share") or 0.0)
        elif int(lv.get("labels_value_found_total") or 0) > 0:
            score += 0.35 * float(lv.get("labels_value_found_share") or 0.0)

    reproj_map = ks.get("reprojection_by_view")
    if isinstance(reproj_map, dict) and reproj_map:
        req_vids = [v.view_id for v in ws.view_registry if v.role not in _NON_GEOM_VIEW_ROLES]
        all_vids = list(dict.fromkeys([*req_vids, *reproj_map.keys()]))
        if all_vids:
            total_f1 = 0.0
            for vid in all_vids:
                v = reproj_map.get(vid)
                if not isinstance(v, dict) or not v.get("ok") or v.get("scale_verified") is False:
                    continue
                v_f1 = float(v.get("f1") or 0.0)
                if v.get("extent_ok") is False or float(v.get("extent_rel_error") or 0.0) > 0.045:
                    v_f1 *= 0.5
                total_f1 += v_f1
            score += 0.45 * (total_f1 / len(all_vids))

    env = ks.get("envelope_verification")
    if isinstance(env, dict) and env.get("ok"):
        if "critical_discrepancies" in env:
            has_crit = bool(env.get("critical_discrepancies"))
        else:
            has_crit = any(
                "критично" in str(x).lower() or "внимание" not in str(x).lower()
                for x in (env.get("hard_discrepancies") or [])
            )
        if not has_crit:
            score += 0.05

    rec.deterministic_score = round(min(1.0, max(0.0, score)), 4)
    prev_best = ws.best_so_far
    if prev_best is None or rec.deterministic_score >= prev_best.deterministic_score:
        ws.best_build_id = rec.build_id
    return rec.deterministic_score


# ---------------------------------------------------------------------------
# P4.3: Universal B-Rep reprojection onto drawing view
# ---------------------------------------------------------------------------


def _primitive_points(prim: dict[str, Any], *, arc_samples: int = 24) -> list[tuple[float, float]]:
    ptype = prim.get("type")
    if ptype in ("line", "polyline"):
        pts = prim.get("points") or []
        return [(float(p[0]), float(p[1])) for p in pts if len(p) >= 2]
    if ptype == "circle":
        c = prim.get("center") or (0.0, 0.0)
        r = float(prim.get("radius") or 0.0)
        if r <= 0:
            return []
        cx, cy = float(c[0]), float(c[1])
        return [
            (
                cx + r * math.cos(2.0 * math.pi * i / arc_samples),
                cy + r * math.sin(2.0 * math.pi * i / arc_samples),
            )
            for i in range(arc_samples + 1)
        ]
    if ptype == "arc":
        c = prim.get("center") or (0.0, 0.0)
        r = float(prim.get("radius") or 0.0)
        pts = prim.get("points") or []
        mid = prim.get("mid")
        if r <= 0 or len(pts) < 2:
            return []
        cx, cy = float(c[0]), float(c[1])
        a0 = math.atan2(float(pts[0][1]) - cy, float(pts[0][0]) - cx)
        a1 = math.atan2(float(pts[-1][1]) - cy, float(pts[-1][0]) - cx)
        # Choose arc direction passing through ``mid``
        ccw = (a1 - a0) % (2.0 * math.pi)
        cw = -((a0 - a1) % (2.0 * math.pi))
        sweep = ccw
        if mid and len(mid) >= 2:
            am = math.atan2(float(mid[1]) - cy, float(mid[0]) - cx)
            d_mid_ccw = (am - a0) % (2.0 * math.pi)
            if d_mid_ccw > ccw + 1e-3:
                sweep = cw
        return [
            (
                cx + r * math.cos(a0 + sweep * i / arc_samples),
                cy + r * math.sin(a0 + sweep * i / arc_samples),
            )
            for i in range(arc_samples + 1)
        ]
    return []


def _transform_primitives(
    prims: list[dict[str, Any]],
    *,
    rot90: int = 0,
    flip_v: bool = False,
) -> tuple[list[list[tuple[float, float]]], tuple[float, float, float, float]]:
    polylines: list[list[tuple[float, float]]] = []
    xs: list[float] = []
    ys: list[float] = []
    for prim in prims:
        pts = _primitive_points(prim)
        if len(pts) < 2:
            continue
        tpts: list[tuple[float, float]] = []
        for u, v in pts:
            if flip_v:
                v = -v
            if rot90 == 1:
                u, v = -v, u
            elif rot90 == 2:
                u, v = -u, -v
            elif rot90 == 3:
                u, v = v, -u
            tpts.append((u, v))
            xs.append(u)
            ys.append(v)
        polylines.append(tpts)
    if not xs:
        return [], (0.0, 0.0, 0.0, 0.0)
    return polylines, (min(xs), min(ys), max(xs), max(ys))


def _rasterize_polylines(
    shape: tuple[int, int],
    polylines: list[list[tuple[float, float]]],
    *,
    origin_uv: tuple[float, float],
    origin_xy: tuple[float, float],
    px_per_mm: float,
    thickness: int,
    px_per_mm_v: float | None = None,
) -> Any:
    import cv2
    import numpy as np

    h, w = shape
    mask = np.zeros((h, w), dtype=np.uint8)
    u0, v0 = origin_uv
    x0, y0 = origin_xy
    sx = float(px_per_mm)
    sy = float(px_per_mm_v if px_per_mm_v is not None else px_per_mm)
    for poly in polylines:
        arr = np.array(
            [
                [
                    int(round(x0 + (u - u0) * sx)),
                    int(round(y0 + (v - v0) * sy)),
                ]
                for u, v in poly
            ],
            dtype=np.int32,
        )
        if len(arr) >= 2:
            cv2.polylines(mask, [arr], isClosed=False, color=1, thickness=thickness)
    return mask


def _pick_target_view(ws: CadAgentWorkspace, view_id: str | None) -> ViewEntry:
    if view_id:
        for v in ws.view_registry:
            if v.view_id == view_id:
                return v
    preferred_roles = ("front", "main", "section_full", "section_half", "top", "left", "right")
    for role in preferred_roles:
        for v in ws.view_registry:
            if v.role == role:
                return v
    if ws.view_registry:
        return ws.view_registry[0]
    return ViewEntry(
        view_id="sheet_full",
        bbox_px=[0.0, 0.0, float(ws.sheet_width_px or 1000), float(ws.sheet_height_px or 1000)],
        role="front",
    )


_CUBE_FACE_BASIS: dict[
    str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]
] = {
    # face_name: (u_hat [right], d_hat [down], n_hat [camera/out-of-paper]), d_hat = u_hat x n_hat
    "ortho_xz": ((1, 0, 0), (0, 0, -1), (0, -1, 0)),
    "ortho_neg_xz": ((-1, 0, 0), (0, 0, -1), (0, 1, 0)),
    "ortho_xy": ((1, 0, 0), (0, -1, 0), (0, 0, 1)),
    "ortho_neg_xy": ((1, 0, 0), (0, 1, 0), (0, 0, -1)),
    "ortho_yz": ((0, 1, 0), (0, 0, -1), (1, 0, 0)),
    "ortho_neg_yz": ((0, -1, 0), (0, 0, -1), (-1, 0, 0)),
}


def _neg3(v: tuple[int, int, int]) -> tuple[int, int, int]:
    return (-v[0], -v[1], -v[2])


def _rotated_basis(
    u: tuple[int, int, int],
    d: tuple[int, int, int],
    n: tuple[int, int, int],
    rot90: int,
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    if rot90 == 0:
        return (u, d, n)
    if rot90 == 1:
        return (_neg3(d), u, n)
    if rot90 == 2:
        return (_neg3(u), _neg3(d), n)
    return (d, _neg3(u), n)


# Bijection between all 24 proper 3D cube orientations in SO(3) and (ortho_face, rot90)
_BASIS_TO_FACE_ROT: dict[
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]], tuple[str, int]
] = {}
for _fname, (_u0, _d0, _n0) in _CUBE_FACE_BASIS.items():
    for _r90 in (0, 1, 2, 3):
        _BASIS_TO_FACE_ROT[_rotated_basis(_u0, _d0, _n0, _r90)] = (_fname, _r90)

_ALL_SO3_BASES = list(_BASIS_TO_FACE_ROT.keys())

_NON_GEOM_ROLES: frozenset[str] = frozenset(
    {
        "title_block",
        "notes",
        "specification",
        "table",
        "isometric",
        "detail_view",
        "ignore",
        "other",
    }
)


def _gost_relative_bases(
    main_view: ViewEntry,
    other_view: ViewEntry,
    main_basis: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
) -> list[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]]:
    """Return valid GOST 2.305 first-angle 3D bases ``(u, d, n)`` for ``other_view``."""
    u_m, d_m, n_m = main_basis
    mx0, my0, mx1, my1 = main_view.bbox_px[:4]
    ox0, oy0, ox1, oy1 = other_view.bbox_px[:4]
    mcx, mcy = 0.5 * (mx0 + mx1), 0.5 * (my0 + my1)
    ocx, ocy = 0.5 * (ox0 + ox1), 0.5 * (oy0 + oy1)
    mw, mh = max(1.0, mx1 - mx0), max(1.0, my1 - my0)
    ow, oh = max(1.0, ox1 - ox0), max(1.0, oy1 - oy0)

    is_sec = bool(
        other_view.has_hatch
        or other_view.role in ("section", "section_full", "section_half", "cross_section")
    )
    ov_y = min(my1, oy1) - max(my0, oy0)
    ov_x = min(mx1, ox1) - max(mx0, ox0)

    # Horizontal neighbor (left or right of main view): vertical axis d MUST match d_m!
    if other_view.role in ("left", "right", "side") or (
        ov_y >= 0.40 * min(mh, oh) and abs(ocx - mcx) > 0.25 * mw
    ):
        right_std = (n_m, d_m, _neg3(u_m))
        left_std = (_neg3(n_m), d_m, u_m)
        if is_sec:
            return [right_std, left_std] if ocx >= mcx else [left_std, right_std]
        return [right_std] if ocx >= mcx else [left_std]

    # Vertical neighbor (below or above main view): horizontal axis u MUST match u_m!
    if other_view.role in ("top", "bottom") or (
        ov_x >= 0.40 * min(mw, ow) and abs(ocy - mcy) > 0.25 * mh
    ):
        below_std = (u_m, n_m, _neg3(d_m))
        above_std = (u_m, _neg3(n_m), d_m)
        if is_sec:
            return [below_std, above_std] if ocy >= mcy else [above_std, below_std]
        return [below_std] if ocy >= mcy else [above_std]

    # Unaligned auxiliary section/view: still require an orthogonal direction (n != ±n_m)
    # so two views cannot collapse onto the same projection.
    return [
        (n_m, d_m, _neg3(u_m)),
        (_neg3(n_m), d_m, u_m),
        (u_m, n_m, _neg3(d_m)),
        (u_m, _neg3(n_m), d_m),
    ]


def _views_to_try(projection_name: str | None) -> tuple[str, ...]:
    if projection_name:
        return (projection_name,)
    return (
        "ortho_xz",
        "ortho_neg_xz",
        "ortho_xy",
        "ortho_neg_xy",
        "ortho_yz",
        "ortho_neg_yz",
    )


def _prepare_view_crop_masks(
    gray: Any,
    view: ViewEntry,
    *,
    full_w: int,
    full_h: int,
) -> dict[str, Any] | None:
    """Prepare ``sheet_main``, ``sheet_support``, ``dist_to_support``, and contour bbox for a view."""
    import cv2
    import numpy as np

    from app.ai.cad_views.extrude_body import main_line_mask
    from app.ai.cad_views.section_material import hatch_strokes

    bx0, by0, bx1, by1 = (int(round(v)) for v in view.bbox_px[:4])
    if bx1 <= bx0 or by1 <= by0:
        bx0, by0, bx1, by1 = 0, 0, full_w, full_h
    pad = int(0.04 * max(bx1 - bx0, by1 - by0))
    cx0 = max(0, bx0 - pad)
    cy0 = max(0, by0 - pad)
    cx1 = min(full_w, bx1 + pad)
    cy1 = min(full_h, by1 + pad)
    crop = gray[cy0:cy1, cx0:cx1]
    if crop.size == 0:
        return None

    border_px = np.concatenate(
        [gray[:2, :].ravel(), gray[-2:, :].ravel(), gray[:, :2].ravel(), gray[:, -2:].ravel()]
    )
    is_clean_sheet = bool(float(border_px.mean()) >= 242.0)

    ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    if not is_clean_sheet and int(sheet_main.sum()) < int(0.25 * max(1, int(ink.sum()))):
        # Preserve anti-aliased photo contours when main_line_mask erosion drops most ink
        min_cc = max(30, int(0.00002 * crop.shape[0] * crop.shape[1]))
        n_w, l_w, st_w, _ = cv2.connectedComponentsWithStats((ink > 0).astype(np.uint8), 8)
        sheet_main = np.zeros_like(ink)
        for ci in range(1, n_w):
            if int(st_w[ci, cv2.CC_STAT_AREA]) >= min_cc:
                sheet_main[l_w == ci] = 1
        if not sheet_main.any():
            sheet_main = (ink > 0).astype(np.uint8)

    # Strip 45-deg hatch strokes ONLY from thin lines (thin_ink = ink & ~sheet_main)
    # so thick 45-deg circular contour arcs are NEVER stripped from non_hatch_ink!
    if view.role in ("section", "section_full", "section_half", "cross_section") or (
        view.has_hatch and view.role not in ("front", "top", "left", "right")
    ):
        thin_ink = ((ink > 0) & ~(sheet_main > 0)).astype(np.uint8)
        h_mask = hatch_strokes(thin_ink, line_px) > 0
        non_hatch_ink = (ink > 0) & (~h_mask)
    else:
        non_hatch_ink = ink > 0

    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        ys, xs = np.nonzero(non_hatch_ink)
        if not ys.size:
            return None
        sheet_main = non_hatch_ink.astype(np.uint8)

    # Strip small disconnected header/text glyph components (e.g. "А-А", "Б-Б" section labels)
    # ONLY when their centroid lies OUTSIDE the largest contour component's bounding box,
    # so interior bolt holes, central bores, and slots are NEVER removed.
    ch_crop, cw_crop = crop.shape[:2]
    n_cc, cc_lbl, cc_st, _ = cv2.connectedComponentsWithStats((sheet_main > 0).astype(np.uint8), 8)
    if n_cc > 2:
        areas = [int(cc_st[i, cv2.CC_STAT_AREA]) for i in range(1, n_cc)]
        max_cc_idx = 1 + int(np.argmax(areas))
        max_cc_area = max(1, max(areas))
        mx0 = int(cc_st[max_cc_idx, cv2.CC_STAT_LEFT])
        my0 = int(cc_st[max_cc_idx, cv2.CC_STAT_TOP])
        mx1 = mx0 + int(cc_st[max_cc_idx, cv2.CC_STAT_WIDTH])
        my1 = my0 + int(cc_st[max_cc_idx, cv2.CC_STAT_HEIGHT])
        main_cc_mask = (cc_lbl == max_cc_idx).astype(np.uint8)
        dist_to_largest = cv2.distanceTransform((1 - main_cc_mask) * 255, cv2.DIST_L2, 3)
        cleaned_main = (sheet_main > 0).copy()
        for ci in range(1, n_cc):
            if ci == max_cc_idx:
                continue
            cx_ci = int(cc_st[ci, cv2.CC_STAT_LEFT]) + 0.5 * int(cc_st[ci, cv2.CC_STAT_WIDTH])
            cy_ci = int(cc_st[ci, cv2.CC_STAT_TOP]) + 0.5 * int(cc_st[ci, cv2.CC_STAT_HEIGHT])
            if mx0 <= cx_ci <= mx1 and my0 <= cy_ci <= my1:
                continue
            cw_c = int(cc_st[ci, cv2.CC_STAT_WIDTH])
            ch_c = int(cc_st[ci, cv2.CC_STAT_HEIGHT])
            area_c = int(cc_st[ci, cv2.CC_STAT_AREA])
            if cw_c < 0.32 * cw_crop and ch_c < 0.32 * ch_crop and area_c < 0.12 * max_cc_area:
                min_d = float(dist_to_largest[cc_lbl == ci].min())
                if min_d > max(6.0, 2.5 * line_px):
                    cleaned_main[cc_lbl == ci] = False
        if cleaned_main.any():
            sheet_main = cleaned_main.astype(np.uint8)
            ys, xs = np.nonzero(sheet_main > 0)

    sx0, sx1 = float(xs.min()), float(xs.max())
    sy0, sy1 = float(ys.min()), float(ys.max())
    sheet_w = max(1.0, sx1 - sx0)
    sheet_h = max(1.0, sy1 - sy0)
    sheet_cx = 0.5 * (float(np.percentile(xs, 3)) + float(np.percentile(xs, 97)))
    sheet_cy = 0.5 * (float(np.percentile(ys, 3)) + float(np.percentile(ys, 97)))

    # Support mask for body_supported:
    # Include thick sheet_main plus non-hatch ink strictly within the main-contour ROI (+3 px)
    # so curved 45-deg circle octants where MORPH_OPEN thinned sheet_main stay 100% supported.
    roi_contour = np.zeros_like(sheet_main, dtype=bool)
    ry0 = max(0, int(sy0) - 3)
    ry1 = min(crop.shape[0], int(sy1) + 4)
    rx0 = max(0, int(sx0) - 3)
    rx1 = min(crop.shape[1], int(sx1) + 4)
    roi_contour[ry0:ry1, rx0:rx1] = True
    sheet_support = ((sheet_main > 0) | (non_hatch_ink & roi_contour)).astype(np.uint8)

    tol_px = max(2.0 * line_px, 4.0)
    inv_support = (1 - (sheet_support > 0).astype(np.uint8)) * 255
    dist_to_support = cv2.distanceTransform(inv_support, cv2.DIST_L2, 3)
    inv_main = (1 - (sheet_main > 0).astype(np.uint8)) * 255
    dist_to_main = cv2.distanceTransform(inv_main, cv2.DIST_L2, 3)
    tol_r = max(1, int(round(tol_px)))
    tol_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * tol_r + 1, 2 * tol_r + 1))

    n_cc_f, _l_f, st_f, _ = cv2.connectedComponentsWithStats((sheet_main > 0).astype(np.uint8), 8)
    mc_w, mc_h = 0.0, 0.0
    if n_cc_f > 1:
        mi_f = max(range(1, n_cc_f), key=lambda ci: int(st_f[ci, cv2.CC_STAT_AREA]))
        mc_w = float(st_f[mi_f, cv2.CC_STAT_WIDTH])
        mc_h = float(st_f[mi_f, cv2.CC_STAT_HEIGHT])

    return {
        "view": view,
        "crop": crop,
        "offset": (cx0, cy0, cx1, cy1),
        "sheet_main": sheet_main,
        "main_pts": sheet_main > 0,
        "sheet_support": sheet_support,
        "dist_to_support": dist_to_support,
        "dist_to_main": dist_to_main,
        "tol_kernel": tol_kernel,
        "line_px": line_px,
        "tol_px": tol_px,
        "thickness": max(2, int(round(line_px))),
        "sheet_w": sheet_w,
        "sheet_h": sheet_h,
        "mc_w": mc_w,
        "mc_h": mc_h,
        "sheet_cx": sheet_cx,
        "sheet_cy": sheet_cy,
        "is_clean_sheet": is_clean_sheet,
        "full_max_side": max(full_w, full_h),
    }


def _score_view_alignment(
    prep: dict[str, Any],
    polylines: list[list[tuple[float, float]]],
    uv_bounds: tuple[float, float, float, float],
    *,
    px_per_mm: float,
    base_px_per_mm: float,
    render: bool = False,
) -> dict[str, Any]:
    """Align projected polylines onto ``prep`` by translation and score body_supported/sheet_explained."""
    from app.ai.cad_views.reprojection import _score_and_overlay

    umin, vmin, umax, vmax = uv_bounds
    pw = max(1e-3, umax - umin)
    ph = max(1e-3, vmax - vmin)
    proj_cx = 0.5 * (umin + umax)
    proj_cy = 0.5 * (vmin + vmax)

    crop = prep["crop"]
    sheet_main = prep["sheet_main"]
    sheet_support = prep["sheet_support"]
    dist_to_support = prep["dist_to_support"]
    tol_px = prep["tol_px"]
    thickness = prep["thickness"]
    sheet_cx = prep["sheet_cx"]
    sheet_cy = prep["sheet_cy"]
    cx0, cy0, _cx1, _cy1 = prep["offset"]

    # Unrefined overshoot extent error at sheet's base_px_per_mm:
    # Dimension lines/callouts can make the view bbox larger than the bare part contour,
    # so only overshoot (projected body larger than the view bbox) is penalized here,
    # while body_supported at fixed ±2% scale directly catches both +5% stretch and -5% shrink.
    proj_w_base = pw * base_px_per_mm
    proj_h_base = ph * base_px_per_mm
    over_w = max(0.0, proj_w_base - prep["sheet_w"]) / max(1.0, prep["sheet_w"])
    over_h = max(0.0, proj_h_base - prep["sheet_h"]) / max(1.0, prep["sheet_h"])
    extent_rel_error = max(over_w, over_h)
    extent_ok = extent_rel_error <= 0.042

    def _quick_score(dx: float, dy: float) -> tuple[float, float, float]:
        mask = _rasterize_polylines(
            crop.shape,
            polylines,
            origin_uv=(proj_cx, proj_cy),
            origin_xy=(sheet_cx + dx, sheet_cy + dy),
            px_per_mm=px_per_mm,
            thickness=thickness,
        )
        pts = mask > 0
        if not pts.any():
            return 0.0, 0.0, 0.0
        bs = float((dist_to_support[pts] <= tol_px).mean())
        return bs, bs, bs

    # Adaptive coarse translation search: when dimension lines hang off one side of a view bbox,
    # the true part contour center can be shifted from sheet_cx/sheet_cy by up to ~0.5*(sheet - proj).
    proj_w_eff = pw * px_per_mm
    proj_h_eff = ph * px_per_mm
    slack_x = max(30, min(260, int(0.55 * max(0.0, prep["sheet_w"] - proj_w_eff)) + 24))
    slack_y = max(30, min(260, int(0.55 * max(0.0, prep["sheet_h"] - proj_h_eff)) + 24))
    best_dx, best_dy = 0.0, 0.0
    best_rough = -1.0
    if slack_x > 48 or slack_y > 48:
        step_c = 16
        for dx in range(-slack_x, slack_x + 1, step_c):
            for dy in range(-slack_y, slack_y + 1, step_c):
                bs, _, _ = _quick_score(float(dx), float(dy))
                if bs > best_rough:
                    best_rough = bs
                    best_dx, best_dy = float(dx), float(dy)
        cx_0, cy_0 = int(best_dx), int(best_dy)
        for dx in range(cx_0 - 16, cx_0 + 17, 4):
            for dy in range(cy_0 - 16, cy_0 + 17, 4):
                bs, _, _ = _quick_score(float(dx), float(dy))
                if bs > best_rough:
                    best_rough = bs
                    best_dx, best_dy = float(dx), float(dy)
    else:
        for dx in range(-30, 31, 6):
            for dy in range(-30, 31, 6):
                bs, _, _ = _quick_score(float(dx), float(dy))
                if bs > best_rough:
                    best_rough = bs
                    best_dx, best_dy = float(dx), float(dy)

    # Fine translation search (+/-6 step 2, then +/-2 step 1) maximizing fast F1
    # without calling _score_and_overlay inside the inner loop (~80x speedup).
    import cv2

    main_pts = prep["main_pts"]
    tol_kernel = prep["tol_kernel"]
    line_px = float(prep["line_px"])

    def _fast_f1(dx: float, dy: float) -> float:
        mask = _rasterize_polylines(
            crop.shape,
            polylines,
            origin_uv=(proj_cx, proj_cy),
            origin_xy=(sheet_cx + dx, sheet_cy + dy),
            px_per_mm=px_per_mm,
            thickness=thickness,
        )
        pts = mask > 0
        if not pts.any():
            return 0.0
        bs_f = float((dist_to_support[pts] <= tol_px).mean())
        dil = cv2.dilate(mask, tol_kernel)
        se_f = float((dil[main_pts] > 0).mean()) if main_pts.any() else 0.0
        return (2.0 * bs_f * se_f / (bs_f + se_f)) if (bs_f + se_f) > 1e-6 else 0.0

    best_f1 = -1.0
    for step, radius in ((2, 6), (1, 2)):
        sx_c, sy_c = best_dx, best_dy
        for dx in range(-radius, radius + 1, step):
            for dy in range(-radius, radius + 1, step):
                f1_v = _fast_f1(sx_c + dx, sy_c + dy)
                if f1_v > best_f1:
                    best_f1 = f1_v
                    best_dx = sx_c + dx
                    best_dy = sy_c + dy

    # Single exact evaluation at the winning (best_dx, best_dy)
    final_mask = _rasterize_polylines(
        crop.shape,
        polylines,
        origin_uv=(proj_cx, proj_cy),
        origin_xy=(sheet_cx + best_dx, sheet_cy + best_dy),
        px_per_mm=px_per_mm,
        thickness=thickness,
    )
    bs_res = _score_and_overlay(
        crop,
        sheet_support,
        final_mask,
        tol_px,
        render_overlay=render,
        offset=(cx0, cy0),
    )
    se_res = _score_and_overlay(
        crop,
        sheet_main,
        final_mask,
        tol_px,
        render_overlay=False,
        offset=(cx0, cy0),
    )
    bs = float(bs_res[0])
    se = float(se_res[1])
    best_f1 = (2.0 * bs * se / (bs + se)) if (bs + se) > 1e-6 else 0.0
    overlay_png = bs_res[2]
    extra_boxes = bs_res[3]
    missed_boxes = se_res[4]

    # Counterfactual full-view sharp F1 scale check on clean major views:
    # Only flags scale mismatch if counter-scaling the entire view by +/-5% strictly improves
    # full-view sharp F1 over (1.0, 1.0) by >= 0.18 (zero false positives on ideal builds).
    over_max = max(over_w, over_h)
    full_max_side = float(prep.get("full_max_side") or 0.0)
    is_small_aux_section = (
        full_max_side > 0.0
        and max(prep["sheet_w"], prep["sheet_h"]) < 0.34 * full_max_side
        and bs >= 0.72
        and se >= 0.55
    )
    over_limit = 0.45 if is_small_aux_section else 0.045

    cf_gain = 0.0
    cf_stretch = False
    is_major_view = (max(proj_w_base, proj_h_base) >= 750.0) or (
        min(proj_w_base, proj_h_base) >= 320.0
    )
    if prep.get("is_clean_sheet") and is_major_view:
        sharp_tol = max(0.85 * line_px, 1.8)
        sr = max(1, int(round(sharp_tol)))
        sk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * sr + 1, 2 * sr + 1))
        thin_t = max(1, int(round(0.6 * line_px)))
        cx_al = sheet_cx + best_dx
        cy_al = sheet_cy + best_dy

        def _f1_pair(su: float, sv: float) -> float:
            best_p = 0.0
            for ddx in (-2.0, 0.0, 2.0):
                for ddy in (-2.0, 0.0, 2.0):
                    m1 = _rasterize_polylines(
                        crop.shape,
                        polylines,
                        origin_uv=(proj_cx, proj_cy),
                        origin_xy=(cx_al + ddx, cy_al + ddy),
                        px_per_mm=px_per_mm * su,
                        px_per_mm_v=px_per_mm * sv,
                        thickness=thin_t,
                    )
                    pts = m1 > 0
                    if not pts.any():
                        continue
                    bs_p = float((dist_to_support[pts] <= sharp_tol).mean())
                    dil = cv2.dilate(m1, sk)
                    se_p = float((dil[main_pts] > 0).mean()) if main_pts.any() else 0.0
                    f1_p = (2.0 * bs_p * se_p / (bs_p + se_p)) if (bs_p + se_p) > 1e-6 else 0.0
                    if f1_p > best_p:
                        best_p = f1_p
            return best_p

        f1_base = _f1_pair(1.0, 1.0)
        if f1_base >= 0.45:
            alts = (
                (0.952, 1.0),
                (1.0, 0.952),
                (0.952, 0.952),
                (1.05, 1.0),
                (1.0, 1.05),
                (1.05, 1.05),
            )
            best_alt = max(_f1_pair(a, b) for a, b in alts)
            cf_gain = round(best_alt - f1_base, 4)
            cf_stretch = cf_gain >= 0.145

    # Major-axis unbroken outer-contour undershoot check (D-R1f):
    # Catches omitted mounting ears/bosses (-7%..-16%) on any major axis (>= 400 px and
    # >= 75% of the other axis, avoiding narrow shaft minor axes with radial callouts)
    # whenever max_cc spans >= 98% of the view's thick-line extent (excluding arrows & split arcs).
    under_major = 0.0
    if prep.get("is_clean_sheet"):
        sw_p, sh_p = float(prep["sheet_w"]), float(prep["sheet_h"])
        mc_w_p, mc_h_p = float(prep.get("mc_w") or 0.0), float(prep.get("mc_h") or 0.0)
        under_w = (
            max(0.0, mc_w_p - proj_w_base) / max(1.0, mc_w_p)
            if (sw_p >= 400.0 and sw_p >= 0.75 * sh_p and mc_w_p >= 0.98 * sw_p)
            else 0.0
        )
        under_h = (
            max(0.0, mc_h_p - proj_h_base) / max(1.0, mc_h_p)
            if (sh_p >= 400.0 and sh_p >= 0.75 * sw_p and mc_h_p >= 0.98 * sh_p)
            else 0.0
        )
        under_major = max(under_w, under_h)
    under_bad = under_major > 0.062

    extent_ok = (over_max <= over_limit) and (not cf_stretch) and (not under_bad)
    extent_rel_error = round(
        max(
            over_max if over_max > over_limit else 0.0,
            cf_gain if cf_stretch else 0.0,
            under_major if under_bad else 0.0,
        ),
        4,
    )

    return {
        "body_supported": round(float(bs), 4),
        "sheet_explained": round(float(se), 4),
        "f1": round(float(best_f1), 4),
        "extent_rel_error": extent_rel_error,
        "extent_ok": bool(extent_ok),
        "over_max": round(float(over_max), 4),
        "cf_scale_gain": round(float(cf_gain), 4),
        "origin_uv": [round(proj_cx, 4), round(proj_cy, 4)],
        "origin_xy": [round(cx0 + sheet_cx + best_dx, 2), round(cy0 + sheet_cy + best_dy, 2)],
        "overlay_png": overlay_png,
        "extra_body_boxes_px": extra_boxes,
        "missed_sheet_boxes_px": missed_boxes,
    }


async def run_verify_reproject_sheet(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
    render_overlay_view_id: str | None = None,
) -> ToolEnvelope:
    """Sheet-wide R1.1 reprojection: single SO(3) body orientation + shared sheet scale (±3%)."""
    import numpy as np
    from PIL import Image

    from app.ai.cad_agent.perception import detect_sheet_views, resolve_sheet_px_per_mm
    from app.services import cad_kernel

    if not ws.prepared_png:
        return ToolEnvelope(
            ok=False,
            summary="Изображение листа отсутствует; перепроекция невозможна.",
            warnings=["missing_prepared_png"],
        )

    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    candidate = rt.get("candidate")
    if candidate is None:
        return ToolEnvelope(
            ok=False,
            summary=f"Сборка {rec.build_id} не содержит FeatureTreeCandidate для проекции.",
            warnings=["missing_candidate"],
        )

    img = Image.open(io.BytesIO(ws.prepared_png)).convert("L")
    full_w, full_h = img.size
    ws.sheet_width_px = full_w
    ws.sheet_height_px = full_h
    gray = np.asarray(img)

    if not ws.view_registry:
        ws.view_registry = detect_sheet_views(gray)

    geom_views = [v for v in ws.view_registry if v.role not in _NON_GEOM_ROLES]
    if not geom_views:
        geom_views = [_pick_target_view(ws, None)]

    main_view = _pick_target_view(ws, None)
    if main_view.view_id not in {v.view_id for v in geom_views}:
        geom_views.insert(0, main_view)

    # Resolve independent sheet scale in px/mm (NEVER fitted to the 3D body!)
    scale_info = resolve_sheet_px_per_mm(ws, gray)
    base_px_per_mm = scale_info.get("px_per_mm") or ws.sheet_px_per_mm or main_view.scale
    if not base_px_per_mm or float(base_px_per_mm) <= 0.0:
        unaligned = {
            v.view_id: {
                "ok": False,
                "scale_verified": False,
                "view_id": v.view_id,
                "reason": "sheet_scale_unresolved",
            }
            for v in geom_views
        }
        rec.kernel_summary["reprojection_by_view"] = unaligned
        _update_deterministic_score(ws, rec)
        return ToolEnvelope(
            ok=False,
            summary="Масштаб листа не определён по надписям/штампу; честная перепроекция невозможна.",
            data={"reprojection_by_view": unaligned, "scale_verified": False},
            warnings=["sheet_scale_unresolved"],
        )
    base_px_per_mm = float(base_px_per_mm)

    preps: dict[str, dict[str, Any]] = {}
    failed_views: dict[str, dict[str, Any]] = {}
    for v in geom_views:
        p = _prepare_view_crop_masks(gray, v, full_w=full_w, full_h=full_h)
        if p is None:
            failed_views[v.view_id] = {
                "ok": False,
                "scale_verified": True,
                "view_id": v.view_id,
                "reason": "no_sheet_lines",
            }
        else:
            preps[v.view_id] = p

    if main_view.view_id not in preps:
        if preps:
            main_view = next(v for v in geom_views if v.view_id in preps)
        else:
            rec.kernel_summary["reprojection_by_view"] = failed_views
            return ToolEnvelope(
                ok=False,
                summary="Ни на одном виде не найдены основные линии контура.",
                data={"reprojection_by_view": failed_views},
                warnings=["no_sheet_lines"],
            )

    has_any_section = any(
        v.has_hatch or v.role in ("section", "section_full", "section_half", "cross_section")
        for v in geom_views
    )
    req_views: list[str] = list(_CUBE_FACE_BASIS.keys())
    if has_any_section:
        req_views.extend(["sec_xz", "sec_neg_xz", "sec_xy", "sec_neg_xy", "sec_yz", "sec_neg_yz"])

    proj_views = await cad_kernel.project_candidate(candidate, views=tuple(req_views))
    if not proj_views:
        return ToolEnvelope(
            ok=False,
            summary="cad-kernel не вернул проекций модели.",
            warnings=["project_unavailable"],
        )

    # Pre-transform primitives for all (face_name, rot90) once (pure SO(3):
    # flip_v=True maps FreeCAD mathematical +v_up to OpenCV image +y_down, matching _CUBE_FACE_BASIS)
    transformed_cache: dict[
        tuple[str, int], tuple[list[list[tuple[float, float]]], tuple[float, float, float, float]]
    ] = {}
    for pname, pdata in proj_views.items():
        if not isinstance(pdata, dict):
            continue
        prims = list(pdata.get("visible") or [])
        if not prims:
            continue
        for rot90 in (0, 1, 2, 3):
            transformed_cache[(pname, rot90)] = _transform_primitives(
                prims, rot90=rot90, flip_v=True
            )

    def _quick_view_rough(
        prep: dict[str, Any],
        basis: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
        *,
        is_section: bool,
        px_per_mm: float,
    ) -> tuple[float, str, int]:
        fname, r90 = _BASIS_TO_FACE_ROT[basis]
        candidates_p = [fname]
        if is_section:
            sec_name = "sec_" + fname.removeprefix("ortho_")
            if (sec_name, r90) in transformed_cache:
                candidates_p.insert(0, sec_name)
        best_r = -1.0
        best_p = fname
        for pname in candidates_p:
            entry = transformed_cache.get((pname, r90))
            if not entry or not entry[0]:
                continue
            polylines, (umin, vmin, umax, vmax) = entry
            pw = max(1e-3, umax - umin)
            ph = max(1e-3, vmax - vmin)
            proj_cx, proj_cy = 0.5 * (umin + umax), 0.5 * (vmin + vmax)
            # Fast aspect + size compatibility check at sheet scale with coarse slack offsets
            proj_w = pw * px_per_mm
            proj_h = ph * px_per_mm
            size_pen = min(proj_w / prep["sheet_w"], prep["sheet_w"] / proj_w) * min(
                proj_h / prep["sheet_h"], prep["sheet_h"] / proj_h
            )
            off_x = min(160.0, 0.38 * max(0.0, prep["sheet_w"] - proj_w))
            off_y = min(160.0, 0.38 * max(0.0, prep["sheet_h"] - proj_h))
            dx_list = (-off_x, 0.0, off_x) if off_x >= 24.0 else (0.0,)
            dy_list = (-off_y, 0.0, off_y) if off_y >= 24.0 else (0.0,)
            bs_best = -1.0
            for dx_c in dx_list:
                for dy_c in dy_list:
                    mask = _rasterize_polylines(
                        prep["crop"].shape,
                        polylines,
                        origin_uv=(proj_cx, proj_cy),
                        origin_xy=(prep["sheet_cx"] + dx_c, prep["sheet_cy"] + dy_c),
                        px_per_mm=px_per_mm,
                        thickness=prep["thickness"],
                    )
                    pts = mask > 0
                    if not pts.any():
                        continue
                    bs_c = float((prep["dist_to_support"][pts] <= prep["tol_px"] * 1.5).mean())
                    if bs_c > bs_best:
                        bs_best = bs_c
            if bs_best < 0.0:
                continue
            rough = bs_best * (0.5 + 0.5 * size_pen)
            if rough > best_r:
                best_r = rough
                best_p = pname
        return best_r, best_p, r90

    # Stage 1: Score all 24 proper SO(3) body orientations jointly across ALL geometry views
    ranked_orientations: list[
        tuple[
            float,
            tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
            dict[
                str,
                tuple[
                    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
                    str,
                    int,
                ],
            ],
            dict[str, str],
        ]
    ] = []
    other_views = [v for v in geom_views if v.view_id != main_view.view_id and v.view_id in preps]
    has_other_section = any(
        o.has_hatch or o.role in ("section", "section_full", "section_half", "cross_section")
        for o in other_views
    )
    main_is_sec = bool(
        main_view.role in ("section", "section_full", "section_half", "cross_section")
        or (main_view.has_hatch and not has_other_section)
    )

    for main_basis in _ALL_SO3_BASES:
        r_m, p_m, rot_m = _quick_view_rough(
            preps[main_view.view_id],
            main_basis,
            is_section=main_is_sec,
            px_per_mm=base_px_per_mm,
        )
        if r_m < 0:
            continue
        assign: dict[
            str,
            tuple[
                tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]], str, int
            ],
        ] = {main_view.view_id: (main_basis, p_m, rot_m)}
        stage1_unaligned: dict[str, str] = {}
        total_r = r_m
        for ov in other_views:
            ov_sec = bool(
                ov.has_hatch
                or ov.role in ("section", "section_full", "section_half", "cross_section")
            )
            best_ov = (-1.0, main_basis, "", 0)
            for cand_b in _gost_relative_bases(main_view, ov, main_basis):
                rv, pv, rotv = _quick_view_rough(
                    preps[ov.view_id], cand_b, is_section=ov_sec, px_per_mm=base_px_per_mm
                )
                if rv > best_ov[0]:
                    best_ov = (rv, cand_b, pv, rotv)
            if best_ov[0] >= 0:
                assign[ov.view_id] = (best_ov[1], best_ov[2], best_ov[3])
                total_r += best_ov[0]
            else:
                stage1_unaligned[ov.view_id] = "no_admissible_gost_basis"
        ranked_orientations.append(
            (total_r / max(1, len(preps)), main_basis, assign, stage1_unaligned)
        )

    if not ranked_orientations:
        unaligned_empty = {
            v.view_id: {
                "ok": False,
                "scale_verified": True,
                "build_id": rec.build_id,
                "view_id": v.view_id,
                "reason": failed_views.get(v.view_id, {}).get("reason", "empty_projection"),
            }
            for v in geom_views
        }
        rec.kernel_summary["reprojection_by_view"] = unaligned_empty
        _update_deterministic_score(ws, rec)
        return ToolEnvelope(
            ok=False,
            summary="Проекция модели оказалась пустой.",
            data={"reprojection_by_view": unaligned_empty},
            warnings=["empty_projection", "unaligned_views"],
        )

    ranked_orientations.sort(key=lambda item: -item[0])
    top_orientations = ranked_orientations[:2]

    # Stage 2: Exact alignment + shared ±2.5% scale refinement across top SO(3) candidates
    scale_mults = (0.975, 1.00, 1.025)
    best_solution: dict[str, Any] | None = None
    view_by_id = {v.view_id: v for v in geom_views}

    for _rough, main_basis, assign, s1_unaligned in top_orientations:
        for sm in scale_mults:
            eff_px_per_mm = base_px_per_mm * sm
            per_view_res: dict[str, dict[str, Any]] = {}
            per_view_unaligned: dict[str, str] = dict(s1_unaligned)
            resolved_assign: dict[
                str,
                tuple[
                    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
                    str,
                    int,
                ],
            ] = {}
            f1_sum = 0.0
            for vid, (v_basis, pname, r90) in assign.items():
                v_obj = view_by_id.get(vid)
                is_sec_v = bool(
                    v_obj
                    and (
                        v_obj.role in ("section", "section_full", "section_half", "cross_section")
                        or (
                            v_obj.has_hatch
                            and not (v_obj.view_id == main_view.view_id and has_other_section)
                        )
                    )
                )
                base_ortho = "ortho_" + pname.removeprefix("sec_").removeprefix("ortho_")
                sec_cand = "sec_" + base_ortho.removeprefix("ortho_")
                p_cands = [pname]
                if is_sec_v or pname.startswith("sec_"):
                    for alt in (base_ortho, sec_cand):
                        if alt not in p_cands and (alt, r90) in transformed_cache:
                            p_cands.append(alt)

                best_scored: dict[str, Any] | None = None
                best_pname = pname
                for cand_p in p_cands:
                    entry = transformed_cache.get((cand_p, r90))
                    if not entry or not entry[0]:
                        continue
                    polylines, uv_bounds = entry
                    scored_c = _score_view_alignment(
                        preps[vid],
                        polylines,
                        uv_bounds,
                        px_per_mm=eff_px_per_mm,
                        base_px_per_mm=base_px_per_mm,
                        render=False,
                    )
                    if best_scored is None or float(scored_c["f1"]) > float(best_scored["f1"]):
                        best_scored = scored_c
                        best_pname = cand_p
                if best_scored is None:
                    per_view_unaligned[vid] = "projection_unscored"
                    continue
                resolved_assign[vid] = (v_basis, best_pname, r90)
                per_view_res[vid] = {
                    **best_scored,
                    "projection": best_pname,
                    "rot90": r90,
                    "u_hat": list(v_basis[0]),
                    "d_hat": list(v_basis[1]),
                    "n_hat": list(v_basis[2]),
                }
                f1_sum += float(best_scored["f1"])
            avg_f1 = f1_sum / max(1, len(preps))
            if best_solution is None or avg_f1 > best_solution["avg_f1"]:
                best_solution = {
                    "avg_f1": avg_f1,
                    "main_basis": main_basis,
                    "sm": sm,
                    "px_per_mm": eff_px_per_mm,
                    "assign": resolved_assign,
                    "per_view": per_view_res,
                    "unaligned": per_view_unaligned,
                }

    assert best_solution is not None
    eff_px_per_mm = float(best_solution["px_per_mm"])
    reproj_map: dict[str, dict[str, Any]] = dict(failed_views)
    framed_b64: str | None = None
    target_overlay_vid = render_overlay_view_id or main_view.view_id

    for vid, vres in best_solution["per_view"].items():
        overlay_png = vres.pop("overlay_png", None)
        if vid == target_overlay_vid:
            v_basis, pname, r90 = best_solution["assign"][vid]
            polylines, uv_bounds = transformed_cache[(pname, r90)]
            rerendered = _score_view_alignment(
                preps[vid],
                polylines,
                uv_bounds,
                px_per_mm=eff_px_per_mm,
                base_px_per_mm=base_px_per_mm,
                render=True,
            )
            overlay_png = rerendered.get("overlay_png")
            if overlay_png:
                overlay_pil = Image.open(io.BytesIO(overlay_png)).convert("RGB")
                cx0, cy0, cx1, cy1 = preps[vid]["offset"]
                _fb, framed_b64 = render_coordinate_frame_png(
                    overlay_pil,
                    sheet_bbox=(cx0, cy0, cx1, cy1),
                    max_side=1024,
                    title=f"reproject {rec.build_id} -> {vid}",
                )
        reproj_map[vid] = {
            "ok": True,
            "scale_verified": True,
            "build_id": rec.build_id,
            "view_id": vid,
            "projection": vres["projection"],
            "rot90": vres["rot90"],
            "flip_v": True,
            "u_hat": vres["u_hat"],
            "d_hat": vres["d_hat"],
            "n_hat": vres["n_hat"],
            "origin_uv": vres["origin_uv"],
            "origin_xy": vres["origin_xy"],
            "px_per_mm": round(eff_px_per_mm, 5),
            "base_px_per_mm": round(base_px_per_mm, 5),
            "scale_mult": round(float(best_solution["sm"]), 4),
            "scale_mm_per_px": round(1.0 / eff_px_per_mm, 5),
            "tol_px": round(float(preps[vid]["tol_px"]), 2),
            "body_supported": vres["body_supported"],
            "sheet_explained": vres["sheet_explained"],
            "f1": vres["f1"],
            "extent_rel_error": vres["extent_rel_error"],
            "extent_ok": vres["extent_ok"],
            "extra_body_boxes_px": vres["extra_body_boxes_px"],
            "missed_sheet_boxes_px": vres["missed_sheet_boxes_px"],
        }

    # R6.4.2: Never silently drop any geometry view from reproj_map.
    best_unaligned: dict[str, str] = dict(best_solution.get("unaligned") or {})
    for v in geom_views:
        if v.view_id not in reproj_map:
            reproj_map[v.view_id] = {
                "ok": False,
                "scale_verified": True,
                "build_id": rec.build_id,
                "view_id": v.view_id,
                "reason": best_unaligned.get(v.view_id, "view_unaligned"),
            }

    rec.kernel_summary["reprojection_by_view"] = reproj_map
    rec.kernel_summary["sheet_orientation"] = {
        "main_view_id": main_view.view_id,
        "u_hat": list(best_solution["main_basis"][0]),
        "d_hat": list(best_solution["main_basis"][1]),
        "n_hat": list(best_solution["main_basis"][2]),
        "base_px_per_mm": round(base_px_per_mm, 5),
        "px_per_mm": round(eff_px_per_mm, 5),
        "scale_mult": round(float(best_solution["sm"]), 4),
        "scale_method": scale_info.get("method"),
    }
    new_score = _update_deterministic_score(ws, rec)

    focus = reproj_map.get(target_overlay_vid) or next(iter(reproj_map.values()))
    summary_parts: list[str] = []
    has_unaligned = False
    for vid, m in reproj_map.items():
        if m.get("ok"):
            part = f"{vid}: supp={m.get('body_supported', 0):.0%}/expl={m.get('sheet_explained', 0):.0%}"
            if m.get("extent_ok") is False:
                part += f" [габарит Δ={float(m.get('extent_rel_error') or 0):.1%}>4.5%]"
            summary_parts.append(part)
        else:
            has_unaligned = True
            summary_parts.append(f"{vid}: НЕ СОВМЕЩЁН ({m.get('reason') or 'view_unaligned'})")
    return ToolEnvelope(
        ok=True,
        summary=(
            f"Перепроекция {rec.build_id} по листу (масштаб {eff_px_per_mm:.3f} px/мм, "
            f"±{(best_solution['sm'] - 1.0) * 100:+.1f}%): " + "; ".join(summary_parts) + "."
        ),
        data={
            **focus,
            "reprojection_by_view": reproj_map,
            "sheet_orientation": rec.kernel_summary["sheet_orientation"],
            "deterministic_score": new_score,
        },
        warnings=["unaligned_views"] if has_unaligned else [],
        image_b64=framed_b64,
    )


async def run_verify_reproject(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
    view_id: str | None = None,
    projection_name: str | None = None,
    include_hidden: bool = False,
) -> ToolEnvelope:
    """Project arbitrary B-Rep candidate onto sheet views with shared SO(3) orientation & sheet scale."""
    _ = projection_name, include_hidden  # R1.1 enforces unified GOST 2.305 orientation & scale
    return await run_verify_reproject_sheet(
        ws,
        build_id=build_id,
        render_overlay_view_id=view_id,
    )


# ---------------------------------------------------------------------------
# P4.4: Geometric-place label verification, envelope & mass checks
# ---------------------------------------------------------------------------


def _extract_brep_geometry(rt: dict[str, Any]) -> dict[str, Any]:
    summary = rt.get("brep_summary") or {}
    meas = rt.get("measurements") or {}
    kr = rt.get("kernel_report") or {}

    cyl_diams: list[float] = []
    for src in (
        summary.get("diameters_mm") or [],
        summary.get("inner_diameters_mm") or [],
        meas.get("cylinder_diameters_mm") or [],
        meas.get("inner_cylinder_diameters_mm") or [],
    ):
        for v in src:
            if isinstance(v, (int, float)) and v > 0:
                cyl_diams.append(float(v))

    # Unified 3D face list combining runner faces_detail and cad-kernel /compile faces (D-R1c)
    cyl_faces: list[dict[str, Any]] = []
    plane_coords: dict[int, list[float]] = {0: [], 1: [], 2: []}
    radii: list[float] = [0.5 * d for d in cyl_diams]
    all_bboxes: list[list[float]] = []

    def _ingest_face(
        *,
        ftype: str,
        diam: float | None,
        rad: float | None,
        axis: list[float] | None,
        center: list[float] | None,
        bbox: list[float] | None,
    ) -> None:
        if bbox and len(bbox) == 6:
            all_bboxes.append(bbox)
        if ftype == "Cylinder" and diam and diam > 0:
            cyl_diams.append(diam)
            radii.append(0.5 * diam)
            cyl_faces.append(
                {
                    "diameter_mm": diam,
                    "radius_mm": 0.5 * diam,
                    "axis": axis,
                    "center": center,
                    "bbox": bbox,
                }
            )
        elif rad and rad > 0:
            radii.append(rad)
        if ftype == "Plane" and axis and len(axis) == 3 and center and len(center) == 3:
            for ax_i in (0, 1, 2):
                if abs(float(axis[ax_i])) > 0.99:
                    plane_coords[ax_i].append(round(float(center[ax_i]), 3))

    for f in list(meas.get("faces_detail") or []):
        if not isinstance(f, dict):
            continue
        _ingest_face(
            ftype=str(f.get("type") or ""),
            diam=float(f["diameter_mm"]) if f.get("diameter_mm") else None,
            rad=float(f["radius_mm"]) if f.get("radius_mm") else None,
            axis=[float(x) for x in f["axis"][:3]]
            if isinstance(f.get("axis"), list) and len(f["axis"]) >= 3
            else None,
            center=[float(x) for x in f["center"][:3]]
            if isinstance(f.get("center"), list) and len(f["center"]) >= 3
            else None,
            bbox=[float(x) for x in f["bbox"][:6]]
            if isinstance(f.get("bbox"), list) and len(f["bbox"]) >= 6
            else None,
        )

    for f in list(kr.get("faces") or []):
        if not isinstance(f, dict):
            continue
        surf = str(f.get("surface") or "")
        n_dict = f.get("normal") if isinstance(f.get("normal"), dict) else None
        c_dict = (
            f.get("cylinder_center_mm")
            if isinstance(f.get("cylinder_center_mm"), dict)
            else f.get("center_of_mass_mm")
        )
        c_list = (
            [float(c_dict["x"]), float(c_dict["y"]), float(c_dict["z"])]
            if isinstance(c_dict, dict) and all(k in c_dict for k in ("x", "y", "z"))
            else None
        )
        ax_list = None
        if isinstance(f.get("cylinder_axis"), list) and len(f["cylinder_axis"]) >= 3:
            ax_list = [float(x) for x in f["cylinder_axis"][:3]]
        elif n_dict and all(k in n_dict for k in ("x", "y", "z")):
            ax_list = [float(n_dict["x"]), float(n_dict["y"]), float(n_dict["z"])]
        bb = (
            [float(x) for x in f["bbox_mm"][:6]]
            if isinstance(f.get("bbox_mm"), list) and len(f["bbox_mm"]) >= 6
            else None
        )
        _ingest_face(
            ftype="Cylinder" if "Cylinder" in surf else ("Plane" if "Plane" in surf else surf),
            diam=float(f["cylinder_diameter_mm"]) if f.get("cylinder_diameter_mm") else None,
            rad=float(f["radius_mm"]) if f.get("radius_mm") else None,
            axis=ax_list,
            center=c_list,
            bbox=bb,
        )

    # Also include planar_levels_mm + solid outer bbox coordinates per axis
    planar_levels = summary.get("planar_levels_mm") or meas.get("planar_levels_mm") or {}
    if isinstance(planar_levels, dict):
        for ax_key, ax_i in (("x", 0), ("y", 1), ("z", 2)):
            for val in planar_levels.get(ax_key) or []:
                if isinstance(val, (int, float)):
                    plane_coords[ax_i].append(round(float(val), 3))

    solid_bbox: list[float] | None = None
    if all_bboxes:
        solid_bbox = [
            min(b[0] for b in all_bboxes),
            min(b[1] for b in all_bboxes),
            min(b[2] for b in all_bboxes),
            max(b[3] for b in all_bboxes),
            max(b[4] for b in all_bboxes),
            max(b[5] for b in all_bboxes),
        ]
        for ax_i in (0, 1, 2):
            plane_coords[ax_i].extend([round(solid_bbox[ax_i], 3), round(solid_bbox[ax_i + 3], 3)])

    # Include cylinder centers in plane_coords so hole-to-hole and hole-to-wall spans are measured
    for cf in cyl_faces:
        c_pt = cf.get("center")
        if isinstance(c_pt, list) and len(c_pt) == 3:
            for ax_i in (0, 1, 2):
                plane_coords[ax_i].append(round(float(c_pt[ax_i]), 3))

    # Detect bolt-circle PCDs with 3D centers and axis from parallel cylindrical faces
    pcds: list[float] = []
    pcd_groups: list[dict[str, Any]] = []
    if len(cyl_faces) >= 2:
        groups: list[list[dict[str, Any]]] = []
        for f in cyl_faces:
            c = f.get("center")
            if not (isinstance(c, list) and len(c) == 3):
                continue
            d = float(f.get("diameter_mm") or 0.0)
            placed = False
            for g in groups:
                if abs(float(g[0]["diameter_mm"]) - d) <= 0.5:
                    g.append(f)
                    placed = True
                    break
            if not placed:
                groups.append([f])
        for g in groups:
            if len(g) < 2:
                continue
            for i, j, k in ((0, 1, 2), (0, 2, 1), (1, 2, 0)):
                mx = sum(f["center"][i] for f in g) / len(g)
                my = sum(f["center"][j] for f in g) / len(g)
                mz = sum(f["center"][k] for f in g) / len(g)
                dists = [math.hypot(f["center"][i] - mx, f["center"][j] - my) for f in g]
                r_mean = sum(dists) / len(dists)
                if r_mean > 1.0 and all(abs(r - r_mean) <= max(0.8, 0.03 * r_mean) for r in dists):
                    pcd_val = round(2.0 * r_mean, 3)
                    pcds.append(pcd_val)
                    c3 = [0.0, 0.0, 0.0]
                    c3[i], c3[j], c3[k] = mx, my, mz
                    ax3 = [0.0, 0.0, 0.0]
                    ax3[k] = 1.0
                    pcd_groups.append(
                        {
                            "pcd_mm": pcd_val,
                            "hole_diam_mm": round(float(g[0]["diameter_mm"]), 3),
                            "count": len(g),
                            "center": c3,
                            "axis": ax3,
                        }
                    )

    bounds = [
        float(v)
        for v in (summary.get("bounds_mm") or [])
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    if not bounds and solid_bbox is not None:
        bounds = [
            round(solid_bbox[3] - solid_bbox[0], 3),
            round(solid_bbox[4] - solid_bbox[1], 3),
            round(solid_bbox[5] - solid_bbox[2], 3),
        ]
    # GOST 2.307: hole locations on plates/flanges/housings are dimensioned to cylinder
    # centerlines (center[ax_i]) along axes perpendicular to the cylinder axis (D-R1k).
    for cf in cyl_faces:
        c_ax = cf.get("axis")
        c_pos = cf.get("center")
        if (
            isinstance(c_ax, list)
            and len(c_ax) == 3
            and isinstance(c_pos, list)
            and len(c_pos) == 3
        ):
            for ax_i in (0, 1, 2):
                if abs(float(c_ax[ax_i])) < 0.5:
                    plane_coords[ax_i].append(round(float(c_pos[ax_i]), 3))

    planar_spans: list[float] = list(bounds)
    for ax_i in (0, 1, 2):
        nums = sorted(set(plane_coords[ax_i]))
        plane_coords[ax_i] = nums
        for idx_a in range(len(nums)):
            for idx_b in range(idx_a + 1, len(nums)):
                span = abs(nums[idx_b] - nums[idx_a])
                if span > 0.05:
                    planar_spans.append(round(span, 3))

    thread_nominals: list[float] = []
    for th in list(summary.get("threads") or []) + list(kr.get("cosmetic_threads") or []):
        if isinstance(th, dict):
            nom = th.get("nominal_mm") or th.get("diameter_mm") or th.get("major_diameter_mm")
            if isinstance(nom, (int, float)) and nom > 0:
                thread_nominals.append(float(nom))

    return {
        "bounds_mm": bounds,
        "solid_bbox": solid_bbox,
        "cyl_diams": sorted(set(round(d, 3) for d in cyl_diams)),
        "cyl_faces": cyl_faces,
        "plane_coords": plane_coords,
        "pcds": sorted(set(pcds)),
        "pcd_groups": pcd_groups,
        "radii": sorted(set(round(r, 3) for r in radii)),
        "planar_spans": sorted(set(round(s, 3) for s in planar_spans)),
        "thread_nominals": sorted(set(round(t, 3) for t in thread_nominals)),
    }


def _match_close(
    val: float, candidates: list[float], *, abs_tol: float = 0.5, rel_tol: float = 0.02
) -> float | None:
    tol = max(abs_tol, rel_tol * abs(val))
    best: float | None = None
    best_err = tol + 1.0
    for c in candidates:
        err = abs(c - val)
        if err <= tol and err < best_err:
            best_err = err
            best = c
    return best


def compute_labels_value_found(
    label_registry: list[dict[str, Any]],
    geom: dict[str, Any],
) -> dict[str, Any]:
    """Value-anywhere check (renamed from old labels@place per R1.2), deduplicated by (kind, value)."""
    from app.ai.cad_views.labels import parse_label

    found = 0
    total = 0
    seen_kv: set[tuple[str, float]] = set()
    for entry in label_registry or []:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        parsed = parse_label(text)
        kind = str(entry.get("kind") or parsed.kind or "unknown")
        val = entry.get("value") if entry.get("value") is not None else parsed.value
        if (
            kind in ("roughness", "tolerance", "note", "material", "angle", "unknown")
            or val is None
        ):
            continue
        fval = float(val)
        kv = (kind, round(fval, 3))
        if kv in seen_kv:
            continue
        seen_kv.add(kv)
        total += 1
        ok = False
        if kind in ("diameter", "pcd"):
            ok = (
                _match_close(fval, geom["cyl_diams"]) is not None
                or _match_close(fval, geom["pcds"], abs_tol=1.0, rel_tol=0.03) is not None
            )
        elif kind == "radius":
            ok = _match_close(fval, geom["radii"]) is not None
        elif kind == "thread":
            ok = _match_close(fval, geom["thread_nominals"]) is not None or any(
                0.78 * fval <= d <= 1.03 * fval for d in geom["cyl_diams"]
            )
        elif kind == "square":
            tol = max(0.5, 0.02 * fval)
            ok = sum(1 for b in geom["bounds_mm"] if abs(b - fval) <= tol) >= 2
        else:
            ok = (
                _match_close(fval, geom["planar_spans"]) is not None
                or _match_close(fval, geom["cyl_diams"]) is not None
            )
        if ok:
            found += 1
    return {
        "labels_value_found_count": found,
        "labels_value_found_total": total,
        "labels_value_found_share": round(found / total, 4) if total > 0 else 1.0,
    }


def _vec_dot3(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    return float(a[0]) * float(b[0]) + float(a[1]) * float(b[1]) + float(a[2]) * float(b[2])


def _axis_idx_and_sign(vec: list[float] | tuple[float, ...]) -> tuple[int, float]:
    best_i = max((0, 1, 2), key=lambda i: abs(float(vec[i])))
    return best_i, (1.0 if float(vec[best_i]) >= 0 else -1.0)


async def run_verify_labels(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
) -> ToolEnvelope:
    """Verify ``ws.label_registry`` at its true 3D geometric place via R1.1 + labels.bind (R1.2).

    Labels without a sheet ``bbox_px`` or without a bound dimension/contour on their view
    are classified as ``non_measurable`` (``unbound_on_view``), never falsely confirmed.
    The legacy value-anywhere check is preserved separately as ``labels_value_found_*``.
    """
    import numpy as np
    from PIL import Image

    from app.ai.cad_agent.perception import bind_label_to_view
    from app.ai.cad_views.labels import parse_label

    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    geom = _extract_brep_geometry(rt)
    val_found = compute_labels_value_found(ws.label_registry, geom)

    # Ensure R1.1 sheet-wide reprojection is populated so we know (u_hat, d_hat, n_hat, origin)
    reproj_map = rec.kernel_summary.get("reprojection_by_view")
    if (
        (
            not isinstance(reproj_map, dict)
            or not any(
                isinstance(v, dict) and v.get("ok") and v.get("u_hat") for v in reproj_map.values()
            )
        )
        and ws.prepared_png
        and rt.get("candidate") is not None
    ):
        try:
            await run_verify_reproject_sheet(ws, build_id=rec.build_id)
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {str(exc)[:180]}"
            rec.kernel_summary["reprojection_error"] = err_msg
            ws.add_warning(f"verify.labels reprojection: {type(exc).__name__}: {str(exc)[:160]}")
    reproj_map = rec.kernel_summary.get("reprojection_by_view") or {}

    gray: np.ndarray | None = None
    if ws.prepared_png:
        gray = np.asarray(Image.open(io.BytesIO(ws.prepared_png)).convert("L"))

    solid_bb = geom.get("solid_bbox")
    solid_center = (
        [
            0.5 * (solid_bb[0] + solid_bb[3]),
            0.5 * (solid_bb[1] + solid_bb[4]),
            0.5 * (solid_bb[2] + solid_bb[5]),
        ]
        if solid_bb is not None
        else [0.0, 0.0, 0.0]
    )

    matched: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    non_measurable: list[dict[str, Any]] = []
    view_geom_cache: dict[tuple[str, int, int, int, int], Any] = {}

    for entry in ws.label_registry:
        if not isinstance(entry, dict):
            continue
        lid = str(entry.get("id") or "")
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        parsed = parse_label(text)
        kind = str(entry.get("kind") or parsed.kind or "unknown")
        val = entry.get("value")
        if val is None:
            val = parsed.value

        if (
            kind in ("roughness", "tolerance", "note", "material", "angle", "unknown")
            or val is None
        ):
            non_measurable.append(
                {"id": lid, "text": text, "kind": kind, "reason": "non_dimensional"}
            )
            continue

        fval = float(val)

        # R1.2: Require real view binding + R1.1 3D orientation; unbound -> non_measurable!
        if gray is None:
            non_measurable.append(
                {"id": lid, "text": text, "kind": kind, "reason": "missing_sheet_image"}
            )
            continue

        bind = bind_label_to_view(ws, gray, entry, view_geom_cache=view_geom_cache)
        if not bind.get("bound") or not isinstance(bind.get("best"), dict):
            non_measurable.append(
                {
                    "id": lid,
                    "text": text,
                    "kind": kind,
                    "view_id": bind.get("view_id") or entry.get("view_id"),
                    "reason": str(bind.get("reason") or "unbound_on_view"),
                }
            )
            continue

        vid = str(bind["view_id"])
        best_b = bind["best"]
        v_align = reproj_map.get(vid) if isinstance(reproj_map, dict) else None
        if not (
            isinstance(v_align, dict)
            and v_align.get("ok")
            and v_align.get("u_hat")
            and v_align.get("d_hat")
            and v_align.get("n_hat")
            and v_align.get("origin_xy")
            and v_align.get("px_per_mm")
        ):
            non_measurable.append(
                {
                    "id": lid,
                    "text": text,
                    "kind": kind,
                    "view_id": vid,
                    "reason": "view_not_aligned_in_3d",
                }
            )
            continue

        u_hat = [float(x) for x in v_align["u_hat"]]
        d_hat = [float(x) for x in v_align["d_hat"]]
        n_hat = [float(x) for x in v_align["n_hat"]]
        ox_px, oy_px = float(v_align["origin_xy"][0]), float(v_align["origin_xy"][1])
        px_per_mm = float(v_align["px_per_mm"])
        orient = str(best_b.get("orientation") or "")

        found_on: str | None = None
        matched_val: float | None = None
        val_tol = max(0.6, 0.025 * fval)

        if kind in ("diameter", "pcd", "radius", "thread"):
            target_d = 2.0 * fval if kind == "radius" else fval
            if orient == "planar_circle" and best_b.get("center_px"):
                # Bound to a circle at (cx_px, cy_px) in the view's (u_hat, d_hat) plane
                du_mm = (float(best_b["center_px"][0]) - ox_px) / px_per_mm
                dv_mm = (float(best_b["center_px"][1]) - oy_px) / px_per_mm
                pos_tol = max(3.0, 0.06 * max(geom["bounds_mm"] or [50.0]))

                # Check cylindrical faces whose axis is collinear with view normal n_hat
                for cf in geom["cyl_faces"]:
                    c_ax = cf.get("axis")
                    c_pos = cf.get("center")
                    c_d = float(cf.get("diameter_mm") or 0.0)
                    if not c_ax or not c_pos:
                        continue
                    if abs(_vec_dot3(c_ax, n_hat)) < 0.85:
                        continue
                    rel = [c_pos[i] - solid_center[i] for i in range(3)]
                    cu = _vec_dot3(rel, u_hat)
                    cv = _vec_dot3(rel, d_hat)
                    if math.hypot(cu - du_mm, cv - dv_mm) <= pos_tol:
                        if kind == "thread" and 0.78 * fval <= c_d <= 1.03 * fval:
                            found_on = "thread_cylinder_at_place"
                            matched_val = c_d
                            break
                        if abs(c_d - target_d) <= val_tol:
                            found_on = "cylinder_at_place"
                            matched_val = 0.5 * c_d if kind == "radius" else c_d
                            break

                # Check bolt-circle PCD groups aligned with n_hat at this view center
                if found_on is None and kind in ("diameter", "pcd"):
                    for pg in geom["pcd_groups"]:
                        if abs(_vec_dot3(pg["axis"], n_hat)) < 0.85:
                            continue
                        rel = [pg["center"][i] - solid_center[i] for i in range(3)]
                        cu = _vec_dot3(rel, u_hat)
                        cv = _vec_dot3(rel, d_hat)
                        if math.hypot(cu - du_mm, cv - dv_mm) <= pos_tol and abs(
                            float(pg["pcd_mm"]) - fval
                        ) <= max(1.2, 0.03 * fval):
                            found_on = "bolt_circle_pcd_at_place"
                            matched_val = float(pg["pcd_mm"])
                            break
            elif orient in ("horizontal", "vertical") and best_b.get("span_px"):
                # Diameter measured across a side/section view along dir_vec
                dir_vec = u_hat if orient == "horizontal" else d_hat
                ax_vec = d_hat if orient == "horizontal" else u_hat
                a_px, b_px = float(best_b["span_px"][0]), float(best_b["span_px"][1])
                rc_px = float(
                    best_b.get("line_coord_px") or (oy_px if orient == "horizontal" else ox_px)
                )
                mid_dir_mm = (
                    0.5 * (a_px + b_px) - (ox_px if orient == "horizontal" else oy_px)
                ) / px_per_mm
                pos_tol = max(3.5, 0.08 * max(geom["bounds_mm"] or [50.0]))
                for cf in geom["cyl_faces"]:
                    c_ax = cf.get("axis")
                    c_pos = cf.get("center")
                    c_d = float(cf.get("diameter_mm") or 0.0)
                    if not c_ax or not c_pos:
                        continue
                    # Cylinder axis must be perpendicular to both viewing normal and diameter direction
                    if abs(_vec_dot3(c_ax, ax_vec)) < 0.85:
                        continue
                    rel = [c_pos[i] - solid_center[i] for i in range(3)]
                    c_dir = _vec_dot3(rel, dir_vec)
                    if abs(c_dir - mid_dir_mm) <= pos_tol:
                        if kind == "thread" and 0.78 * fval <= c_d <= 1.03 * fval:
                            found_on = "thread_cylinder_at_place"
                            matched_val = c_d
                            break
                        if abs(c_d - target_d) <= val_tol:
                            found_on = "cylinder_span_at_place"
                            matched_val = 0.5 * c_d if kind == "radius" else c_d
                            break
                _ = rc_px
        else:
            # Linear / thickness / chamfer / square along bound direction (u_hat or d_hat)
            if orient in ("horizontal", "vertical") and best_b.get("span_px"):
                dir_vec = u_hat if orient == "horizontal" else d_hat
                ax_i, ax_sign = _axis_idx_and_sign(dir_vec)
                a_px, b_px = float(best_b["span_px"][0]), float(best_b["span_px"][1])
                ref_px = ox_px if orient == "horizontal" else oy_px
                c1_mm = solid_center[ax_i] + ax_sign * ((a_px - ref_px) / px_per_mm)
                c2_mm = solid_center[ax_i] + ax_sign * ((b_px - ref_px) / px_per_mm)
                lo_mm, hi_mm = min(c1_mm, c2_mm), max(c1_mm, c2_mm)
                ax_extent = (
                    (solid_bb[ax_i + 3] - solid_bb[ax_i])
                    if solid_bb is not None
                    else max(geom["bounds_mm"] or [50.0])
                )
                pos_tol = max(2.5, 0.06 * ax_extent)

                # Candidate 3D coordinates along ax_i from planar faces + cylinder silhouette bounds
                coords_ax = list(geom["plane_coords"].get(ax_i) or [])
                for cf in geom["cyl_faces"]:
                    cbb = cf.get("bbox")
                    if cbb and len(cbb) == 6:
                        coords_ax.extend([cbb[ax_i], cbb[ax_i + 3]])
                coords_ax = sorted(set(round(c, 3) for c in coords_ax))

                hit_lo = [c for c in coords_ax if abs(c - lo_mm) <= pos_tol]
                hit_hi = [c for c in coords_ax if abs(c - hi_mm) <= pos_tol]
                best_pair_err = val_tol + 1.0
                for cl in hit_lo:
                    for ch in hit_hi:
                        span = abs(ch - cl)
                        err_v = abs(span - fval)
                        if err_v <= val_tol and err_v < best_pair_err:
                            best_pair_err = err_v
                            found_on = f"faces_at_place_axis_{'xyz'[ax_i]}"
                            matched_val = round(span, 3)

        item = {
            "id": lid,
            "text": text,
            "kind": kind,
            "value": fval,
            "view_id": vid,
            "bbox_px": entry.get("bbox_px"),
            "bound_orientation": orient,
        }
        if found_on is not None:
            item["matched_on"] = found_on
            item["matched_value_mm"] = matched_val
            matched.append(item)
        else:
            item["reason"] = (
                f"На виде {vid} в привязанном месте нет цилиндра/отверстия {text}"
                if kind in ("diameter", "pcd", "radius", "thread")
                else f"На виде {vid} в привязанном месте нет пары граней с размером {text}"
            )
            missed.append(item)

    measurable_total = len(matched) + len(missed)
    label_share = (len(matched) / measurable_total) if measurable_total > 0 else 1.0
    data = {
        "build_id": rec.build_id,
        "registry_len": len(ws.label_registry),
        "measurable_total": measurable_total,
        "matched_count": len(matched),
        "missed_count": len(missed),
        "non_measurable_count": len(non_measurable),
        "label_share": round(label_share, 4),
        "labels_value_found_count": val_found["labels_value_found_count"],
        "labels_value_found_total": val_found["labels_value_found_total"],
        "labels_value_found_share": val_found["labels_value_found_share"],
        "matched": matched,
        "missed": missed,
        "non_measurable": non_measurable,
        "brep_cyl_diameters_mm": geom["cyl_diams"],
        "brep_bounds_mm": geom["bounds_mm"],
    }
    rec.kernel_summary["label_verification"] = data
    data["deterministic_score"] = _update_deterministic_score(ws, rec)

    warnings = ["no_bound_measurable_labels"] if measurable_total == 0 else []
    return ToolEnvelope(
        ok=True,
        summary=(
            f"Проверка надписей по месту ({rec.build_id}): подтверждено {len(matched)}/{measurable_total} "
            f"({label_share:.0%}), пропущено {len(missed)}, неизмеримых/без привязки {len(non_measurable)}; "
            f"чисел найдено в целом (labels_value_found): {val_found['labels_value_found_share']:.0%}."
        ),
        data=data,
        warnings=warnings,
    )


def _is_critical_discrepancy(msg: str) -> bool:
    """R1.3: only 'КРИТИЧНО' (or invalid solid/zero volume) are blockers; 'ВНИМАНИЕ' is a warning."""
    low = msg.lower()
    if "критично" in low:
        return True
    if "внимание" in low:
        return False
    return True


async def run_verify_envelope(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
) -> ToolEnvelope:
    """Check solid validity, bounding envelope, and separate critical vs warning discrepancies (R1.3)."""
    from app.ai.cad_api_constructor.pipeline import compute_hard_discrepancies

    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    summary = rt.get("brep_summary") or {}
    solid_count = int(summary.get("solid_count") or 0)
    volume_mm3 = float(summary.get("volume_mm3") or 0.0)
    bounds_mm = list(summary.get("bounds_mm") or [])

    lv = rec.kernel_summary.get("label_verification")
    if not isinstance(lv, dict):
        lv_env = await run_verify_labels(ws, build_id=rec.build_id)
        lv = lv_env.data if lv_env.ok else {}

    extracted_labels = [
        str(e.get("text") or "") for e in ws.label_registry if isinstance(e, dict) and e.get("text")
    ]
    cov_dict = {
        "matched": [m.get("text") for m in (lv.get("matched") or [])],
        "missing": [m.get("text") for m in (lv.get("missed") or [])],
    }
    raw_disc = compute_hard_discrepancies(
        summary,
        cov_dict,
        extracted_labels=extracted_labels,
        part_info=rt.get("part_info") or ws.seed_passport,
        merged_notes="\n".join(extracted_labels),
    )
    reproj_map = rec.kernel_summary.get("reprojection_by_view")
    reproj_all_ok = bool(
        isinstance(reproj_map, dict)
        and reproj_map
        and all(
            isinstance(v, dict)
            and v.get("ok")
            and v.get("extent_ok") is not False
            and float(v.get("body_supported") or 0.0) >= 0.70
            for v in reproj_map.values()
        )
    )
    critical_disc: list[str] = []
    warn_disc: list[str] = []
    if solid_count != 1:
        critical_disc.append(f"КРИТИЧНО: некорректное число твёрдых тел: {solid_count}")
    if volume_mm3 <= 0.0:
        critical_disc.append("КРИТИЧНО: нулевой объём 3D-модели")
    for item in raw_disc:
        txt = str(item).strip()
        if not txt:
            continue
        if reproj_all_ok and "превышение полной длины детали" in txt.lower():
            warn_disc.append(f"ВНИМАНИЕ (габарит подтверждён перепроекцией видов): {txt}")
        elif _is_critical_discrepancy(txt):
            critical_disc.append(txt)
        else:
            warn_disc.append(txt)

    env_data = {
        "ok": solid_count == 1 and volume_mm3 > 0.0 and len(critical_disc) == 0,
        "build_id": rec.build_id,
        "solid_count": solid_count,
        "volume_mm3": round(volume_mm3, 2),
        "bounds_mm": bounds_mm,
        "hard_discrepancies": critical_disc,
        "critical_discrepancies": critical_disc,
        "warnings": warn_disc,
    }
    rec.kernel_summary["envelope_verification"] = env_data
    env_data["deterministic_score"] = _update_deterministic_score(ws, rec)

    return ToolEnvelope(
        ok=True,
        summary=(
            f"Габариты {rec.build_id}: bounds={bounds_mm} мм, solids={solid_count}, "
            f"критичных расхождений={len(critical_disc)}, предупреждений={len(warn_disc)}."
        ),
        data=env_data,
        warnings=["hard_discrepancies"]
        if critical_disc
        else (["envelope_warnings"] if warn_disc else []),
    )


async def run_verify_mass(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
    material: str | None = None,
    stamp_mass_kg: float | None = None,
) -> ToolEnvelope:
    """Compute part mass from B-Rep volume and material density, comparing with title block."""
    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    summary = rt.get("brep_summary") or {}
    volume_mm3 = float(summary.get("volume_mm3") or 0.0)
    mat_str = (
        material or (rt.get("part_info") or {}).get("material") or ws.seed_passport.get("material")
    )
    density, mat_label, density_guessed = resolve_material_density(mat_str)
    computed_kg = volume_mm3 * 1e-6 * density

    ref_mass = stamp_mass_kg
    if ref_mass is None:
        raw_m = (rt.get("part_info") or {}).get("mass_kg") or ws.seed_passport.get("mass_kg")
        if isinstance(raw_m, (int, float)) and raw_m > 0:
            ref_mass = float(raw_m)

    rel_err: float | None = None
    within_15pct: bool | None = None
    if ref_mass is not None and ref_mass > 0:
        rel_err = abs(computed_kg - ref_mass) / ref_mass
        within_15pct = rel_err <= 0.15

    data = {
        "build_id": rec.build_id,
        "volume_mm3": round(volume_mm3, 2),
        "material": mat_label,
        "density_g_cm3": density,
        "density_guessed": density_guessed,
        "computed_mass_kg": round(computed_kg, 4),
        "stamp_mass_kg": round(ref_mass, 4) if ref_mass is not None else None,
        "rel_error": round(rel_err, 4) if rel_err is not None else None,
        "within_15pct": within_15pct,
    }
    rec.kernel_summary["mass_verification"] = data

    if within_15pct is not None:
        msg = (
            f"Масса {rec.build_id}: {computed_kg:.3f} кг vs штамп {ref_mass:.3f} кг "
            f"(отклонение {rel_err:.1%}, {'OK' if within_15pct else 'ВНЕ ДОПУСКА 15%'})."
        )
    else:
        msg = f"Масса {rec.build_id}: {computed_kg:.3f} кг ({mat_label}, ρ={density} г/см³); масса в штампе не указана."

    return ToolEnvelope(
        ok=True,
        summary=msg,
        data=data,
        warnings=["mass_mismatch"] if within_15pct is False else [],
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


class _VerifyReprojectArgs(BaseModel):
    build_id: str | None = Field(default=None, description="ID сборки (по умолчанию текущая)")
    view_id: str | None = Field(default=None, description="ID вида из view_registry")
    projection: str | None = Field(
        default=None,
        description="Необязательное имя проекции (ortho_xy, ortho_xz, ortho_yz, front, side)",
    )
    include_hidden: bool = Field(
        default=False, description="Включить невидимые (штриховые) линии модели в перепроекцию"
    )


class _VerifyBuildArgs(BaseModel):
    build_id: str | None = Field(default=None, description="ID сборки (по умолчанию текущая)")


class _VerifyMassArgs(BaseModel):
    build_id: str | None = Field(default=None, description="ID сборки (по умолчанию текущая)")
    material: str | None = Field(
        default=None, description="Материал из штампа (например, Сталь 45, Д16)"
    )
    stamp_mass_kg: float | None = Field(default=None, gt=0.0, description="Масса из штампа, кг")


async def _handle_verify_reproject(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _VerifyReprojectArgs)
    return await run_verify_reproject(
        ws,
        build_id=args.build_id,
        view_id=args.view_id,
        projection_name=args.projection,
        include_hidden=args.include_hidden,
    )


async def _handle_verify_labels(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _VerifyBuildArgs)
    return await run_verify_labels(ws, build_id=args.build_id)


async def _handle_verify_envelope(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _VerifyBuildArgs)
    return await run_verify_envelope(ws, build_id=args.build_id)


def _norm_sheet_token(text: str) -> str:
    s = " ".join(str(text or "").split())
    for ch in ("⌀", "Ф", "ф", "Φ", "φ", "ø", "Ø"):
        s = s.replace(ch, "Ø")
    s = s.replace(",", ".").replace("×", "x").replace("Х", "x").replace("х", "x")
    return s.lower()


def _extract_numeric_tokens(text: str) -> list[float]:
    import re

    out: list[float] = []
    norm = _norm_sheet_token(text)
    for m in re.finditer(r"(?<![a-z0-9_])(\d+(?:\.\d+)?)(?![a-z0-9_])", norm):
        try:
            v = float(m.group(1))
            if v > 0:
                out.append(v)
        except ValueError as exc:
            logger.debug("numeric_token_parse_failed", token=m.group(1), error=str(exc)[:80])
    return out


def _canonical_view_role(
    role: str | None, *, has_hatch: bool = False, is_section: bool = False
) -> str | None:
    r = str(role or "").strip().lower()
    if is_section or has_hatch or "section" in r or r in ("cut", "разрез", "сечение"):
        return "section"
    if r in ("front", "main", "главный", "ortho_xz"):
        return "front"
    if r in ("top", "plan", "сверху", "ortho_xy"):
        return "top"
    if r in ("side", "left", "right", "сбоку", "слева", "справа", "ortho_yz"):
        return "side"
    if r in ("iso", "isometric", "axonometric"):
        return "iso"
    if r in ("auxiliary", "local", "detail", "выносной"):
        return "auxiliary"
    return None


def compare_generated_sheet_to_source(
    sheet_ir: Any,
    *,
    label_registry: list[dict[str, Any]],
    source_views: list[dict[str, Any]],
    built_views: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare a generated ESKD `CadIR` sheet against the source drawing (P7.3 / B6).

    Returns:
      - missing source labels (from ``LabelRegistry`` with ``origin == "label"``)
      - missing source views / sections (orthographic & section views without an analogue)
    """
    entities = list(getattr(sheet_ir, "entities", None) or [])
    built_texts_norm: list[str] = []
    built_numbers: list[float] = []
    for ent in entities:
        ekind = getattr(ent, "type", None) or getattr(ent, "kind", None)
        if ekind == "dimension":
            lbl = getattr(ent, "text", None) or getattr(ent, "label", None) or ""
            val = (
                getattr(ent, "value_mm", None)
                if getattr(ent, "value_mm", None) is not None
                else getattr(ent, "value", None)
            )
            if lbl:
                built_texts_norm.append(_norm_sheet_token(lbl))
                built_numbers.extend(_extract_numeric_tokens(lbl))
            if isinstance(val, (int, float)) and val > 0:
                built_numbers.append(float(val))
                built_texts_norm.append(f"{float(val):g}")
        elif ekind == "text":
            txt = getattr(ent, "text", None) or ""
            if txt:
                built_texts_norm.append(_norm_sheet_token(txt))
                built_numbers.extend(_extract_numeric_tokens(txt))

    joined_built = "\n".join(built_texts_norm)

    # 1. Source labels check
    checkable_kinds = {
        "diameter",
        "linear",
        "thickness",
        "square",
        "radius",
        "chamfer",
        "thread",
        "pcd",
        "angle",
        "roughness",
        "tolerance",
    }
    matched_labels: list[str] = []
    missing_labels: list[dict[str, Any]] = []
    seen_lbl: set[str] = set()
    for entry in label_registry or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("origin") or "label") != "label":
            continue
        raw_text = str(entry.get("text") or "").strip()
        if not raw_text:
            continue
        kind = str(entry.get("kind") or "").lower()
        val_raw = entry.get("value_mm") if entry.get("value_mm") is not None else entry.get("value")
        val_f = float(val_raw) if isinstance(val_raw, (int, float)) and float(val_raw) > 0 else None
        if kind and kind not in checkable_kinds and val_f is None:
            continue
        norm = _norm_sheet_token(raw_text)
        if norm in seen_lbl:
            continue
        seen_lbl.add(norm)

        found = norm in joined_built
        if not found and val_f is not None:
            tol = max(0.25, 0.015 * val_f)
            found = any(abs(bn - val_f) <= tol for bn in built_numbers)
        if found:
            matched_labels.append(raw_text)
        else:
            missing_labels.append(
                {
                    "id": str(entry.get("id") or ""),
                    "text": raw_text,
                    "kind": kind or "unknown",
                    "value": val_f,
                    "view_id": entry.get("view_id"),
                }
            )

    total_labels = len(matched_labels) + len(missing_labels)
    label_cov = round(len(matched_labels) / total_labels, 4) if total_labels > 0 else 1.0

    # 2. Source views / sections check
    built_roles: set[str] = set()
    for bv in built_views or []:
        if isinstance(bv, dict):
            cr = _canonical_view_role(
                bv.get("kind") or bv.get("role"),
                has_hatch=bool(bv.get("has_hatch")),
                is_section=bool(bv.get("is_section")),
            )
            if cr:
                built_roles.add(cr)
        elif isinstance(bv, str):
            cr = _canonical_view_role(bv)
            if cr:
                built_roles.add(cr)
    if not built_roles:
        # Fallback: infer from CadIR view_id / hatch entities
        has_hatch_ir = any(
            (getattr(e, "type", None) or getattr(e, "kind", None)) == "hatch" for e in entities
        )
        if has_hatch_ir:
            built_roles.add("section")
        if entities:
            built_roles.add("front")

    missing_views: list[dict[str, Any]] = []
    matched_views = 0
    seen_src_roles: set[tuple[str, str]] = set()
    for idx, sv in enumerate(source_views or [], start=1):
        if not isinstance(sv, dict):
            continue
        vid = str(sv.get("view_id") or sv.get("id") or f"v{idx}")
        has_hatch = bool(sv.get("has_hatch"))
        cr = _canonical_view_role(sv.get("role") or sv.get("kind"), has_hatch=has_hatch)
        if cr is None:
            continue
        rkey = (vid, cr)
        if rkey in seen_src_roles:
            continue
        seen_src_roles.add(rkey)
        if cr in built_roles or (cr == "front" and "section" in built_roles):
            matched_views += 1
        else:
            missing_views.append(
                {
                    "view_id": vid,
                    "role": cr,
                    "has_hatch": has_hatch,
                    "reason": (
                        "На исходном листе есть разрез/сечение, на построенном листе аналог отсутствует"
                        if cr == "section"
                        else f"На исходном листе есть вид ({cr}), на построенном листе аналог отсутствует"
                    ),
                }
            )

    total_views = matched_views + len(missing_views)
    return {
        "ok": len(missing_labels) == 0 and len(missing_views) == 0,
        "matched_labels_count": len(matched_labels),
        "total_source_labels": total_labels,
        "label_coverage_share": label_cov,
        "missing_labels": missing_labels[:40],
        "matched_views_count": matched_views,
        "total_source_views": total_views,
        "missing_views": missing_views,
        "built_view_roles": sorted(built_roles),
    }


async def run_verify_sheet_compare(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
) -> ToolEnvelope:
    """Build ESKD sheet from the current 3D solid and compare its labels/views with the source."""
    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    cand = rt.get("candidate")
    kr = dict(rt.get("kernel_report") or {})
    if cand is None:
        return ToolEnvelope(
            ok=False,
            summary="Нет скомпилированного FeatureTreeCandidate",
            warnings=["missing_candidate"],
        )

    from app.ai.cad_ir.sheet_from_solid import build_sheet_from_solid

    spec: dict[str, Any] = {
        "schema_version": 1,
        "part": str(
            (rt.get("part_info") or {}).get("name") or ws.seed_passport.get("name") or "Деталь"
        ),
        "engine": rec.engine,
        "label_registry": list(ws.label_registry or []),
        "label_verification": dict(rec.kernel_summary.get("label_verification") or {}),
        "regions": [v.to_dict() for v in ws.view_registry],
        "title_block": dict(ws.seed_passport or {}),
    }
    try:
        sheet = await build_sheet_from_solid(
            cand,
            spec,
            kr,
            geometry_only=False,
            true_orientation=True,
        )
    except Exception as exc:  # noqa: BLE001
        return ToolEnvelope(
            ok=False,
            summary=f"Не удалось построить лист ЕСКД для сравнения: {exc}",
            warnings=["sheet_build_failed"],
        )

    cmp = compare_generated_sheet_to_source(
        sheet.ir,
        label_registry=list(ws.label_registry or []),
        source_views=[v.to_dict() for v in ws.view_registry],
        built_views=list(sheet.plan.views or []),
    )
    rec.kernel_summary["sheet_compare"] = cmp
    return ToolEnvelope(
        ok=True,
        summary=(
            f"Сравнение листа ЕСКД ({rec.build_id}): надписи "
            f"{cmp['matched_labels_count']}/{cmp['total_source_labels']} "
            f"({cmp['label_coverage_share']:.0%}), пропущено видов/разрезов: {len(cmp['missing_views'])}."
        ),
        data=cmp,
        warnings=(
            ["missing_sheet_items"] if (cmp["missing_labels"] or cmp["missing_views"]) else []
        ),
    )


async def _handle_verify_mass(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _VerifyMassArgs)
    return await run_verify_mass(
        ws,
        build_id=args.build_id,
        material=args.material,
        stamp_mass_kg=args.stamp_mass_kg,
    )


async def _handle_verify_sheet_compare(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _VerifyBuildArgs)
    return await run_verify_sheet_compare(ws, build_id=args.build_id)


def register_verify_tools(registry: CadToolRegistry) -> None:
    """Register P4.3 and P4.4 deterministic verification tools."""
    registry.register(
        CadToolDef(
            name="verify.reproject",
            description=(
                "Спроецировать 3D-модель (B-Rep) на вид чертежа и вернуть метрики "
                "body_supported/sheet_explained, рамки лишних/пропущенных зон и наложение PNG."
            ),
            args_model=_VerifyReprojectArgs,
            handler=_handle_verify_reproject,
            cost_class="kernel",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.labels",
            description=(
                "Проверить все надписи реестра на своём геометрическом месте в B-Rep "
                "(диаметры — только по цилиндрическим граням/отверстиям/PCD, линейные — по граням/габаритам)."
            ),
            args_model=_VerifyBuildArgs,
            handler=_handle_verify_labels,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.envelope",
            description="Проверить валидность твёрдого тела, габариты и жёсткие расхождения с надписями.",
            args_model=_VerifyBuildArgs,
            handler=_handle_verify_envelope,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.mass",
            description="Рассчитать массу 3D-модели по объёму и плотности материала и сравнить со штампом.",
            args_model=_VerifyMassArgs,
            handler=_handle_verify_mass,
            cost_class="cheap",
        )
    )
    registry.register(
        CadToolDef(
            name="verify.sheet_compare",
            description=(
                "Сравнить построенный лист ЕСКД с исходным чертежом: надписи исходника, "
                "отсутствующие на листе, и виды/разрезы без аналога."
            ),
            args_model=_VerifyBuildArgs,
            handler=_handle_verify_sheet_compare,
            cost_class="kernel",
        )
    )
