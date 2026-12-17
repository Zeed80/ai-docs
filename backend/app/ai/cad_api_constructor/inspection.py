"""Orthographic visual audit rendering and B-Rep dimension coverage checks."""

from __future__ import annotations

import math
from typing import Any

from app.ai.cad_ir.feature_tree import FeatureTreeCandidate


def summarize_kernel_brep(
    candidate: FeatureTreeCandidate, kernel_report: dict[str, Any]
) -> dict[str, Any]:
    """Extract concise engineering measurements from FreeCAD B-Rep kernel report."""
    bounds = kernel_report.get("bounds_mm") or {}
    if isinstance(bounds, dict):
        bx = round(float(bounds.get("x") or 0.0), 2)
        by = round(float(bounds.get("y") or 0.0), 2)
        bz = round(float(bounds.get("z") or 0.0), 2)
    elif isinstance(bounds, (list, tuple)) and len(bounds) >= 3:
        bx, by, bz = (round(float(bounds[i] or 0.0), 2) for i in range(3))
    else:
        bx = by = bz = 0.0

    cyl_diameters: set[float] = set()
    for face in kernel_report.get("faces") or []:
        if not isinstance(face, dict):
            continue
        d = face.get("cylinder_diameter_mm")
        if isinstance(d, (int, float)) and d > 0:
            cyl_diameters.add(round(float(d), 2))
    for edge in kernel_report.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        d = edge.get("diameter_mm")
        if isinstance(d, (int, float)) and d > 0:
            cyl_diameters.add(round(float(d), 2))

    threads = [
        str(t.get("spec"))
        for t in (kernel_report.get("cosmetic_threads") or [])
        if isinstance(t, dict) and t.get("spec")
    ]
    has_bore = any(
        f.kind == "revolve" and (f.params.get("bore_points") or f.params.get("bore_runs"))
        for f in candidate.features
    )
    bodies = kernel_report.get("bodies") or []
    raw_solid_count = kernel_report.get("solid_count")
    if raw_solid_count is None and isinstance(kernel_report.get("brep"), dict):
        raw_solid_count = kernel_report["brep"].get("solid_count")
    solid_count = (
        int(raw_solid_count)
        if isinstance(raw_solid_count, (int, float))
        and not isinstance(raw_solid_count, bool)
        and int(raw_solid_count) > 0
        else max(1, len(bodies))
    )
    return {
        "bounds_mm": [bx, by, bz],
        "volume_mm3": round(float(kernel_report.get("volume_mm3") or 0.0), 1),
        "body_count": max(1, len(bodies), solid_count),
        "solid_count": solid_count,
        "has_bore": has_bore,
        "diameters_mm": sorted(cyl_diameters),
        "threads": threads,
        "warnings": list(kernel_report.get("warnings") or []),
    }


