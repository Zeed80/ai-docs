"""Convert structured Unlimited-SVG XML into editable CadIR entities."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    Entity,
    HatchRegion,
    LineClass,
    Point,
    Polyline,
    Segment,
    SourceInfo,
    TextEntity,
    WidthClass,
)

# 2D affine matrix [a, b, c, d, e, f] matching SVG matrix(a b c d e f):
#   x' = a*x + c*y + e
#   y' = b*x + d*y + f
Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

_TRANSFORM_RE = re.compile(r"([a-zA-Z]+)\s*\(([^)]*)\)")
_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_PATH_TOKEN_RE = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _mul_matrix(m1: Matrix, m2: Matrix) -> Matrix:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply_matrix(m: Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _matrix_scale(m: Matrix) -> float:
    a, b, c, d, _, _ = m
    sx = math.hypot(a, b)
    sy = math.hypot(c, d)
    return 0.5 * (sx + sy) if (sx > 0 or sy > 0) else 1.0


def _matrix_rotation_deg(m: Matrix) -> float:
    a, b, _, _, _, _ = m
    return math.degrees(math.atan2(b, a))


def _parse_transform(spec: str | None) -> Matrix:
    if not spec:
        return IDENTITY
    result = IDENTITY
    for op, raw_args in _TRANSFORM_RE.findall(spec):
        nums = [float(x) for x in _NUM_RE.findall(raw_args)]
        op_l = op.lower()
        mat = IDENTITY
        if op_l == "translate" and nums:
            tx = nums[0]
            ty = nums[1] if len(nums) > 1 else 0.0
            mat = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif op_l == "scale" and nums:
            sx = nums[0]
            sy = nums[1] if len(nums) > 1 else sx
            mat = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif op_l == "rotate" and nums:
            ang = math.radians(nums[0])
            ca, sa = math.cos(ang), math.sin(ang)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                mat = _mul_matrix(
                    _mul_matrix((1.0, 0.0, 0.0, 1.0, cx, cy), (ca, sa, -sa, ca, 0.0, 0.0)),
                    (1.0, 0.0, 0.0, 1.0, -cx, -cy),
                )
            else:
                mat = (ca, sa, -sa, ca, 0.0, 0.0)
        elif op_l == "matrix" and len(nums) >= 6:
            mat = (nums[0], nums[1], nums[2], nums[3], nums[4], nums[5])
        elif op_l == "skewx" and nums:
            mat = (1.0, 0.0, math.tan(math.radians(nums[0])), 1.0, 0.0, 0.0)
        elif op_l == "skewy" and nums:
            mat = (1.0, math.tan(math.radians(nums[0])), 0.0, 1.0, 0.0, 0.0)
        result = _mul_matrix(result, mat)
    return result


def _local_tag(elem: ET.Element) -> str:
    return elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag


def _parse_float(val: str | None, default: float = 0.0) -> float:
    if not val:
        return default
    m = _NUM_RE.search(val)
    return float(m.group(0)) if m else default


def _parse_style(elem: ET.Element) -> dict[str, str]:
    out: dict[str, str] = {}
    style = elem.attrib.get("style", "")
    for part in style.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    for attr in (
        "stroke",
        "stroke-width",
        "stroke-dasharray",
        "fill",
        "font-size",
        "text-anchor",
        "opacity",
        "stroke-opacity",
        "fill-opacity",
        "display",
        "visibility",
        "marker-start",
        "marker-end",
        "marker-mid",
    ):
        if attr in elem.attrib:
            out[attr] = elem.attrib[attr].strip()
    return out


@dataclass
class _InheritableState:
    matrix: Matrix = IDENTITY
    stroke: str = "none"
    stroke_width: float = 1.0
    stroke_dasharray: str = ""
    fill: str = "#000"
    font_size: float = 12.0
    text_anchor: str = "start"
    marker_start: str = ""
    marker_end: str = ""
    group_ids: list[str] = field(default_factory=list)


def _marker_kind(raw: str) -> str | None:
    val = (raw or "").strip().lower()
    if not val or val == "none" or "url(" not in val:
        return None
    if "section" in val:
        return "section_arrow"
    if "flow" in val:
        return "flow_arrow"
    return "dim_arrow"


def _derive_state(parent: _InheritableState, elem: ET.Element) -> _InheritableState:
    style = _parse_style(elem)
    mat = _mul_matrix(parent.matrix, _parse_transform(elem.attrib.get("transform")))
    gids = list(parent.group_ids)
    eid = elem.attrib.get("id", "").strip()
    if eid:
        gids.append(eid.lower())
    return _InheritableState(
        matrix=mat,
        stroke=style.get("stroke", parent.stroke),
        stroke_width=_parse_float(style.get("stroke-width"), parent.stroke_width)
        if "stroke-width" in style
        else parent.stroke_width,
        stroke_dasharray=style.get("stroke-dasharray", parent.stroke_dasharray),
        fill=style.get("fill", parent.fill),
        font_size=_parse_float(style.get("font-size"), parent.font_size)
        if "font-size" in style
        else parent.font_size,
        text_anchor=style.get("text-anchor", parent.text_anchor),
        marker_start=style.get("marker-start", parent.marker_start),
        marker_end=style.get("marker-end", parent.marker_end),
        group_ids=gids,
    )


def _classify_layer(state: _InheritableState) -> tuple[LineClass, WidthClass]:
    joined_ids = " ".join(state.group_ids)
    dash = (state.stroke_dasharray or "").strip().lower()
    has_dash = bool(dash and dash != "none")

    if "hatch" in joined_ids:
        return "hatch", "thin"
    if "centerline" in joined_ids or "axis" in joined_ids or "axes" in joined_ids:
        return "axis", "thin"
    if "hidden" in joined_ids or "dashed" in joined_ids:
        return "hidden", "thin"
    if any(
        k in joined_ids for k in ("dim", "arrow", "leader", "extension", "tolerance", "roughness")
    ):
        return "dim", "thin"

    if has_dash:
        nums = [float(x) for x in _NUM_RE.findall(dash)]
        if len(nums) >= 4:
            return "axis", "thin"
        return "hidden", "thin"

    if state.stroke_width >= 1.75:
        return "contour", "main"
    return "thin", "thin"


def _is_hatch_fill(fill: str) -> bool:
    fl = (fill or "").strip().lower()
    return fl.startswith("url(#") and ("hatch" in fl or "section" in fl)


def _is_non_hatch_url_fill(fill: str) -> bool:
    fl = (fill or "").strip().lower()
    return fl.startswith("url(#") and not _is_hatch_fill(fl)


def _is_low_opacity(style: dict[str, str], key: str = "opacity") -> bool:
    raw = style.get(key)
    if not raw:
        return False
    try:
        return float(raw) <= 0.1
    except ValueError:
        return False


def _is_invisible_stroke(stroke: str) -> bool:
    sl = (stroke or "").strip().lower()
    return sl in ("", "none", "transparent", "white", "#fff", "#ffffff", "rgb(255,255,255)")


def _is_white_fill(fill: str) -> bool:
    fl = (fill or "").strip().lower()
    return fl in ("none", "transparent", "white", "#fff", "#ffffff", "rgb(255,255,255)")


def _cubic_bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 12,
) -> list[tuple[float, float]]:
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
        y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
        pts.append((x, y))
    return pts


def _quad_bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    steps: int = 10,
) -> list[tuple[float, float]]:
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        x = mt**2 * p0[0] + 2 * mt * t * p1[0] + t**2 * p2[0]
        y = mt**2 * p0[1] + 2 * mt * t * p1[1] + t**2 * p2[1]
        pts.append((x, y))
    return pts


def _svg_arc_to_points(
    x1: float,
    y1: float,
    rx: float,
    ry: float,
    phi_deg: float,
    large_arc: int,
    sweep: int,
    x2: float,
    y2: float,
    steps: int = 16,
) -> list[tuple[float, float]]:
    if rx <= 1e-6 or ry <= 1e-6 or (abs(x1 - x2) < 1e-6 and abs(y1 - y2) < 1e-6):
        return [(x2, y2)]
    phi = math.radians(phi_deg)
    cphi, sphi = math.cos(phi), math.sin(phi)
    dx2, dy2 = (x1 - x2) * 0.5, (y1 - y2) * 0.5
    x1p = cphi * dx2 + sphi * dy2
    y1p = -sphi * dx2 + cphi * dy2

    rx, ry = abs(rx), abs(ry)
    lam = (x1p**2) / (rx**2) + (y1p**2) / (ry**2)
    if lam > 1.0:
        s = math.sqrt(lam)
        rx *= s
        ry *= s

    num = max(0.0, rx**2 * ry**2 - rx**2 * y1p**2 - ry**2 * x1p**2)
    den = rx**2 * y1p**2 + ry**2 * x1p**2
    coef = math.sqrt(num / den) if den > 1e-12 else 0.0
    if large_arc == sweep:
        coef = -coef
    cxp = coef * (rx * y1p / ry)
    cyp = coef * (-ry * x1p / rx)

    cx = cphi * cxp - sphi * cyp + (x1 + x2) * 0.5
    cy = sphi * cxp + cphi * cyp + (y1 + y2) * 0.5

    def _angle(ux: float, uy: float, vx: float, vy: float) -> float:
        dot = ux * vx + uy * vy
        mag = math.hypot(ux, uy) * math.hypot(vx, vy)
        cos_v = max(-1.0, min(1.0, dot / mag)) if mag > 1e-12 else 1.0
        ang = math.acos(cos_v)
        return -ang if (ux * vy - uy * vx) < 0 else ang

    vx1, vy1 = (x1p - cxp) / rx, (y1p - cyp) / ry
    vx2, vy2 = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    theta1 = _angle(1.0, 0.0, vx1, vy1)
    dtheta = _angle(vx1, vy1, vx2, vy2)
    if not sweep and dtheta > 0:
        dtheta -= 2.0 * math.pi
    elif sweep and dtheta < 0:
        dtheta += 2.0 * math.pi

    # Adaptive tessellation: ~5 deg per step so large circular sections (e.g. A-A, B-B)
    # render as smooth circles instead of coarse polygons.
    adaptive_steps = max(steps, min(72, int(math.ceil(abs(dtheta) / math.radians(5.0)))))
    pts: list[tuple[float, float]] = []
    for i in range(1, adaptive_steps + 1):
        t = theta1 + dtheta * (i / adaptive_steps)
        ct, st = math.cos(t), math.sin(t)
        px = cx + rx * ct * cphi - ry * st * sphi
        py = cy + rx * ct * sphi + ry * st * cphi
        pts.append((px, py))
    return pts


def _parse_path_subpaths(d: str) -> list[tuple[list[tuple[float, float]], bool]]:
    """Parse an SVG path `d` attribute into a list of (points, closed) subpaths."""
    tokens = _PATH_TOKEN_RE.findall(d)
    subpaths: list[tuple[list[tuple[float, float]], bool]] = []
    cur_pts: list[tuple[float, float]] = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    last_ctrl: tuple[float, float] | None = None
    cmd = ""
    i = 0

    def _is_cmd(tok: str) -> bool:
        return len(tok) == 1 and tok.isalpha()

    def _flush(closed: bool) -> None:
        nonlocal cur_pts
        if len(cur_pts) >= 2:
            subpaths.append((cur_pts, closed))
        cur_pts = []

    while i < len(tokens):
        if _is_cmd(tokens[i]):
            cmd = tokens[i]
            i += 1
        elif not cmd:
            break

        if cmd in ("Z", "z"):
            _flush(True)
            cx, cy = sx, sy
            last_ctrl = None
            cmd = ""
            continue

        if cmd in ("M", "m"):
            if i + 1 >= len(tokens):
                break
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "m":
                x += cx
                y += cy
            _flush(False)
            cx, cy = x, y
            sx, sy = x, y
            cur_pts = [(cx, cy)]
            last_ctrl = None
            # Implicit subsequent coordinates become L / l
            cmd = "L" if cmd == "M" else "l"
            continue

        if cmd in ("L", "l"):
            if i + 1 >= len(tokens):
                break
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            cur_pts.append((cx, cy))
            last_ctrl = None
            continue

        if cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            cx = cx + x if cmd == "h" else x
            cur_pts.append((cx, cy))
            last_ctrl = None
            continue

        if cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            cy = cy + y if cmd == "v" else y
            cur_pts.append((cx, cy))
            last_ctrl = None
            continue

        if cmd in ("C", "c"):
            if i + 5 >= len(tokens):
                break
            x1, y1, x2, y2, x, y = (float(tokens[i + k]) for k in range(6))
            i += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            cur_pts.extend(_cubic_bezier_points((cx, cy), (x1, y1), (x2, y2), (x, y)))
            last_ctrl = (x2, y2)
            cx, cy = x, y
            continue

        if cmd in ("S", "s"):
            if i + 3 >= len(tokens):
                break
            x2, y2, x, y = (float(tokens[i + k]) for k in range(4))
            i += 4
            if cmd == "s":
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if last_ctrl is not None:
                x1, y1 = 2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            cur_pts.extend(_cubic_bezier_points((cx, cy), (x1, y1), (x2, y2), (x, y)))
            last_ctrl = (x2, y2)
            cx, cy = x, y
            continue

        if cmd in ("Q", "q"):
            if i + 3 >= len(tokens):
                break
            x1, y1, x, y = (float(tokens[i + k]) for k in range(4))
            i += 4
            if cmd == "q":
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            cur_pts.extend(_quad_bezier_points((cx, cy), (x1, y1), (x, y)))
            last_ctrl = (x1, y1)
            cx, cy = x, y
            continue

        if cmd in ("T", "t"):
            if i + 1 >= len(tokens):
                break
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "t":
                x += cx
                y += cy
            if last_ctrl is not None:
                x1, y1 = 2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            cur_pts.extend(_quad_bezier_points((cx, cy), (x1, y1), (x, y)))
            last_ctrl = (x1, y1)
            cx, cy = x, y
            continue

        if cmd in ("A", "a"):
            if i + 6 >= len(tokens):
                break
            rx, ry = float(tokens[i]), float(tokens[i + 1])
            rot = float(tokens[i + 2])
            large_arc = int(float(tokens[i + 3]))
            sweep = int(float(tokens[i + 4]))
            x, y = float(tokens[i + 5]), float(tokens[i + 6])
            i += 7
            if cmd == "a":
                x += cx
                y += cy
            cur_pts.extend(_svg_arc_to_points(cx, cy, rx, ry, rot, large_arc, sweep, x, y))
            cx, cy = x, y
            last_ctrl = None
            continue

        # Unknown token: advance to avoid infinite loop
        i += 1

    _flush(False)
    return subpaths


def _polygon_area_abs(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    area = 0.0
    for (x1, y1), (x2, y2) in zip(pts, [*pts[1:], pts[0]], strict=False):
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _point_in_polygon(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _emit_compound_hatch(
    closed_loops: list[list[tuple[float, float]]],
    entities: list[Entity],
) -> None:
    """Group nested closed subpaths of a hatched SVG <path> into HatchRegion(boundary, holes)
    using even-odd containment so hollow bores/cutouts are never filled solid."""
    indexed = [
        (_polygon_area_abs(loop), idx, loop)
        for idx, loop in enumerate(closed_loops)
        if len(loop) >= 3 and _polygon_area_abs(loop) >= 4.0
    ]
    if not indexed:
        return
    indexed.sort(key=lambda item: -item[0])
    # Determine direct containing parent (smallest enclosing larger loop) and nesting depth.
    parents: list[int | None] = [None] * len(indexed)
    depths: list[int] = [0] * len(indexed)
    for i, (_area_i, _orig_i, loop_i) in enumerate(indexed):
        # Test centroid and first vertex to robustly detect containment.
        cx = sum(p[0] for p in loop_i) / len(loop_i)
        cy = sum(p[1] for p in loop_i) / len(loop_i)
        probes = (loop_i[0], (cx, cy))
        best_parent: int | None = None
        for j in range(i - 1, -1, -1):
            loop_j = indexed[j][2]
            if any(_point_in_polygon(pr, loop_j) for pr in probes):
                best_parent = j
                break
        if best_parent is not None:
            parents[i] = best_parent
            depths[i] = depths[best_parent] + 1

    # Even depth (0, 2, ...) => outer solid boundary; odd depth (1, 3, ...) => hole of its parent.
    holes_by_parent: dict[int, list[list[Point]]] = {}
    for i, (_area_i, _orig_i, loop_i) in enumerate(indexed):
        if depths[i] % 2 == 1 and parents[i] is not None:
            holes_by_parent.setdefault(parents[i], []).append(
                [Point(x=round(x, 2), y=round(y, 2)) for x, y in loop_i]
            )
    for i, (_area_i, _orig_i, loop_i) in enumerate(indexed):
        if depths[i] % 2 == 0:
            entities.append(
                HatchRegion(
                    boundary=[Point(x=round(x, 2), y=round(y, 2)) for x, y in loop_i],
                    holes=holes_by_parent.get(i, []),
                    pattern="ansi31",
                    origin="neural",
                    assurance="inferred",
                )
            )


def _dedup_consecutive(
    pts: list[tuple[float, float]], eps: float = 0.25
) -> list[tuple[float, float]]:
    if not pts:
        return []
    out = [pts[0]]
    for x, y in pts[1:]:
        if math.hypot(x - out[-1][0], y - out[-1][1]) > eps:
            out.append((x, y))
    return out


def svg_to_cad_ir(
    svg_text: str,
    *,
    image_width: int,
    image_height: int,
    generation_id: str | None = None,
    source_kind: str = "scan",
) -> CadIR:
    """Parse an Unlimited-SVG XML document into a CadIR in source-image pixel space."""
    root = ET.fromstring(svg_text)

    # Determine coordinate transform from SVG viewBox to (image_width, image_height)
    vb_raw = root.attrib.get("viewBox", "")
    vb_nums = [float(x) for x in _NUM_RE.findall(vb_raw)]
    if len(vb_nums) == 4 and vb_nums[2] > 0 and vb_nums[3] > 0:
        vx, vy, vw, vh = vb_nums
    else:
        vx, vy = 0.0, 0.0
        vw = _parse_float(root.attrib.get("width"), float(image_width))
        vh = _parse_float(root.attrib.get("height"), float(image_height))
        if vw <= 0:
            vw = float(image_width)
        if vh <= 0:
            vh = float(image_height)

    sx = image_width / vw
    sy = image_height / vh
    root_matrix: Matrix = (sx, 0.0, 0.0, sy, -vx * sx, -vy * sy)

    # Index all elements with an `id` so <use href="#..."/> can resolve them
    id_map: dict[str, ET.Element] = {}
    for elem in root.iter():
        eid = elem.attrib.get("id")
        if eid:
            id_map[eid] = elem

    entities: list[Entity] = []

    def _emit_subpath(
        raw_pts: list[tuple[float, float]],
        closed: bool,
        state: _InheritableState,
        *,
        emit_hatch: bool = True,
    ) -> list[tuple[float, float]]:
        pts_px = _dedup_consecutive([_apply_matrix(state.matrix, x, y) for x, y in raw_pts])
        if len(pts_px) < 2:
            return []
        line_class, width_class = _classify_layer(state)

        # Emit hatch region when filled with a section-hatching pattern
        if emit_hatch and closed and len(pts_px) >= 3 and _is_hatch_fill(state.fill):
            entities.append(
                HatchRegion(
                    boundary=[Point(x=round(x, 2), y=round(y, 2)) for x, y in pts_px],
                    pattern="ansi31",
                    origin="neural",
                    assurance="inferred",
                )
            )

        if _is_invisible_stroke(state.stroke) and (
            _is_white_fill(state.fill) or _is_non_hatch_url_fill(state.fill)
        ):
            return pts_px

        ev: list[str] = []
        mk_start = _marker_kind(state.marker_start)
        mk_end = _marker_kind(state.marker_end)
        if mk_start and not closed:
            ev.append(f"marker_start:{mk_start}")
        if mk_end and not closed:
            ev.append(f"marker_end:{mk_end}")
        if mk_start == "section_arrow" or mk_end == "section_arrow":
            width_class = "thin"

        if len(pts_px) == 2 and not closed:
            entities.append(
                Segment(
                    p1=Point(x=round(pts_px[0][0], 2), y=round(pts_px[0][1], 2)),
                    p2=Point(x=round(pts_px[1][0], 2), y=round(pts_px[1][1], 2)),
                    line_class=line_class,
                    width_class=width_class,
                    origin="neural",
                    assurance="inferred",
                    evidence=ev,
                )
            )
            return pts_px

        entities.append(
            Polyline(
                points=[Point(x=round(x, 2), y=round(y, 2)) for x, y in pts_px],
                closed=closed,
                line_class=line_class,
                width_class=width_class,
                origin="neural",
                assurance="inferred",
                evidence=ev,
            )
        )
        return pts_px

    def _walk(elem: ET.Element, parent_state: _InheritableState, depth: int = 0) -> None:
        if depth > 24:
            return
        tag = _local_tag(elem)
        if tag in ("defs", "metadata", "title", "desc", "style", "marker", "pattern", "clipPath"):
            return

        style = _parse_style(elem)
        if (
            style.get("display") == "none"
            or style.get("visibility") == "hidden"
            or _is_low_opacity(style, "opacity")
            or (_is_low_opacity(style, "stroke-opacity") and _is_low_opacity(style, "fill-opacity"))
        ):
            return

        state = _derive_state(parent_state, elem)

        if tag == "g" or tag == "svg":
            for child in elem:
                _walk(child, state, depth + 1)
            return

        if tag == "use":
            href = (
                elem.attrib.get("href")
                or elem.attrib.get("{http://www.w3.org/1999/xlink}href")
                or ""
            ).strip()
            if href.startswith("#"):
                target = id_map.get(href[1:])
                if target is not None:
                    ux = _parse_float(elem.attrib.get("x"), 0.0)
                    uy = _parse_float(elem.attrib.get("y"), 0.0)
                    # Unlimited-SVG occasionally defines <defs> symbols around viewBox vy
                    # while also placing <use y="..."> in viewBox coordinates, which would
                    # double-shift y off-canvas. Detect and subtract vy when needed.
                    if vy > 10.0 and uy > 10.0:
                        sample_ys: list[float] = []
                        for sub in target.iter():
                            for attr in ("y", "y1", "y2", "cy"):
                                if attr in sub.attrib:
                                    sample_ys.append(_parse_float(sub.attrib.get(attr)))
                        if (
                            sample_ys
                            and min(sample_ys) >= vy * 0.75
                            and (uy + min(sample_ys)) > vy + vh
                        ):
                            uy -= vy
                    use_state = _InheritableState(
                        matrix=_mul_matrix(state.matrix, (1.0, 0.0, 0.0, 1.0, ux, uy)),
                        stroke=state.stroke,
                        stroke_width=state.stroke_width,
                        stroke_dasharray=state.stroke_dasharray,
                        fill=state.fill,
                        font_size=state.font_size,
                        text_anchor=state.text_anchor,
                        marker_start=state.marker_start,
                        marker_end=state.marker_end,
                        group_ids=list(state.group_ids),
                    )
                    _walk(target, use_state, depth + 1)
            return

        if tag == "line":
            x1 = _parse_float(elem.attrib.get("x1"))
            y1 = _parse_float(elem.attrib.get("y1"))
            x2 = _parse_float(elem.attrib.get("x2"))
            y2 = _parse_float(elem.attrib.get("y2"))
            _emit_subpath([(x1, y1), (x2, y2)], False, state)
            return

        if tag == "rect":
            x = _parse_float(elem.attrib.get("x"))
            y = _parse_float(elem.attrib.get("y"))
            w = _parse_float(elem.attrib.get("width"))
            h = _parse_float(elem.attrib.get("height"))
            if w <= 0 or h <= 0:
                return
            # Ignore full-canvas white background rectangles
            if _is_invisible_stroke(state.stroke) and _is_white_fill(state.fill):
                return
            if _is_invisible_stroke(state.stroke) and w >= vw * 0.95 and h >= vh * 0.95:
                return
            raw_rx = elem.attrib.get("rx")
            raw_ry = elem.attrib.get("ry")
            rx = _parse_float(raw_rx, 0.0) if raw_rx is not None else 0.0
            ry = _parse_float(raw_ry, rx) if raw_ry is not None else rx
            if raw_rx is None and raw_ry is not None:
                rx = ry
            rx = max(0.0, min(rx, w * 0.5))
            ry = max(0.0, min(ry, h * 0.5))
            if rx > 0.5 and ry > 0.5:
                # Rounded rectangle / keyway slot capsule: build smooth outline
                pts: list[tuple[float, float]] = [(x + rx, y)]
                if w - 2 * rx > 0.5:
                    pts.append((x + w - rx, y))
                pts.extend(_svg_arc_to_points(x + w - rx, y, rx, ry, 0.0, 0, 1, x + w, y + ry))
                if h - 2 * ry > 0.5:
                    pts.append((x + w, y + h - ry))
                pts.extend(
                    _svg_arc_to_points(x + w, y + h - ry, rx, ry, 0.0, 0, 1, x + w - rx, y + h)
                )
                if w - 2 * rx > 0.5:
                    pts.append((x + rx, y + h))
                pts.extend(_svg_arc_to_points(x + rx, y + h, rx, ry, 0.0, 0, 1, x, y + h - ry))
                if h - 2 * ry > 0.5:
                    pts.append((x, y + ry))
                pts.extend(_svg_arc_to_points(x, y + ry, rx, ry, 0.0, 0, 1, x + rx, y))
                _emit_subpath(pts, True, state)
                return
            _emit_subpath([(x, y), (x + w, y), (x + w, y + h), (x, y + h)], True, state)
            return

        if tag == "circle":
            cx = _parse_float(elem.attrib.get("cx"))
            cy = _parse_float(elem.attrib.get("cy"))
            r = _parse_float(elem.attrib.get("r"))
            if r <= 0:
                return
            px, py = _apply_matrix(state.matrix, cx, cy)
            r_px = r * _matrix_scale(state.matrix)
            if r_px < 0.5:
                return
            line_class, width_class = _classify_layer(state)
            entities.append(
                Circle(
                    center=Point(x=round(px, 2), y=round(py, 2)),
                    radius=round(r_px, 2),
                    line_class=line_class,
                    width_class=width_class,
                    origin="neural",
                    assurance="inferred",
                )
            )
            return

        if tag == "ellipse":
            if _is_invisible_stroke(state.stroke) and (
                _is_white_fill(state.fill) or _is_non_hatch_url_fill(state.fill)
            ):
                return
            cx = _parse_float(elem.attrib.get("cx"))
            cy = _parse_float(elem.attrib.get("cy"))
            rx = _parse_float(elem.attrib.get("rx"))
            ry = _parse_float(elem.attrib.get("ry"))
            if rx <= 0 or ry <= 0:
                return
            if abs(rx - ry) <= max(rx, ry) * 0.05:
                px, py = _apply_matrix(state.matrix, cx, cy)
                r_px = 0.5 * (rx + ry) * _matrix_scale(state.matrix)
                if r_px >= 0.5:
                    line_class, width_class = _classify_layer(state)
                    entities.append(
                        Circle(
                            center=Point(x=round(px, 2), y=round(py, 2)),
                            radius=round(r_px, 2),
                            line_class=line_class,
                            width_class=width_class,
                            origin="neural",
                            assurance="inferred",
                        )
                    )
            else:
                pts = [
                    (
                        cx + rx * math.cos(2 * math.pi * k / 24),
                        cy + ry * math.sin(2 * math.pi * k / 24),
                    )
                    for k in range(24)
                ]
                _emit_subpath(pts, True, state)
            return

        if tag in ("polyline", "polygon"):
            nums = [float(x) for x in _NUM_RE.findall(elem.attrib.get("points", ""))]
            pts = [(nums[k], nums[k + 1]) for k in range(0, len(nums) - 1, 2)]
            _emit_subpath(pts, tag == "polygon", state)
            return

        if tag == "path":
            d = elem.attrib.get("d", "")
            if not d.strip():
                return
            subpaths = _parse_path_subpaths(d)
            is_hatched = _is_hatch_fill(state.fill)
            closed_loops: list[list[tuple[float, float]]] = []
            for pts, closed in subpaths:
                pts_px = _emit_subpath(pts, closed, state, emit_hatch=not is_hatched)
                if is_hatched and closed and len(pts_px) >= 3:
                    closed_loops.append(pts_px)
            if is_hatched and closed_loops:
                _emit_compound_hatch(closed_loops, entities)
            return

        if tag == "text":
            txt = "".join(elem.itertext()).strip()
            if not txt:
                return
            x = _parse_float(elem.attrib.get("x"))
            y = _parse_float(elem.attrib.get("y"))
            px, py = _apply_matrix(state.matrix, x, y)
            scale_factor = _matrix_scale(state.matrix)
            height_px = max(4.0, round(state.font_size * scale_factor, 2))
            rot = round(_matrix_rotation_deg(state.matrix), 1)
            anchor = "middle" if state.text_anchor == "middle" else "start"
            entities.append(
                TextEntity(
                    position=Point(x=round(px, 2), y=round(py, 2)),
                    text=txt,
                    height=height_px,
                    rotation=rot,
                    anchor=anchor,
                    line_class="dim",
                    width_class="thin",
                    origin="neural",
                    assurance="inferred",
                )
            )
            return

    init_state = _InheritableState(matrix=root_matrix)
    for child in root:
        _walk(child, init_state, 0)

    return CadIR(
        source=SourceInfo(
            generation_id=generation_id,
            image_width=image_width,
            image_height=image_height,
            kind=source_kind
            if source_kind in ("scan", "photo", "blank", "spec", "import")
            else "scan",
        ),
        entities=entities,
        digitization_status="review_required",
        recognizer_used="unlimited_svg",
    )
