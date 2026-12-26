"""Deterministic geometric verification tools (P4.3, P4.4) for the CAD digitization agent.

All verification functions operate purely on compiled B-Rep artifacts and the prepared
drawing sheet — never trusting model self-certification. Both tool handlers and the
final deterministic arbiter call the same underlying ``run_verify_*`` coroutines.
"""

from __future__ import annotations

import io
import math
from typing import Any

from pydantic import BaseModel, Field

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
    ks = rec.kernel_summary or {}
    if not rec.ok or int(ks.get("solid_count") or 0) != 1:
        rec.deterministic_score = 0.0
        return 0.0

    score = 0.15
    lv = ks.get("label_verification")
    if isinstance(lv, dict) and lv.get("measurable_total", 0) > 0:
        score += 0.35 * float(lv.get("label_share") or 0.0)
    reproj_map = ks.get("reprojection_by_view")
    if isinstance(reproj_map, dict) and reproj_map:
        f1s = [
            float(v.get("f1") or 0.0)
            for v in reproj_map.values()
            if isinstance(v, dict) and v.get("ok")
        ]
        if f1s:
            score += 0.45 * (sum(f1s) / len(f1s))
    env = ks.get("envelope_verification")
    if isinstance(env, dict) and env.get("ok") and not env.get("hard_discrepancies"):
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
) -> Any:
    import cv2
    import numpy as np

    h, w = shape
    mask = np.zeros((h, w), dtype=np.uint8)
    u0, v0 = origin_uv
    x0, y0 = origin_xy
    for poly in polylines:
        arr = np.array(
            [
                [
                    int(round(x0 + (u - u0) * px_per_mm)),
                    int(round(y0 + (v - v0) * px_per_mm)),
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


def _views_to_try(projection_name: str | None) -> tuple[str, ...]:
    if projection_name:
        return (projection_name,)
    return ("ortho_xy", "ortho_xz", "ortho_yz", "front", "side")


async def run_verify_reproject(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
    view_id: str | None = None,
    projection_name: str | None = None,
    include_hidden: bool = False,
) -> ToolEnvelope:
    """Project arbitrary B-Rep candidate onto a sheet view and score contour match."""
    import cv2
    import numpy as np
    from PIL import Image

    from app.ai.cad_views.extrude_body import main_line_mask
    from app.ai.cad_views.reprojection import _score_and_overlay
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

    view = _pick_target_view(ws, view_id)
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
        return ToolEnvelope(
            ok=False,
            summary=f"Пустой вырез вида {view.view_id}.",
            warnings=["empty_view_crop"],
        )

    _ink, sheet_main, line_px = main_line_mask(crop)
    line_px = max(2.0, float(line_px))
    tol_px = max(2.2 * line_px, 4.5)
    ys, xs = np.nonzero(sheet_main > 0)
    if not ys.size:
        return ToolEnvelope(
            ok=False,
            summary=f"На виде {view.view_id} не найдены основные линии контура.",
            warnings=["no_sheet_lines"],
        )

    sx0, sx1 = float(xs.min()), float(xs.max())
    sy0, sy1 = float(ys.min()), float(ys.max())
    sheet_w = max(1.0, sx1 - sx0)
    sheet_h = max(1.0, sy1 - sy0)
    sheet_cx = 0.5 * (sx0 + sx1)
    sheet_cy = 0.5 * (sy0 + sy1)

    proj_views = await cad_kernel.project_candidate(candidate, views=_views_to_try(projection_name))
    if not proj_views:
        return ToolEnvelope(
            ok=False,
            summary="cad-kernel не вернул проекций модели.",
            warnings=["project_unavailable"],
        )

    thickness = max(2, int(round(line_px)))
    inv_sheet = (1 - (sheet_main > 0).astype(np.uint8)) * 255
    dist_to_sheet = cv2.distanceTransform(inv_sheet, cv2.DIST_L2, 3)

    best_cfg: dict[str, Any] | None = None
    rot_options = (0,) if projection_name else (0, 1)
    flip_options = (False, True)

    for pname, pdata in proj_views.items():
        if not isinstance(pdata, dict):
            continue
        prims = list(pdata.get("visible") or [])
        if include_hidden:
            prims.extend(pdata.get("hidden") or [])
        if not prims:
            continue
        for rot90 in rot_options:
            for flip_v in flip_options:
                polylines, (umin, vmin, umax, vmax) = _transform_primitives(
                    prims, rot90=rot90, flip_v=flip_v
                )
                pw = max(1e-3, umax - umin)
                ph = max(1e-3, vmax - vmin)
                if view.scale and view.scale > 0:
                    base_px_per_mm = 1.0 / float(view.scale)
                    scale_mults: tuple[float, ...] = (1.0,)
                else:
                    base_px_per_mm = min(sheet_w / pw, sheet_h / ph)
                    scale_mults = (0.60, 0.70, 0.80, 0.90, 1.00)
                if base_px_per_mm <= 0:
                    continue

                # Center projected bbox on sheet_main bbox
                proj_cx = 0.5 * (umin + umax)
                proj_cy = 0.5 * (vmin + vmax)
                ar_sheet = sheet_w / sheet_h
                ar_proj = pw / ph
                ar_ratio = min(ar_sheet / ar_proj, ar_proj / ar_sheet)
                for sm in scale_mults:
                    px_per_mm = base_px_per_mm * sm
                    base_mask = _rasterize_polylines(
                        crop.shape,
                        polylines,
                        origin_uv=(proj_cx, proj_cy),
                        origin_xy=(sheet_cx, sheet_cy),
                        px_per_mm=px_per_mm,
                        thickness=thickness,
                    )
                    pts = base_mask > 0
                    if not pts.any():
                        continue
                    supp = float((dist_to_sheet[pts] <= tol_px).mean())
                    # Aspect ratio agreement bonus to break ties between orthogonal views
                    rough = supp * (0.75 + 0.25 * ar_ratio)
                    if best_cfg is None or rough > best_cfg["rough"]:
                        best_cfg = {
                            "rough": rough,
                            "pname": pname,
                            "rot90": rot90,
                            "flip_v": flip_v,
                            "polylines": polylines,
                            "proj_c": (proj_cx, proj_cy),
                            "px_per_mm": px_per_mm,
                        }

    if best_cfg is None:
        return ToolEnvelope(
            ok=False,
            summary="Проекция модели оказалась пустой.",
            warnings=["empty_projection"],
        )

    # Fine translation alignment (coarse step 4 px, then fine step 1 px)
    best_dx, best_dy = 0.0, 0.0
    best_f1 = -1.0
    best_eval: tuple[float, float, bytes | None, list[list[int]], list[list[int]]] | None = None

    def _eval_shift(
        dx: float, dy: float, render: bool
    ) -> tuple[float, tuple[float, float, bytes | None, list[list[int]], list[list[int]]]]:
        mask = _rasterize_polylines(
            crop.shape,
            best_cfg["polylines"],
            origin_uv=best_cfg["proj_c"],
            origin_xy=(sheet_cx + dx, sheet_cy + dy),
            px_per_mm=best_cfg["px_per_mm"],
            thickness=thickness,
        )
        res = _score_and_overlay(
            crop,
            sheet_main,
            mask,
            tol_px,
            render_overlay=render,
            offset=(cx0, cy0),
        )
        bs, se = res[0], res[1]
        f1 = (2.0 * bs * se / (bs + se)) if (bs + se) > 1e-6 else 0.0
        return f1, res

    for step, radius in ((4, 12), (1, 3)):
        cx_shift, cy_shift = best_dx, best_dy
        for dx in range(-radius, radius + 1, step):
            for dy in range(-radius, radius + 1, step):
                f1, res = _eval_shift(cx_shift + dx, cy_shift + dy, render=False)
                if f1 > best_f1:
                    best_f1 = f1
                    best_dx = cx_shift + dx
                    best_dy = cy_shift + dy
                    best_eval = res

    best_f1, best_eval = _eval_shift(best_dx, best_dy, render=True)
    body_supported, sheet_explained, overlay_png, extra_boxes, missed_boxes = best_eval

    framed_b64: str | None = None
    if overlay_png:
        overlay_pil = Image.open(io.BytesIO(overlay_png)).convert("RGB")
        _framed_bytes, framed_b64 = render_coordinate_frame_png(
            overlay_pil,
            sheet_bbox=(cx0, cy0, cx1, cy1),
            max_side=1024,
            title=f"reproject {rec.build_id} -> {view.view_id}",
        )

    metrics = {
        "ok": True,
        "build_id": rec.build_id,
        "view_id": view.view_id,
        "projection": best_cfg["pname"],
        "rot90": best_cfg["rot90"],
        "flip_v": best_cfg["flip_v"],
        "scale_mm_per_px": round(1.0 / best_cfg["px_per_mm"], 5),
        "tol_px": round(tol_px, 2),
        "body_supported": round(float(body_supported), 4),
        "sheet_explained": round(float(sheet_explained), 4),
        "f1": round(float(best_f1), 4),
        "extra_body_boxes_px": extra_boxes,
        "missed_sheet_boxes_px": missed_boxes,
    }
    reproj_map = dict(rec.kernel_summary.get("reprojection_by_view") or {})
    reproj_map[view.view_id] = metrics
    rec.kernel_summary["reprojection_by_view"] = reproj_map
    new_score = _update_deterministic_score(ws, rec)
    metrics["deterministic_score"] = new_score

    return ToolEnvelope(
        ok=True,
        summary=(
            f"Перепроекция {rec.build_id} на {view.view_id} ({best_cfg['pname']}): "
            f"body_supported={body_supported:.1%}, sheet_explained={sheet_explained:.1%}, "
            f"F1={best_f1:.1%}, лишних зон={len(extra_boxes)}, пропущенных зон={len(missed_boxes)}."
        ),
        data=metrics,
        image_b64=framed_b64,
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

    faces_detail = list(meas.get("faces_detail") or [])
    cyl_faces: list[dict[str, Any]] = []
    radii: list[float] = [0.5 * d for d in cyl_diams]
    for f in faces_detail:
        if not isinstance(f, dict):
            continue
        ftype = str(f.get("type") or "")
        if ftype == "Cylinder" and f.get("diameter_mm"):
            d = float(f["diameter_mm"])
            cyl_diams.append(d)
            radii.append(0.5 * d)
            cyl_faces.append(f)
        elif f.get("radius_mm"):
            radii.append(float(f["radius_mm"]))

    # Detect bolt-circle PCDs from parallel cylindrical faces
    pcds: list[float] = []
    if len(cyl_faces) >= 2:
        centers = [
            f.get("center")
            for f in cyl_faces
            if isinstance(f.get("center"), list) and len(f["center"]) == 3
        ]
        if len(centers) >= 2:
            # Group by similar diameter (within 0.5 mm)
            groups: list[list[list[float]]] = []
            for f in cyl_faces:
                c = f.get("center")
                if not (isinstance(c, list) and len(c) == 3):
                    continue
                d = float(f.get("diameter_mm") or 0.0)
                placed = False
                for g in groups:
                    if abs(g[0][3] - d) <= 0.5:
                        g.append([float(c[0]), float(c[1]), float(c[2]), d])
                        placed = True
                        break
                if not placed:
                    groups.append([[float(c[0]), float(c[1]), float(c[2]), d]])
            for g in groups:
                if len(g) < 2:
                    continue
                # Check 2D projections (XY, XZ, YZ)
                for i, j in ((0, 1), (0, 2), (1, 2)):
                    mx = sum(p[i] for p in g) / len(g)
                    my = sum(p[j] for p in g) / len(g)
                    dists = [math.hypot(p[i] - mx, p[j] - my) for p in g]
                    r_mean = sum(dists) / len(dists)
                    if r_mean > 1.0 and all(
                        abs(r - r_mean) <= max(0.8, 0.03 * r_mean) for r in dists
                    ):
                        pcds.append(round(2.0 * r_mean, 3))

    bounds = [
        float(v)
        for v in (summary.get("bounds_mm") or [])
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    planar_spans: list[float] = list(bounds)
    planar_levels = summary.get("planar_levels_mm") or meas.get("planar_levels_mm") or {}
    if isinstance(planar_levels, dict):
        for axis_vals in planar_levels.values():
            if not isinstance(axis_vals, list):
                continue
            nums = sorted(float(x) for x in axis_vals if isinstance(x, (int, float)))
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
        "cyl_diams": sorted(set(round(d, 3) for d in cyl_diams)),
        "pcds": sorted(set(pcds)),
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


async def run_verify_labels(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
) -> ToolEnvelope:
    """Verify every label in ``ws.label_registry`` at its geometric place in the B-Rep."""
    from app.ai.cad_views.labels import parse_label

    rec, rt, err = await ensure_runtime_build(ws, build_id)
    if rec is None or rt is None:
        return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

    geom = _extract_brep_geometry(rt)
    matched: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    non_measurable: list[dict[str, Any]] = []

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
            non_measurable.append({"id": lid, "text": text, "kind": kind})
            continue

        fval = float(val)
        found_on: str | None = None
        matched_val: float | None = None

        if kind in ("diameter", "pcd"):
            # STRICT GEOMETRIC PLACE: must match a cylindrical face or bolt-circle PCD, NEVER a flat box edge!
            m_cyl = _match_close(fval, geom["cyl_diams"])
            if m_cyl is not None:
                found_on = "cylindrical_face"
                matched_val = m_cyl
            else:
                m_pcd = _match_close(fval, geom["pcds"], abs_tol=1.0, rel_tol=0.03)
                if m_pcd is not None:
                    found_on = "bolt_circle_pcd"
                    matched_val = m_pcd
        elif kind == "radius":
            m_rad = _match_close(fval, geom["radii"])
            if m_rad is not None:
                found_on = "curved_face_radius"
                matched_val = m_rad
        elif kind == "thread":
            m_th = _match_close(fval, geom["thread_nominals"])
            if m_th is not None:
                found_on = "cosmetic_thread"
                matched_val = m_th
            else:
                # Accept cylindrical face at major diameter or standard tap-drill (~0.78..1.03 * nominal)
                for d in geom["cyl_diams"]:
                    if 0.78 * fval <= d <= 1.03 * fval:
                        found_on = "thread_cylinder"
                        matched_val = d
                        break
        elif kind == "square":
            tol = max(0.5, 0.02 * fval)
            axes_hit = sum(1 for b in geom["bounds_mm"] if abs(b - fval) <= tol)
            if axes_hit >= 2:
                found_on = "square_bounds"
                matched_val = fval
        elif kind == "chamfer":
            m_step = _match_close(fval, geom["planar_spans"], abs_tol=0.5, rel_tol=0.05)
            if m_step is not None:
                found_on = "chamfer_step"
                matched_val = m_step
            else:
                non_measurable.append({"id": lid, "text": text, "kind": kind})
                continue
        else:
            # linear / thickness
            m_span = _match_close(fval, geom["planar_spans"])
            if m_span is not None:
                found_on = "planar_span"
                matched_val = m_span
            else:
                # For cylindrical parts, an outer diameter can also be written as a bare linear span
                m_cyl = _match_close(fval, geom["cyl_diams"])
                if m_cyl is not None:
                    found_on = "cylinder_span"
                    matched_val = m_cyl

        item = {
            "id": lid,
            "text": text,
            "kind": kind,
            "value": fval,
            "view_id": entry.get("view_id"),
            "bbox_px": entry.get("bbox_px"),
        }
        if found_on is not None:
            item["matched_on"] = found_on
            item["matched_value_mm"] = matched_val
            matched.append(item)
        else:
            item["reason"] = (
                "Нет цилиндрической грани/отверстия такого диаметра"
                if kind in ("diameter", "pcd")
                else f"Размер {text} не подтверждён геометрией B-Rep"
            )
            missed.append(item)

    measurable_total = len(matched) + len(missed)
    label_share = (len(matched) / measurable_total) if measurable_total > 0 else 1.0
    data = {
        "build_id": rec.build_id,
        "measurable_total": measurable_total,
        "matched_count": len(matched),
        "missed_count": len(missed),
        "non_measurable_count": len(non_measurable),
        "label_share": round(label_share, 4),
        "matched": matched,
        "missed": missed,
        "non_measurable": non_measurable,
        "brep_cyl_diameters_mm": geom["cyl_diams"],
        "brep_bounds_mm": geom["bounds_mm"],
    }
    rec.kernel_summary["label_verification"] = data
    data["deterministic_score"] = _update_deterministic_score(ws, rec)

    warnings = ["no_measurable_labels"] if measurable_total == 0 else []
    return ToolEnvelope(
        ok=True,
        summary=(
            f"Проверка надписей ({rec.build_id}): подтверждено {len(matched)}/{measurable_total} "
            f"({label_share:.0%}), пропущено {len(missed)}, неизмеримых {len(non_measurable)}."
        ),
        data=data,
        warnings=warnings,
    )


async def run_verify_envelope(
    ws: CadAgentWorkspace,
    *,
    build_id: str | None = None,
) -> ToolEnvelope:
    """Check solid validity, bounding envelope, and hard discrepancies vs labels."""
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
    hard_disc = compute_hard_discrepancies(
        summary,
        cov_dict,
        extracted_labels=extracted_labels,
        part_info=rt.get("part_info") or ws.seed_passport,
        merged_notes="\n".join(extracted_labels),
    )
    if solid_count != 1:
        hard_disc.insert(0, f"Некорректное число твёрдых тел: {solid_count}")
    if volume_mm3 <= 0.0:
        hard_disc.insert(0, "Нулевой объём 3D-модели")

    env_data = {
        "ok": solid_count == 1 and volume_mm3 > 0.0 and len(hard_disc) == 0,
        "build_id": rec.build_id,
        "solid_count": solid_count,
        "volume_mm3": round(volume_mm3, 2),
        "bounds_mm": bounds_mm,
        "hard_discrepancies": hard_disc,
    }
    rec.kernel_summary["envelope_verification"] = env_data
    env_data["deterministic_score"] = _update_deterministic_score(ws, rec)

    return ToolEnvelope(
        ok=True,
        summary=(
            f"Габариты {rec.build_id}: bounds={bounds_mm} мм, solids={solid_count}, "
            f"расхождений={len(hard_disc)}."
        ),
        data=env_data,
        warnings=["hard_discrepancies"] if hard_disc else [],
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
        except ValueError:
            pass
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