def evaluate_brep_dimension_coverage(
    labels: list[str],
    candidate: FeatureTreeCandidate,
    kernel_report: dict[str, Any],
    *,
    extra_dims: dict[str, list[float]] | None = None,
) -> dict[str, Any]:
    """Compare extracted drawing labels against compiled B-Rep & feature tree values."""
    if not labels:
        return {"explained": [], "missing": [], "share": None}

    linear_vals: list[float] = []
    diam_vals: list[float] = []
    angle_vals: list[float] = []
    thread_specs: list[str] = []
    pending_threads: list[dict[str, Any]] = []

    bounds = kernel_report.get("bounds_mm") or {}
    if isinstance(bounds, dict):
        for axis in ("x", "y", "z"):
            v = bounds.get(axis)
            if isinstance(v, (int, float)) and v > 0:
                linear_vals.append(float(v))
    elif isinstance(bounds, (list, tuple)):
        for v in bounds:
            if isinstance(v, (int, float)) and v > 0:
                linear_vals.append(float(v))

    for body in kernel_report.get("bodies") or []:
        bb = (body.get("bounds_mm") or {}) if isinstance(body, dict) else {}
        for lo, hi in (("x_min", "x_max"), ("y_min", "y_max"), ("z_min", "z_max")):
            if isinstance(bb.get(lo), (int, float)) and isinstance(bb.get(hi), (int, float)):
                span = abs(float(bb[hi]) - float(bb[lo]))
                if span > 0:
                    linear_vals.append(span)

    for face in kernel_report.get("faces") or []:
        if isinstance(face, dict) and isinstance(face.get("cylinder_diameter_mm"), (int, float)):
            diam_vals.append(float(face["cylinder_diameter_mm"]))
    for edge in kernel_report.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        if isinstance(edge.get("diameter_mm"), (int, float)):
            diam_vals.append(float(edge["diameter_mm"]))
        if edge.get("curve") == "Line" and isinstance(edge.get("length_mm"), (int, float)):
            linear_vals.append(float(edge["length_mm"]))

    for t in kernel_report.get("cosmetic_threads") or []:
        if isinstance(t, dict):
            pending_threads.append(t)

    revolve_z_max = 0.0
    radial_zs: list[float] = []
    hole_angles: list[float] = []
    for feat in candidate.features:
        p = feat.params or {}
        if feat.kind == "revolve":
            for key in ("profile_points", "bore_points"):
                pts = p.get(key) or []
                zs = [float(pt["z"]) for pt in pts if isinstance(pt, dict) and "z" in pt]
                rs = [float(pt["r"]) for pt in pts if isinstance(pt, dict) and "r" in pt]
                if zs:
                    revolve_z_max = max(revolve_z_max, max(zs))
                for r in rs:
                    if r > 0:
                        diam_vals.append(2.0 * r)
                uniq_z = sorted({round(z, 2) for z in zs if z >= 0})
                for i in range(len(uniq_z)):
                    if uniq_z[i] > 0:
                        linear_vals.append(uniq_z[i])
                    for j in range(i + 1, len(uniq_z)):
                        linear_vals.append(uniq_z[j] - uniq_z[i])
        if feat.kind == "thread":
            if not p.get("unmatched_geometry"):
                pending_threads.append(p)
            continue
        for k in (
            "width_mm",
            "height_mm",
            "depth_mm",
            "length_mm",
            "axial_start_mm",
            "axial_position_mm",
            "size_mm",
            "radius_mm",
            "thickness_mm",
            "counterbore_depth_mm",
            "inner_counterbore_depth_mm",
            "bore_height_mm",
            "module_mm",
        ):
            v = p.get(k)
            if isinstance(v, (int, float)) and v > 0:
                linear_vals.append(float(v))
        for k in ("angle_deg", "inclination_deg", "spacing_deg"):
            v = p.get(k)
            if isinstance(v, (int, float)) and v > 0:
                angle_vals.append(float(v))
        for k in (
            "diameter_mm",
            "inner_diameter_mm",
            "root_diameter_mm",
            "outer_diameter_mm",
            "counterbore_diameter_mm",
            "inner_counterbore_diameter_mm",
            "pitch_diameter_mm",
            "tip_diameter_mm",
        ):
            v = p.get(k)
            if isinstance(v, (int, float)) and v > 0:
                diam_vals.append(float(v))
        if feat.kind == "hole":
            if "center_x_mm" in p and "center_y_mm" in p:
                rad = math.hypot(float(p["center_x_mm"]), float(p["center_y_mm"]))
                if rad > 0.5:
                    diam_vals.append(2.0 * rad)
                    linear_vals.append(abs(float(p["center_x_mm"])))
                    linear_vals.append(abs(float(p["center_y_mm"])))
            elif isinstance(p.get("placement"), dict):
                orig = p["placement"].get("origin") or []
                ax = p["placement"].get("axis") or [0.0, 0.0, 1.0]
                if len(orig) >= 2 and len(ax) >= 3 and abs(float(ax[2])) > 0.9:
                    ox, oy = float(orig[0]), float(orig[1])
                    rad = math.hypot(ox, oy)
                    if rad > 0.5:
                        diam_vals.append(2.0 * rad)
                        linear_vals.append(abs(ox))
                        linear_vals.append(abs(oy))
                    if len(orig) >= 3 and float(orig[2]) > 0:
                        linear_vals.append(float(orig[2]))
            if p.get("axis") == "radial" and isinstance(p.get("axial_position_mm"), (int, float)):
                radial_zs.append(float(p["axial_position_mm"]))
            if isinstance(p.get("angle_deg"), (int, float)):
                hole_angles.append(float(p["angle_deg"]))

    if radial_zs:
        uniq_rz = sorted({round(z, 2) for z in radial_zs})
        for i in range(len(uniq_rz)):
            if revolve_z_max > uniq_rz[i] > 0:
                linear_vals.append(revolve_z_max - uniq_rz[i])
            for j in range(i + 1, len(uniq_rz)):
                linear_vals.append(uniq_rz[j] - uniq_rz[i])
    if len(hole_angles) >= 2:
        uniq_ang = sorted({round(a % 360.0, 2) for a in hole_angles})
        for i in range(len(uniq_ang)):
            for j in range(i + 1, len(uniq_ang)):
                diff = uniq_ang[j] - uniq_ang[i]
                if diff > 0:
                    angle_vals.append(diff)

    if isinstance(extra_dims, dict):
        for v in extra_dims.get("diameters_mm") or []:
            if isinstance(v, (int, float)) and v > 0:
                diam_vals.append(float(v))
        for v in extra_dims.get("linear_mm") or []:
            if isinstance(v, (int, float)) and v > 0:
                linear_vals.append(float(v))

    # Count cosmetic threads only when backed by real solid/hole geometry within tolerance.
    unmatched_thread_specs = {
        str((f.params or {}).get("spec") or "").upper().replace("М", "M").replace(",", ".")
        for f in candidate.features
        if f.kind == "thread" and (f.params or {}).get("unmatched_geometry")
    }
    base_geom_diams = list(diam_vals)
    for t in pending_threads:
        if t.get("unmatched_geometry"):
            continue
        spec_norm = str(t.get("spec") or "").upper().replace("М", "M").replace(",", ".")
        if spec_norm and spec_norm in unmatched_thread_specs:
            continue
        td = t.get("diameter_mm")
        if isinstance(td, (int, float)) and td > 0:
            td_f = float(td)
            tol_d = max(2.5, 0.08 * td_f)
            if base_geom_diams and not any(abs(td_f - gd) <= tol_d for gd in base_geom_diams):
                continue
            diam_vals.append(td_f)
        if spec_norm:
            thread_specs.append(spec_norm)
        if isinstance(t.get("length_mm"), (int, float)) and float(t["length_mm"]) > 0:
            linear_vals.append(float(t["length_mm"]))

    return _match_labels_against_pools(
        labels,
        linear_vals=linear_vals,
        diam_vals=diam_vals,
        angle_vals=angle_vals,
        thread_specs=thread_specs,
    )


