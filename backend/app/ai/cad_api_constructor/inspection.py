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
        (f.kind == "revolve" and bool(f.params.get("bore_points") or f.params.get("bore_runs")))
        or f.kind in ("hole", "cut_prism", "shell")
        or (f.kind == "boolean" and str(f.params.get("operation") or "").lower() == "cut")
        for f in candidate.features
    )
    if not has_bore:
        has_bore = bool(kernel_report.get("inner_cylinder_diameters_mm")) or any(
            isinstance(face, dict) and face.get("is_internal") is True
            for face in (kernel_report.get("faces") or [])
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


def _sample_arc_points(ent: dict[str, Any], samples: int = 24) -> list[tuple[float, float]] | None:
    """Sample a TechDraw circular arc entity smoothly through its midpoint."""
    center = ent.get("center")
    radius = ent.get("radius")
    pts = ent.get("points")
    mid = ent.get("mid")
    if (
        not isinstance(center, (list, tuple))
        or len(center) < 2
        or not isinstance(radius, (int, float))
        or float(radius) <= 1e-6
        or not isinstance(pts, (list, tuple))
        or len(pts) < 2
    ):
        return None
    cx, cy = float(center[0]), float(center[1])
    r = float(radius)
    p0 = pts[0]
    p1 = pts[-1]
    a0 = math.atan2(float(p0[1]) - cy, float(p0[0]) - cx)
    a1 = math.atan2(float(p1[1]) - cy, float(p1[0]) - cx)
    ccw_span = (a1 - a0) % (2.0 * math.pi)
    if ccw_span < 1e-6:
        ccw_span = 2.0 * math.pi
    use_ccw = True
    if isinstance(mid, (list, tuple)) and len(mid) >= 2:
        am = math.atan2(float(mid[1]) - cy, float(mid[0]) - cx)
        dm = (am - a0) % (2.0 * math.pi)
        use_ccw = dm <= ccw_span + 1e-4
    sweep = ccw_span if use_ccw else -(2.0 * math.pi - ccw_span)
    n_steps = max(8, int(round(samples * abs(sweep) / math.pi)))
    return [
        (cx + r * math.cos(a0 + sweep * i / n_steps), cy + r * math.sin(a0 + sweep * i / n_steps))
        for i in range(n_steps + 1)
    ]


def is_z_rotational_part(
    candidate: FeatureTreeCandidate | None,
    summary: dict[str, Any] | None = None,
    part_info: dict[str, Any] | None = None,
) -> bool:
    """Return True when the solid is an axisymmetric +Z turned part (shaft/bushing/gear)."""
    arch = str((part_info or {}).get("archetype") or "").strip().lower()
    if arch == "rotation":
        return True
    if arch in ("prismatic", "plate", "weldment", "sheet_metal", "assembly"):
        return False
    if candidate is not None and candidate.features:
        first = candidate.features[0]
        if first.kind == "revolve":
            has_non_z_placement = bool(
                (first.params or {}).get("placement")
                and (first.params["placement"].get("angle_deg") or 0.0) != 0.0
            )
            if not has_non_z_placement and not any(f.kind == "boolean" for f in candidate.features):
                return True
    bounds = (summary or {}).get("bounds_mm") or []
    if len(bounds) == 3:
        bx, by = float(bounds[0] or 0.0), float(bounds[1] or 0.0)
        if bx > 0 and by > 0 and abs(bx - by) <= max(1.0, 0.03 * max(bx, by)):
            diams = (summary or {}).get("diameters_mm") or []
            if diams and abs(max(diams) - max(bx, by)) <= max(1.5, 0.04 * max(bx, by)):
                return True
    return False


def _parse_stl_triangles(stl_bytes: bytes) -> Any:
    """Parse binary or ASCII STL bytes into an (N, 3, 3) float64 numpy array."""
    import struct

    import numpy as np

    if not stl_bytes or len(stl_bytes) < 84:
        return None
    if stl_bytes[:5].lower() == b"solid" and b"facet normal" in stl_bytes[:512]:
        lines = stl_bytes.decode("utf-8", errors="ignore").splitlines()
        tris: list[list[list[float]]] = []
        cur_v: list[list[float]] = []
        for ln in lines:
            s = ln.strip()
            if s.startswith("facet normal"):
                cur_v = []
            elif s.startswith("vertex"):
                parts = s.split()
                if len(parts) >= 4:
                    cur_v.append([float(parts[1]), float(parts[2]), float(parts[3])])
                    if len(cur_v) == 3:
                        tris.append(cur_v)
        return np.asarray(tris, dtype=np.float64) if tris else None

    count = struct.unpack("<I", stl_bytes[80:84])[0]
    expected_len = 84 + count * 50
    if count <= 0 or expected_len > len(stl_bytes) + 64:
        return None
    actual_count = min(count, (len(stl_bytes) - 84) // 50)
    if actual_count <= 0:
        return None
    dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    arr = np.frombuffer(stl_bytes, dtype=dt, count=actual_count, offset=84)
    return arr["v"].astype(np.float64)


def _render_stl_shaded_cell(
    tris_c: Any,
    face_normals: Any,
    cam_dir: tuple[float, float, float],
    up_hint: tuple[float, float, float],
    w: int,
    h: int,
    title: str,
) -> Any:
    """Render one shaded 3D orthographic/isometric mesh cell with sharp crease edges."""
    import cv2
    import numpy as np

    img = np.full((h, w, 3), 246, dtype=np.uint8)
    if tris_c is None or len(tris_c) == 0:
        cv2.rectangle(img, (0, 0), (w - 1, h - 1), (205, 205, 205), 1)
        cv2.putText(img, title, (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (80, 80, 80), 1)
        return img

    cd = np.asarray(cam_dir, dtype=np.float64)
    cd /= max(float(np.linalg.norm(cd)), 1e-12)
    up = np.asarray(up_hint, dtype=np.float64)
    right = np.cross(up, cd)
    if float(np.linalg.norm(right)) < 1e-6:
        up = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        right = np.cross(up, cd)
    right /= max(float(np.linalg.norm(right)), 1e-12)
    true_up = np.cross(cd, right)
    true_up /= max(float(np.linalg.norm(true_up)), 1e-12)

    pts = tris_c.reshape(-1, 3)
    u = pts @ right
    v = pts @ true_up
    d = pts @ cd
    u_min, u_max = float(u.min()), float(u.max())
    v_min, v_max = float(v.min()), float(v.max())
    pad = 26
    top_hdr = 24
    scale = min(
        (w - 2 * pad) / max(1e-3, u_max - u_min),
        (h - 2 * pad - top_hdr) / max(1e-3, v_max - v_min),
    )
    tx = w / 2.0 - 0.5 * (u_min + u_max) * scale
    ty = top_hdr + (h - top_hdr) / 2.0 + 0.5 * (v_min + v_max) * scale

    px = np.round(tx + u.reshape(-1, 3) * scale).astype(np.int32)
    py = np.round(ty - v.reshape(-1, 3) * scale).astype(np.int32)
    tri_d = d.reshape(-1, 3).mean(axis=1)
    order = np.argsort(tri_d)

    light1 = cd * 0.55 + true_up * 0.58 + right * 0.35
    light1 /= max(float(np.linalg.norm(light1)), 1e-12)
    light2 = cd * 0.35 - right * 0.60 - true_up * 0.25
    light2 /= max(float(np.linalg.norm(light2)), 1e-12)

    base_col = np.array([212.0, 178.0, 142.0])  # BGR steel-blue
    back_col = np.array([150.0, 155.0, 185.0])
    facing = face_normals @ cd
    l1 = np.clip(np.abs(face_normals @ light1), 0.0, 1.0)
    l2 = np.clip(np.abs(face_normals @ light2), 0.0, 1.0)
    shade = 0.24 + 0.58 * l1 + 0.18 * l2

    # Detect sharp feature & silhouette edges (skip edge-graph build on huge meshes > 60k tris).
    tri_sharp_edges: list[list[tuple[int, int]]] = [[] for _ in range(len(tris_c))]
    if len(tris_c) <= 60_000:
        q_pts = np.round(tris_c * 20.0).astype(np.int64)
        edge_dict: dict[
            tuple[tuple[int, int, int], tuple[int, int, int]], list[tuple[int, int, int]]
        ] = {}
        for ti in range(len(tris_c)):
            p0 = (int(q_pts[ti, 0, 0]), int(q_pts[ti, 0, 1]), int(q_pts[ti, 0, 2]))
            p1 = (int(q_pts[ti, 1, 0]), int(q_pts[ti, 1, 1]), int(q_pts[ti, 1, 2]))
            p2 = (int(q_pts[ti, 2, 0]), int(q_pts[ti, 2, 1]), int(q_pts[ti, 2, 2]))
            for ka, kb, a, b in ((p0, p1, 0, 1), (p1, p2, 1, 2), (p2, p0, 2, 0)):
                key = (ka, kb) if ka <= kb else (kb, ka)
                edge_dict.setdefault(key, []).append((ti, a, b))
        for items in edge_dict.values():
            sharp = len(items) == 1
            if not sharp and len(items) >= 2:
                t0, t1 = items[0][0], items[1][0]
                if float(np.dot(face_normals[t0], face_normals[t1])) < 0.92 or (
                    (facing[t0] >= 0.0) != (facing[t1] >= 0.0)
                ):
                    sharp = True
            if sharp:
                best_t, a, b = max(items, key=lambda it: float(tri_d[it[0]]))
                tri_sharp_edges[best_t].append((a, b))

    for idx in order:
        poly = np.stack([px[idx], py[idx]], axis=1).reshape((-1, 1, 2))
        col_vec = base_col if facing[idx] >= -0.02 else back_col
        c = np.clip(col_vec * shade[idx], 20, 245).astype(int)
        cv2.fillConvexPoly(img, poly, (int(c[0]), int(c[1]), int(c[2])), cv2.LINE_AA)
        for a, b in tri_sharp_edges[idx]:
            cv2.line(
                img,
                (int(px[idx, a]), int(py[idx, a])),
                (int(px[idx, b]), int(py[idx, b])),
                (26, 30, 38),
                1,
                cv2.LINE_AA,
            )

    cv2.rectangle(img, (0, 0), (w - 1, h - 1), (205, 205, 205), 1)
    cv2.putText(img, title, (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (20, 50, 115), 1, cv2.LINE_AA)
    return img


def _draw_orthographic_cell(
    canvas: Any,
    view: dict[str, Any] | None,
    title: str,
    rect: tuple[int, int, int, int],
) -> None:
    """Draw one 2D TechDraw orthographic HLR view cell with true circular arcs."""
    import cv2
    import numpy as np

    cx, cy, cw, ch = rect
    cv2.rectangle(canvas, (cx, cy), (cx + cw, cy + ch), (205, 205, 205), 1)
    cv2.putText(
        canvas,
        title,
        (cx + 8, cy + 20),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.48,
        (70, 70, 70),
        1,
        cv2.LINE_AA,
    )
    if not isinstance(view, dict):
        return
    bb = view.get("bounds_mm")
    if not isinstance(bb, dict):
        return
    u_min, u_max = float(bb.get("u_min", 0.0)), float(bb.get("u_max", 0.0))
    v_min, v_max = float(bb.get("v_min", 0.0)), float(bb.get("v_max", 0.0))
    du, dv = max(1e-3, u_max - u_min), max(1e-3, v_max - v_min)
    pad = 26
    vscale = min((cw - 2 * pad) / du, (ch - 2 * pad - 24) / dv)
    tx = cx + cw / 2.0 - 0.5 * (u_min + u_max) * vscale
    ty = cy + 20 + (ch - 22) / 2.0 + 0.5 * (v_min + v_max) * vscale

    def _pt(u: float, v: float) -> tuple[int, int]:
        return int(round(tx + u * vscale)), int(round(ty - v * vscale))

    for group, color, thick in (("hidden", (165, 170, 185), 1), ("visible", (15, 15, 15), 2)):
        for ent in view.get(group) or []:
            if not isinstance(ent, dict):
                continue
            etype = ent.get("type")
            if etype == "circle" and ent.get("center") and ent.get("radius"):
                cu, cv_val = ent["center"]
                rad_px = max(1, int(round(float(ent["radius"]) * vscale)))
                cv2.circle(canvas, _pt(float(cu), float(cv_val)), rad_px, color, thick, cv2.LINE_AA)
            elif etype == "arc":
                sampled = _sample_arc_points(ent)
                if sampled and len(sampled) >= 2:
                    pts = [_pt(u_val, v_val) for u_val, v_val in sampled]
                    arr = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
                    cv2.polylines(canvas, [arr], False, color, thick, cv2.LINE_AA)
                elif ent.get("points"):
                    pts = [_pt(float(p[0]), float(p[1])) for p in ent["points"] if len(p) >= 2]
                    if len(pts) >= 2:
                        arr = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
                        cv2.polylines(canvas, [arr], False, color, thick, cv2.LINE_AA)
            elif ent.get("points"):
                pts = [_pt(float(p[0]), float(p[1])) for p in ent["points"] if len(p) >= 2]
                if len(pts) >= 2:
                    arr = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
                    cv2.polylines(canvas, [arr], False, color, thick, cv2.LINE_AA)

    dim_txt = f"{du:.1f} x {dv:.1f} mm"
    cv2.putText(
        canvas,
        dim_txt,
        (cx + 8, cy + ch - 8),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.45,
        (15, 100, 50),
        1,
        cv2.LINE_AA,
    )


def _select_ortho_cells(
    projected_views: dict[str, Any] | None, *, is_z_rotational: bool
) -> list[tuple[str, str]]:
    """Choose the 3 properly oriented orthographic view keys & titles."""
    views = projected_views or {}
    if not is_z_rotational and any(k in views for k in ("ortho_xz", "ortho_xy", "ortho_yz")):
        return [
            ("ortho_xz", "FRONT VIEW (X horiz x Z vert)"),
            ("ortho_xy", "TOP PLAN VIEW (X horiz x Y vert)"),
            ("ortho_yz", "END / SIDE VIEW (Y horiz x Z vert)"),
        ]
    if is_z_rotational:
        return [
            ("front", "MAIN AXIAL VIEW (Z horiz x X vert)"),
            ("top", "TOP AXIAL VIEW (Z horiz x Y vert)"),
            ("side", "END VIEW (X horiz x Y vert)"),
        ]
    return [
        ("front", "FRONT VIEW (X-Z)"),
        ("top", "TOP VIEW (X-Y)"),
        ("side", "SIDE VIEW (Y-Z)"),
    ]


def _render_model_panel_array(
    projected_views: dict[str, Any] | None,
    summary: dict[str, Any],
    *,
    width: int = 1560,
    height: int = 1140,
    stl_bytes: bytes | None = None,
    is_z_rotational: bool = False,
) -> Any:
    """Render the right-side / standalone 3D-shaded + aligned orthographic inspection grid."""
    import cv2
    import numpy as np

    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    bx, by, bz = summary.get("bounds_mm") or [0, 0, 0]
    vol = summary.get("volume_mm3") or 0
    d_list = ", ".join(f"D{d:g}" for d in (summary.get("diameters_mm") or [])[:12])
    t_list = ", ".join((summary.get("threads") or [])[:6])
    hdr1 = (
        f"FREECAD 3D: {bx:g} x {by:g} x {bz:g} mm | vol={vol:g} mm3 | "
        f"solids={summary.get('solid_count', summary.get('body_count', 1))} | "
        f"cavity/bore={'YES' if summary.get('has_bore') else 'NO'}"
    )
    hdr2 = f"Cylinders: {d_list or '-'}" + (f" | Threads: {t_list}" if t_list else "")
    cv2.putText(canvas, hdr1[:110], (16, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (15, 75, 160), 2)
    cv2.putText(canvas, hdr2[:125], (16, 56), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (40, 40, 40), 1)

    views = projected_views or {}
    ortho_specs = _select_ortho_cells(views, is_z_rotational=is_z_rotational)
    tris = _parse_stl_triangles(stl_bytes) if stl_bytes else None

    pad = 14
    top_y = 70
    avail_w = width - 2 * pad
    avail_h = height - top_y - pad

    if tris is not None and len(tris) > 0:
        bmin = tris.reshape(-1, 3).min(axis=0)
        bmax = tris.reshape(-1, 3).max(axis=0)
        center = 0.5 * (bmin + bmax)
        tris_c = tris - center
        v1 = tris[:, 1] - tris[:, 0]
        v2 = tris[:, 2] - tris[:, 0]
        fn = np.cross(v1, v2)
        fn /= np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-12)

        row_h = (avail_h - pad) // 2
        col_w = (avail_w - 2 * pad) // 3
        up_vec = (0.0, 1.0, 0.0) if is_z_rotational else (0.0, 0.0, 1.0)
        iso_specs = [
            ((1.0, -1.2, 0.85), up_vec, "3D ISO 1: Front-Top-Right"),
            ((-1.0, 1.2, 0.85), up_vec, "3D ISO 2: Back-Top-Left"),
            ((1.0, -1.2, -0.85), up_vec, "3D ISO 3: Bottom-Front-Right"),
        ]
        for ci, (cam_dir, up_hint, title) in enumerate(iso_specs):
            x0 = pad + ci * (col_w + pad)
            cell = _render_stl_shaded_cell(tris_c, fn, cam_dir, up_hint, col_w, row_h, title)
            canvas[top_y : top_y + row_h, x0 : x0 + col_w] = cell

        ortho_y = top_y + row_h + pad
        for ci, (key, title) in enumerate(ortho_specs):
            x0 = pad + ci * (col_w + pad)
            _draw_orthographic_cell(canvas, views.get(key), title, (x0, ortho_y, col_w, row_h))
        return canvas

    # Fallback when no STL bytes are provided (legacy 3-view orthographic layout)
    top_cell_h = int(avail_h * 0.47)
    bot_cell_h = avail_h - top_cell_h - pad
    half_w = (avail_w - pad) // 2
    _draw_orthographic_cell(
        canvas, views.get(ortho_specs[0][0]), ortho_specs[0][1], (pad, top_y, avail_w, top_cell_h)
    )
    _draw_orthographic_cell(
        canvas,
        views.get(ortho_specs[1][0]),
        ortho_specs[1][1],
        (pad, top_y + top_cell_h + pad, half_w, bot_cell_h),
    )
    _draw_orthographic_cell(
        canvas,
        views.get(ortho_specs[2][0]),
        ortho_specs[2][1],
        (pad + half_w + pad, top_y + top_cell_h + pad, avail_w - half_w - pad, bot_cell_h),
    )
    return canvas


def render_model_inspection_panel(
    projected_views: dict[str, Any] | None,
    summary: dict[str, Any],
    *,
    stl_bytes: bytes | None = None,
    is_z_rotational: bool = False,
) -> bytes:
    """Render a standalone 1560x1140 6-panel 3D-shaded + orthographic model inspection PNG."""
    import cv2

    canvas = _render_model_panel_array(
        projected_views,
        summary,
        width=1560,
        height=1140,
        stl_bytes=stl_bytes,
        is_z_rotational=is_z_rotational,
    )
    ok, encoded = cv2.imencode(".png", canvas)
    return encoded.tobytes() if ok else b""


def render_orthographic_audit_panel(
    source_gray: Any,
    projected_views: dict[str, Any] | None,
    summary: dict[str, Any],
    *,
    stl_bytes: bytes | None = None,
    is_z_rotational: bool = False,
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

    # Right half: 3D shaded isometric + aligned orthographic views
    right_panel = _render_model_panel_array(
        projected_views,
        summary,
        width=panel_w,
        height=panel_h,
        stl_bytes=stl_bytes,
        is_z_rotational=is_z_rotational,
    )
    canvas[:, panel_w : panel_w * 2] = right_panel

    ok, encoded = cv2.imencode(".png", canvas)
    return encoded.tobytes() if ok else b""