def _match_labels_against_pools(
    labels: list[str],
    *,
    linear_vals: list[float],
    diam_vals: list[float],
    angle_vals: list[float],
    thread_specs: list[str],
) -> dict[str, Any]:
    """Match extracted drawing labels against extracted geometry value pools."""
    from app.ai.cad_views.labels import parse_label

    if not labels:
        return {"explained": [], "missing": [], "share": None}

    def _matches(val: float, pool: list[float]) -> bool:
        tol = max(0.5, 0.015 * val)
        return any(abs(val - cand) <= tol for cand in pool)

    explained: list[str] = []
    missing: list[str] = []
    seen: set[str] = set()
    for raw in labels:
        text = str(raw).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        lab = parse_label(text)
        if lab.kind in ("noise", "roughness", "datum", "tolerance"):
            continue
        if lab.kind == "thread":
            norm = text.upper().replace("М", "M").replace(",", ".").replace(" ", "")
            ok = any(
                norm in ts.replace(" ", "") or ts.replace(" ", "") in norm for ts in thread_specs
            )
            if not ok and lab.value:
                ok = _matches(float(lab.value), diam_vals)
            (explained if ok else missing).append(text)
        elif lab.kind == "diameter" and lab.value:
            ok = _matches(float(lab.value), diam_vals)
            (explained if ok else missing).append(text)
        elif lab.kind == "linear" and lab.value:
            ok = _matches(float(lab.value), linear_vals) or _matches(float(lab.value), diam_vals)
            (explained if ok else missing).append(text)
        elif lab.kind == "radius" and lab.value:
            ok = _matches(float(lab.value), linear_vals) or _matches(
                2.0 * float(lab.value), diam_vals
            )
            (explained if ok else missing).append(text)
        elif lab.kind == "chamfer":
            explained.append(text)
        elif lab.kind == "angle":
            if lab.value and angle_vals:
                ok = any(abs(float(lab.value) - a) <= 1.0 for a in angle_vals)
                (explained if ok else missing).append(text)
            else:
                explained.append(text)

    total = len(explained) + len(missing)
    return {
        "explained": explained,
        "missing": missing,
        "share": round(len(explained) / total, 3) if total else None,
    }


def evaluate_unified_kernel_coverage(
    labels: list[str],
    kernel_report: dict[str, Any],
) -> dict[str, Any]:
    """Compare extracted drawing labels strictly against compiled B-Rep kernel measurements."""
    if not labels:
        return {"explained": [], "missing": [], "share": None}

    linear_vals: list[float] = []
    diam_vals: list[float] = []
    thread_specs: list[str] = []

    bounds = kernel_report.get("bounds_mm") or {}
    if isinstance(bounds, dict):
        for axis in ("x", "y", "z"):
            v = bounds.get(axis)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                linear_vals.append(float(v))
    elif isinstance(bounds, (list, tuple)):
        for v in bounds:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                linear_vals.append(float(v))

    for body in kernel_report.get("bodies") or []:
        bb = (body.get("bounds_mm") or {}) if isinstance(body, dict) else {}
        for lo, hi in (("x_min", "x_max"), ("y_min", "y_max"), ("z_min", "z_max")):
            v_lo, v_hi = bb.get(lo), bb.get(hi)
            if (
                isinstance(v_lo, (int, float))
                and not isinstance(v_lo, bool)
                and isinstance(v_hi, (int, float))
                and not isinstance(v_hi, bool)
            ):
                span = abs(float(v_hi) - float(v_lo))
                if span > 0:
                    linear_vals.append(span)

    axis_coords: dict[str, set[float]] = {"x": set(), "y": set(), "z": set()}
    cyl_pcd_groups: dict[tuple[str, float, float], int] = {}
    for face in kernel_report.get("faces") or []:
        if not isinstance(face, dict):
            continue
        cd = face.get("cylinder_diameter_mm")
        if isinstance(cd, (int, float)) and not isinstance(cd, bool) and cd > 0:
            diam_vals.append(float(cd))
            # Detect coaxial bolt-circle PCD from >= 2 identical-diameter cylindrical faces
            # sharing the same radial offset from a principal coordinate axis.
            ax_dict = face.get("axis") or face.get("normal")
            com = face.get("center_of_mass_mm")
            if isinstance(ax_dict, dict) and isinstance(com, dict):
                for ax_name, perp_a, perp_b in (
                    ("z", "x", "y"),
                    ("x", "y", "z"),
                    ("y", "x", "z"),
                ):
                    av = ax_dict.get(ax_name)
                    ca, cb = com.get(perp_a), com.get(perp_b)
                    if (
                        isinstance(av, (int, float))
                        and not isinstance(av, bool)
                        and abs(float(av)) > 0.99
                        and isinstance(ca, (int, float))
                        and not isinstance(ca, bool)
                        and isinstance(cb, (int, float))
                        and not isinstance(cb, bool)
                    ):
                        rad = math.hypot(float(ca), float(cb))
                        if rad > 0.5:
                            key = (ax_name, round(float(cd), 1), round(rad, 1))
                            cyl_pcd_groups[key] = cyl_pcd_groups.get(key, 0) + 1
                        break
        if face.get("surface") == "Plane":
            normal = face.get("normal")
            com = face.get("center_of_mass_mm")
            if isinstance(normal, dict) and isinstance(com, dict):
                for axis in ("x", "y", "z"):
                    n_val = normal.get(axis)
                    c_val = com.get(axis)
                    if (
                        isinstance(n_val, (int, float))
                        and not isinstance(n_val, bool)
                        and abs(float(n_val)) > 0.999
                        and isinstance(c_val, (int, float))
                        and not isinstance(c_val, bool)
                    ):
                        axis_coords[axis].add(round(round(float(c_val) / 0.05) * 0.05, 4))

    for (_ax_name, _cd_r, rad_r), cnt in cyl_pcd_groups.items():
        if cnt >= 2:
            diam_vals.append(round(2.0 * rad_r, 2))

    for axis in ("x", "y", "z"):
        levels = sorted(axis_coords[axis])
        if len(levels) < 2:
            continue
        for i in range(len(levels) - 1):
            span = levels[i + 1] - levels[i]
            if span > 0.05:
                linear_vals.append(span)
        for i in range(1, len(levels)):
            from_start = levels[i] - levels[0]
            if from_start > 0.05:
                linear_vals.append(from_start)
        for i in range(len(levels) - 1):
            from_end = levels[-1] - levels[i]
            if from_end > 0.05:
                linear_vals.append(from_end)

    for edge in kernel_report.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        ed = edge.get("diameter_mm")
        if isinstance(ed, (int, float)) and not isinstance(ed, bool) and ed > 0:
            diam_vals.append(float(ed))
        if edge.get("curve") == "Line":
            el = edge.get("length_mm")
            if isinstance(el, (int, float)) and not isinstance(el, bool) and el > 0:
                linear_vals.append(float(el))

    base_geom_diams = list(diam_vals)
    for t in kernel_report.get("cosmetic_threads") or []:
        if not isinstance(t, dict) or t.get("unmatched_geometry"):
            continue
        spec_norm = str(t.get("spec") or "").upper().replace("М", "M").replace(",", ".")
        td = t.get("diameter_mm")
        if isinstance(td, (int, float)) and not isinstance(td, bool) and td > 0:
            td_f = float(td)
            tol_d = max(2.5, 0.08 * td_f)
            if base_geom_diams and not any(abs(td_f - gd) <= tol_d for gd in base_geom_diams):
                continue
            diam_vals.append(td_f)
        if spec_norm:
            thread_specs.append(spec_norm)

    return _match_labels_against_pools(
        labels,
        linear_vals=linear_vals,
        diam_vals=diam_vals,
        angle_vals=[],
        thread_specs=thread_specs,
    )


def render_orthographic_audit_panel(
    source_gray: Any,
    projected_views: dict[str, Any] | None,
    summary: dict[str, Any],
) -> bytes:
    """Render a side-by-side comparison PNG: Source Drawing (left) vs FreeCAD 3D Views (right)."""
    import cv2
    import numpy as np

    panel_w, panel_h = 1200, 1200
    canvas = np.full((panel_h, panel_w * 2, 3), 255, dtype=np.uint8)

    # Left half: original drawing sheet
    src = np.asarray(source_gray)
    src_bgr = cv2.cvtColor(src, cv2.COLOR_GRAY2BGR) if src.ndim == 2 else src.copy()
    sh, sw = src_bgr.shape[:2]
    scale = min((panel_w - 30) / max(1, sw), (panel_h - 72) / max(1, sh))
    nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
    resized = cv2.resize(
        src_bgr, (nw, nh), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    )
    ox = 15 + (panel_w - 30 - nw) // 2
    oy = 56 + (panel_h - 72 - nh) // 2
    canvas[oy : oy + nh, ox : ox + nw] = resized
    cv2.putText(canvas, "SOURCE DRAWING", (20, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (20, 20, 20), 2)

    # Divider
    cv2.line(canvas, (panel_w, 0), (panel_w, panel_h), (180, 180, 180), 2)

    # Right half header with B-Rep measurements
    bx, by, bz = summary.get("bounds_mm") or [0, 0, 0]
    d_list = ", ".join(f"D{d:g}" for d in (summary.get("diameters_mm") or [])[:12])
    t_list = ", ".join((summary.get("threads") or [])[:6])
    hdr1 = f"FREECAD 3D: {bx:g} x {by:g} x {bz:g} mm | bodies={summary.get('body_count', 1)} | bore={'YES' if summary.get('has_bore') else 'NO'}"
    hdr2 = f"Cylinders: {d_list or '-'}" + (f" | Threads: {t_list}" if t_list else "")
    cv2.putText(
        canvas, hdr1[:92], (panel_w + 20, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (15, 75, 160), 2
    )
    cv2.putText(
        canvas, hdr2[:108], (panel_w + 20, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.54, (40, 40, 40), 1
    )

    # 3 orthographic view cells on the right panel
    cells = [
        ("front", "FRONT VIEW (X-Z)", (panel_w + 20, 82, panel_w - 40, 520)),
        ("top", "TOP VIEW (X-Y)", (panel_w + 20, 622, (panel_w - 56) // 2, 554)),
        (
            "side",
            "SIDE VIEW (Y-Z)",
            (panel_w + 36 + (panel_w - 56) // 2, 622, (panel_w - 56) // 2, 554),
        ),
    ]
    views = projected_views or {}
    for key, title, (cx, cy, cw, ch) in cells:
        cv2.rectangle(canvas, (cx, cy), (cx + cw, cy + ch), (210, 210, 210), 1)
        cv2.putText(
            canvas, title, (cx + 8, cy + 20), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (80, 80, 80), 1
        )
        view = views.get(key)
        if not isinstance(view, dict):
            continue
        bb = view.get("bounds_mm")
        if not isinstance(bb, dict):
            continue
        u_min, u_max = float(bb.get("u_min", 0.0)), float(bb.get("u_max", 0.0))
        v_min, v_max = float(bb.get("v_min", 0.0)), float(bb.get("v_max", 0.0))
        du, dv = max(1e-3, u_max - u_min), max(1e-3, v_max - v_min)
        pad = 28
        vscale = min((cw - 2 * pad) / du, (ch - 2 * pad - 20) / dv)
        tx = cx + cw / 2.0 - 0.5 * (u_min + u_max) * vscale
        ty = cy + 20 + (ch - 20) / 2.0 + 0.5 * (v_min + v_max) * vscale

        def _pt(u: float, v: float) -> tuple[int, int]:
            return int(round(tx + u * vscale)), int(round(ty - v * vscale))

        for group, color, thick in (("hidden", (165, 165, 165), 1), ("visible", (15, 15, 15), 2)):
            for ent in view.get(group) or []:
                if not isinstance(ent, dict):
                    continue
                if ent.get("type") == "circle" and ent.get("center") and ent.get("radius"):
                    cu, cv_val = ent["center"]
                    rad_px = max(1, int(round(float(ent["radius"]) * vscale)))
                    cv2.circle(
                        canvas, _pt(float(cu), float(cv_val)), rad_px, color, thick, cv2.LINE_AA
                    )
                elif ent.get("points"):
                    pts = [_pt(float(p[0]), float(p[1])) for p in ent["points"] if len(p) >= 2]
                    if len(pts) >= 2:
                        arr = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
                        cv2.polylines(canvas, [arr], False, color, thick, cv2.LINE_AA)

        dim_txt = f"{du:.1f} x {dv:.1f} mm"
        cv2.putText(
            canvas, dim_txt, (cx + 8, cy + ch - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (15, 100, 50), 1
        )

    ok, encoded = cv2.imencode(".png", canvas)
    return encoded.tobytes() if ok else b""
