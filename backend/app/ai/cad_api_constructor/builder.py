"""Parametric ``CadBuilder`` API and zero-``exec`` pure-AST Python interpreter.

Every operation builds canonical ``Feature3D`` / ``FeatureTreeCandidate`` nodes
that compile directly on ``infra/cad-kernel`` (FreeCAD 1.1.3 / OpenCascade),
preserving full downstream compatibility with EngineeringModelGraph (EMG),
the interactive 3D editor (``/cad/[id]/editor``), STEP/IGES/STL/topology.json,
and ESKD 2D drawing generation (``/drawing``).
"""

from __future__ import annotations

import ast
import difflib
import inspect
import math
import operator
import re
from dataclasses import dataclass, field
from typing import Any

from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate, ParamProvenance

_METRIC_COARSE_PITCH: dict[float, float] = {
    2.0: 0.4,
    2.5: 0.45,
    3.0: 0.5,
    4.0: 0.7,
    5.0: 0.8,
    6.0: 1.0,
    8.0: 1.25,
    10.0: 1.5,
    12.0: 1.75,
    14.0: 2.0,
    16.0: 2.0,
    18.0: 2.5,
    20.0: 2.5,
    22.0: 2.5,
    24.0: 3.0,
    27.0: 3.0,
    30.0: 3.5,
    36.0: 4.0,
    42.0: 4.5,
    48.0: 5.0,
}

_THREAD_RE = re.compile(
    r"^[MМ]\s*(\d+(?:[.,]\d+)?)(?:\s*[xх×*]\s*(\d+(?:[.,]\d+)?))?",
    re.IGNORECASE,
)
_RATIO_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*[:/]\s*(\d+(?:[.,]\d+)?)\s*$")


class CadApiScriptError(ValueError):
    """Raised when a VLM-authored CadBuilder script violates AST safety or geometry rules."""


@dataclass
class CadApiBuildResult:
    ok: bool
    refused: bool = False
    refusal_reason: str = ""
    candidate: FeatureTreeCandidate | None = None
    compatibility_spec: dict[str, Any] | None = None
    part_info: dict[str, Any] = field(default_factory=dict)
    pmi: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    soft_warnings: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    extra_diam_dims: list[float] = field(default_factory=list)
    extra_linear_dims: list[float] = field(default_factory=list)
    code: str = ""


def _f(val: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise CadApiScriptError(f"Parameter '{name}' must be a number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise CadApiScriptError(f"Parameter '{name}' must be finite")
    if positive and out <= 0:
        raise CadApiScriptError(f"Parameter '{name}' must be > 0, got {out:g}")
    return out


def _prov(params: dict[str, Any], detail: str) -> dict[str, ParamProvenance]:
    return {k: ParamProvenance(origin="stated", detail=detail) for k in params}


def _parse_metric_thread(spec: str | None) -> tuple[str, float, float | None] | None:
    if not spec or not isinstance(spec, str):
        return None
    s = spec.strip()
    m = _THREAD_RE.match(s)
    if not m:
        return None
    d = float(m.group(1).replace(",", "."))
    p = float(m.group(2).replace(",", ".")) if m.group(2) else _METRIC_COARSE_PITCH.get(d)
    return s, d, p


def _parse_taper_end_diameter(
    d_start: float,
    length: float,
    *,
    d_end: float | None = None,
    taper: str | None = None,
    angle_deg: float | None = None,
    expanding: bool = False,
) -> float:
    if d_end is not None:
        return _f(d_end, "d_end", positive=True)
    if taper is not None:
        m = _RATIO_RE.match(str(taper))
        if not m:
            raise CadApiScriptError(f"Invalid taper ratio {taper!r}; expected e.g. '7:24'")
        num = float(m.group(1).replace(",", "."))
        den = float(m.group(2).replace(",", "."))
        if den <= 0:
            raise CadApiScriptError(f"Invalid taper denominator in {taper!r}")
        delta = length * (num / den)
        out = d_start + delta if expanding else d_start - delta
        if out <= 0.1:
            out = d_start + delta
        return round(out, 4)
    if angle_deg is not None:
        ang = _f(angle_deg, "angle_deg", positive=True)
        delta = 2.0 * length * math.tan(math.radians(ang / 2.0))
        out = d_start + delta if expanding else d_start - delta
        if out <= 0.1:
            out = d_start + delta
        return round(out, 4)
    return d_start


def _normalize_placement(placement: Any) -> dict[str, Any] | None:
    if placement is None:
        return None
    if not isinstance(placement, dict):
        raise CadApiScriptError("placement must be a dict")
    if "origin" in placement and "axis" in placement:
        origin = [round(_f(v, "placement.origin"), 6) for v in placement["origin"]]
        axis = [round(_f(v, "placement.axis"), 6) for v in placement["axis"]]
        ref = [round(_f(v, "placement.ref"), 6) for v in (placement.get("ref") or [1.0, 0.0, 0.0])]
        if len(origin) != 3 or len(axis) != 3 or len(ref) != 3:
            raise CadApiScriptError("placement.origin/axis/ref must each have 3 coordinates")
        return {"origin": origin, "axis": axis, "ref": ref}
    if "position_mm" in placement:
        pos = [round(_f(v, "placement.position_mm"), 6) for v in placement["position_mm"]]
        axis = [
            round(_f(v, "placement.axis"), 6) for v in (placement.get("axis") or [0.0, 0.0, 1.0])
        ]
        angle = round(_f(placement.get("angle_deg", 0.0), "placement.angle_deg"), 6)
        if len(pos) != 3 or len(axis) != 3:
            raise CadApiScriptError("placement.position_mm and axis must have 3 coordinates")
        return {"position_mm": pos, "axis": axis, "angle_deg": angle}
    raise CadApiScriptError(
        "placement must contain either {origin, axis, ref} (feature) or {position_mm, axis, angle_deg} (body)"
    )


def _vec3(raw: Any, name: str) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise CadApiScriptError(f"Parameter '{name}' must be a 3-element (x, y, z) sequence")
    return (
        _f(raw[0], f"{name}[0]"),
        _f(raw[1], f"{name}[1]"),
        _f(raw[2], f"{name}[2]"),
    )


def _axis_angle_from_z(direction: Any) -> tuple[list[float], float]:
    """Compute (rotation_axis, angle_deg) mapping local +Z onto ``direction``."""
    dx, dy, dz = _vec3(direction, "direction")
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    if length <= 1e-9:
        raise CadApiScriptError("Parameter 'direction' must be a non-zero vector")
    dx /= length
    dy /= length
    dz /= length
    if dz > 1.0 - 1e-9:
        return [0.0, 0.0, 1.0], 0.0
    if dz < -1.0 + 1e-9:
        return [1.0, 0.0, 0.0], 180.0
    ax_x, ax_y = -dy, dx
    ax_len = math.hypot(ax_x, ax_y)
    axis = [round(ax_x / ax_len, 6), round(ax_y / ax_len, 6), 0.0]
    angle = round(math.degrees(math.acos(max(-1.0, min(1.0, dz)))), 6)
    return axis, angle


def _plane_frame_for_prism(
    plane: str, offset_mm: float, depth_mm: float, centered: bool
) -> dict[str, Any]:
    """Build body placement {position_mm, axis, angle_deg} for a prism on XY/YZ/XZ."""
    p = str(plane or "XY").strip().upper()
    if p == "XY":
        axis = [0.0, 0.0, 1.0]
        angle = 0.0
        normal = (0.0, 0.0, 1.0)
        pos = [0.0, 0.0, offset_mm]
    elif p == "YZ":
        inv_sqrt3 = round(1.0 / math.sqrt(3.0), 6)
        axis = [inv_sqrt3, inv_sqrt3, inv_sqrt3]
        angle = 120.0
        normal = (1.0, 0.0, 0.0)
        pos = [offset_mm, 0.0, 0.0]
    elif p == "XZ":
        axis = [1.0, 0.0, 0.0]
        angle = 90.0
        normal = (0.0, -1.0, 0.0)
        pos = [0.0, offset_mm, 0.0]
    else:
        raise CadApiScriptError(f"Unsupported prism plane {plane!r}; expected 'XY', 'YZ', or 'XZ'")
    if centered:
        half = depth_mm / 2.0
        pos = [pos[i] - normal[i] * half for i in range(3)]
    return {
        "position_mm": [round(v, 6) for v in pos],
        "axis": axis,
        "angle_deg": angle,
    }


def _contour_to_sketch(
    contour: Any, start: tuple[float, float] | None = None
) -> tuple[list[float], list[dict[str, Any]]]:
    """Convert polygon vertices [(x, y), ...] or segment dicts into kernel sketch params."""
    if not isinstance(contour, (list, tuple)) or len(contour) < 2:
        raise CadApiScriptError("extrude_sketch contour must have at least 2 items")
    if isinstance(contour[0], dict):
        segments: list[dict[str, Any]] = []
        for item in contour:
            if not isinstance(item, dict) or item.get("kind") not in ("line", "arc"):
                raise CadApiScriptError(f"Invalid sketch segment: {item!r}")
            seg: dict[str, Any] = {
                "kind": item["kind"],
                "to": [round(_f(item["to"][0], "to.x"), 5), round(_f(item["to"][1], "to.y"), 5)],
            }
            if item["kind"] == "arc":
                seg["center"] = [
                    round(_f(item["center"][0], "center.x"), 5),
                    round(_f(item["center"][1], "center.y"), 5),
                ]
                seg["clockwise"] = bool(item.get("clockwise", False))
            segments.append(seg)
        st = (
            [round(_f(start[0], "start.x"), 5), round(_f(start[1], "start.y"), 5)]
            if start is not None
            else [0.0, 0.0]
        )
        return st, segments

    pts: list[tuple[float, float]] = []
    for raw in contour:
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise CadApiScriptError(f"Sketch vertex must be (x, y), got {raw!r}")
        x, y = round(_f(raw[0], "x"), 5), round(_f(raw[1], "y"), 5)
        if not pts or math.hypot(x - pts[-1][0], y - pts[-1][1]) > 1e-4:
            pts.append((x, y))
    if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-4:
        pts.pop()
    if len(pts) < 3:
        raise CadApiScriptError("Polygon sketch needs at least 3 distinct vertices")
    # Remove strictly collinear adjacent vertices and downsample to <= 160 segments
    # so FreeCAD cad-kernel's 200-segment wire limit is never exceeded.
    cleaned: list[tuple[float, float]] = []
    n_pts = len(pts)
    for i in range(n_pts):
        p_prev = pts[(i - 1) % n_pts]
        p_curr = pts[i]
        p_next = pts[(i + 1) % n_pts]
        v1x, v1y = p_curr[0] - p_prev[0], p_curr[1] - p_prev[1]
        v2x, v2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
        cross = abs(v1x * v2y - v1y * v2x)
        if cross > 1e-6 or (v1x * v2x + v1y * v2y) < 0:
            cleaned.append(p_curr)
    if len(cleaned) >= 3:
        pts = cleaned
    if len(pts) > 160:
        stride = len(pts) / 160.0
        pts = [pts[int(i * stride)] for i in range(160)]
    x0, y0 = pts[0]
    segments = [{"kind": "line", "to": [x, y]} for x, y in pts[1:]]
    segments.append({"kind": "line", "to": [x0, y0]})
    return [x0, y0], segments


def _interp_radius_at(pts: list[dict[str, float]], z: float) -> float | None:
    """Interpolate radius at axial station z from ordered (r, z) polyline."""
    if not pts:
        return None
    z_min = min(p["z"] for p in pts)
    z_max = max(p["z"] for p in pts)
    if z < z_min - 1e-4 or z > z_max + 1e-4:
        return None
    best: float | None = None
    for i in range(len(pts) - 1):
        z0, r0 = pts[i]["z"], pts[i]["r"]
        z1, r1 = pts[i + 1]["z"], pts[i + 1]["r"]
        lo, hi = (z0, z1) if z0 <= z1 else (z1, z0)
        if lo - 1e-4 <= z <= hi + 1e-4:
            if abs(z1 - z0) <= 1e-6:
                r = min(r0, r1)
            else:
                t = max(0.0, min(1.0, (z - z0) / (z1 - z0)))
                r = r0 + t * (r1 - r0)
            best = r if best is None else min(best, r)
    return best


def _clip_rz_polyline(pts: list[dict[str, float]], z_max: float) -> list[dict[str, float]]:
    """Clip a stepped (r, z) polyline to z <= z_max without folding backwards."""
    if not pts:
        return []
    out: list[dict[str, float]] = []
    for idx in range(0, len(pts) - 1, 2):
        p0, p1 = pts[idx], pts[idx + 1]
        z0, r0 = float(p0["z"]), float(p0["r"])
        z1, r1 = float(p1["z"]), float(p1["r"])
        if z0 >= z_max - 1e-4:
            break
        if z1 <= z_max + 1e-4:
            out.append({"r": round(r0, 4), "z": round(z0, 4)})
            out.append({"r": round(r1, 4), "z": round(min(z1, z_max), 4)})
        else:
            t = (z_max - z0) / max(1e-9, z1 - z0)
            r_clip = r0 + t * (r1 - r0)
            out.append({"r": round(r0, 4), "z": round(z0, 4)})
            out.append({"r": round(r_clip, 4), "z": round(z_max, 4)})
            break
    return out


class CadBuilder:
    """Ergonomic SolidWorks/CadQuery-style parametric builder targeting FreeCAD cad-kernel."""

    def __init__(self, name: str = "Деталь", *, soft_mode: bool = False) -> None:
        self.part_info: dict[str, Any] = {
            "name": str(name or "Деталь"),
            "designation": None,
            "material": None,
            "scale": None,
            "archetype": "other",
            "default_roughness": None,
            "mass_kg": None,
            "sheet_format": None,
        }
        self._soft_mode: bool = bool(soft_mode)
        self.soft_warnings: list[str] = []
        self._assumptions: list[str] = []
        self._features: list[Feature3D] = []
        self._notes: list[str] = []
        self._refused: bool = False
        self._refusal_reason: str = ""
        self._body_extents: dict[int, dict[str, float]] = {}
        self._revolve_profiles: dict[int, list[dict[str, float]]] = {}
        self._revolve_bore_profiles: dict[int, list[dict[str, float]]] = {}
        self._boss_flange_spans: dict[int, list[tuple[float, float, float]]] = {}
        self._step_meta: dict[int, dict[str, list[dict[str, Any]]]] = {}
        self._extra_diam_dims: list[float] = []
        self._extra_linear_dims: list[float] = []
        self._used_base_bodies: set[int] = set()
        self._fuse_targets: set[int] = set()
        self._boolean_targets: set[int] = set()
        self._next_aux_body: int = 32
        self._pending_booleans: list[Feature3D] = []
        self._bolt_circles: list[dict[str, Any]] = []
        self._face_grooves: list[dict[str, Any]] = []
        self._cross_hole_meta: list[dict[str, Any]] = []
        self._sheet_metal_meta: dict[str, Any] | None = None
        self.pmi: dict[str, Any] = {
            "tolerances": [],
            "roughness": [],
            "datums": [],
            "gdt": [],
            "hardness": [],
            "technical_requirements": [],
            "default_roughness": None,
        }

    def _alloc_aux_body(self) -> int:
        while self._next_aux_body in self._used_base_bodies and self._next_aux_body < 511:
            self._next_aux_body += 1
        if self._next_aux_body > 511:
            raise CadApiScriptError("Exceeded maximum 511 multi-primitive bodies")
        idx = self._next_aux_body
        self._next_aux_body += 1
        return idx

    def _record_geom_pmi(
        self,
        kind: str,
        *,
        label: str | None = None,
        roughness: str | None = None,
        tolerance: str | None = None,
        nominal_mm: float | None = None,
    ) -> None:
        target = (label or kind).strip()
        if roughness:
            self.add_roughness(str(roughness), target=target)
        if tolerance:
            self.add_tolerance(target, str(tolerance), nominal_mm=nominal_mm)

    def _claim_base_body(self, body_index: int, *, boolean_op: str = "fuse") -> tuple[int, bool]:
        """Claim ``body_index`` for a base feature; auto-fuse/cut via aux body if already used."""
        target = int(body_index)
        if target not in self._used_base_bodies:
            if boolean_op in ("cut", "common"):
                raise CadApiScriptError(
                    f"Операция ({boolean_op}) на body_index={target} до создания тела невозможна: "
                    "сначала создайте базовое тело через op='add' или revolve_steps/extrude_*"
                )
            self._used_base_bodies.add(target)
            return target, False
        aux = self._alloc_aux_body()
        self._used_base_bodies.add(aux)
        self._boolean_targets.add(target)
        if boolean_op == "fuse":
            self._fuse_targets.add(target)
        self._pending_booleans.append(
            Feature3D(
                kind="boolean",
                params={
                    "operation": boolean_op,
                    "target_body_index": target,
                    "tool_body_index": aux,
                },
                param_provenance=_prov(
                    {"operation": boolean_op}, f"auto-boolean {boolean_op} via CAD API"
                ),
                confidence=0.9,
                body_index=target,
            )
        )
        return aux, True

    def set_part(
        self,
        name: str | None = None,
        designation: str | None = None,
        material: str | None = None,
        scale: str | None = None,
        archetype: str | None = None,
        default_roughness: str | None = None,
        mass_kg: float | str | None = None,
        sheet_format: str | None = None,
        assumptions: list[str] | None = None,
    ) -> None:
        if name:
            self.part_info["name"] = str(name).strip()
        if designation:
            self.part_info["designation"] = str(designation).strip()
        if material:
            self.part_info["material"] = str(material).strip()
        if scale:
            self.part_info["scale"] = str(scale).strip()
        if archetype:
            self.part_info["archetype"] = str(archetype).strip()
        if default_roughness:
            val = str(default_roughness).strip()
            self.part_info["default_roughness"] = val
            self.pmi["default_roughness"] = val
        if mass_kg is not None:
            self.part_info["mass_kg"] = str(mass_kg).strip()
        if sheet_format:
            self.part_info["sheet_format"] = str(sheet_format).strip()
        if assumptions:
            items = [assumptions] if isinstance(assumptions, str) else list(assumptions)
            for raw_item in items:
                text = str(raw_item).strip()
                if text and text not in self._assumptions:
                    self._assumptions.append(text)

    def note_assumption(
        self,
        parameter: str,
        assumed_mm: float | int | str | None = None,
        reason: str = "",
    ) -> None:
        """Record an explicit dimension assumption when a single-view drawing omits depth/thickness."""
        param_str = str(parameter or "").strip() or "параметр"
        reason_str = str(reason or "").strip()
        if assumed_mm is not None:
            if isinstance(assumed_mm, str):
                raw_str = assumed_mm.strip()
                if raw_str:
                    try:
                        val = _f(float(raw_str.replace(",", ".")), "assumed_mm")
                        text = f"Угадан размер '{param_str}' = {val:g} мм"
                    except ValueError:
                        text = f"Угадан размер '{param_str}' = {raw_str}"
                else:
                    text = f"Угадан размер '{param_str}'"
            else:
                val = _f(assumed_mm, "assumed_mm")
                text = f"Угадан размер '{param_str}' = {val:g} мм"
        else:
            text = f"Угадан размер '{param_str}'"
        if reason_str:
            text = f"{text} ({reason_str})"
        if text not in self._assumptions:
            self._assumptions.append(text)

    def set_technical_requirements(self, items: list[str] | tuple[str, ...] | str) -> None:
        if isinstance(items, str):
            lines = [ln.strip() for ln in items.splitlines() if ln.strip()]
        elif isinstance(items, (list, tuple)):
            lines = [str(it).strip() for it in items if str(it).strip()]
        else:
            raise CadApiScriptError(
                "set_technical_requirements expects a list of strings or a string"
            )
        self.pmi["technical_requirements"] = lines

    def add_tolerance(self, target: str, tolerance: str, nominal_mm: float | None = None) -> None:
        entry: dict[str, Any] = {
            "target": str(target).strip(),
            "tolerance": str(tolerance).strip(),
        }
        if nominal_mm is not None:
            entry["nominal_mm"] = round(_f(nominal_mm, "nominal_mm"), 4)
        if entry["tolerance"] and entry not in self.pmi["tolerances"]:
            self.pmi["tolerances"].append(entry)

    def add_roughness(self, value: str, target: str | None = None, default: bool = False) -> None:
        val = str(value).strip()
        if not val:
            return
        if default:
            self.pmi["default_roughness"] = val
            self.part_info["default_roughness"] = val
            return
        entry = {"value": val, "target": str(target).strip() if target else None}
        if entry not in self.pmi["roughness"]:
            self.pmi["roughness"].append(entry)

    def add_datum(self, symbol: str, target: str | None = None) -> None:
        sym = str(symbol).strip()
        if not sym:
            return
        entry = {"symbol": sym, "target": str(target).strip() if target else None}
        if entry not in self.pmi["datums"]:
            self.pmi["datums"].append(entry)

    def add_gdt(
        self,
        symbol: str,
        value_mm: float | str,
        datum: str | None = None,
        target: str | None = None,
        text: str | None = None,
    ) -> None:
        sym = str(symbol).strip()
        val_str = f"{value_mm:g}" if isinstance(value_mm, (int, float)) else str(value_mm).strip()
        dat = str(datum).strip() if datum else None
        label = str(text).strip() if text else " ".join(p for p in (sym, val_str, dat) if p)
        entry = {
            "symbol": sym,
            "value": val_str,
            "datum": dat,
            "target": str(target).strip() if target else None,
            "text": label,
        }
        if entry not in self.pmi["gdt"]:
            self.pmi["gdt"].append(entry)

    def add_hardness(self, text: str, target: str | None = None) -> None:
        val = str(text).strip()
        if not val:
            return
        entry = {"text": val, "target": str(target).strip() if target else None}
        if entry not in self.pmi["hardness"]:
            self.pmi["hardness"].append(entry)

    def note(self, text: str) -> None:
        if text:
            self._notes.append(str(text).strip())

    def finish(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def build(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def finalize(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def done(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def commit(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def close(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def compile(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def export(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def save(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def render(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def validate(self, *args: Any, **kwargs: Any) -> CadBuilder:
        return self

    def arc_points(
        self,
        cx: float,
        cy: float,
        r: float,
        start_deg: float,
        end_deg: float,
        steps: int = 16,
    ) -> list[tuple[float, float]]:
        """Sample circular arc points [(x, y), ...] from start_deg to end_deg."""
        c_x = _f(cx, "cx")
        c_y = _f(cy, "cy")
        rad = _f(r, "r", positive=True)
        a0 = math.radians(_f(start_deg, "start_deg"))
        a1 = math.radians(_f(end_deg, "end_deg"))
        n = max(2, min(64, int(steps)))
        return [
            (
                round(c_x + rad * math.cos(a0 + (a1 - a0) * i / n), 4),
                round(c_y + rad * math.sin(a0 + (a1 - a0) * i / n), 4),
            )
            for i in range(n + 1)
        ]

    def refuse(self, reason: str) -> None:
        self._refused = True
        self._refusal_reason = str(
            reason or "Недостаточно размеров на чертеже для построения 3D"
        ).strip()

    def _add(self, kind: str, params: dict[str, Any], detail: str, body_index: int = 0) -> None:
        bi = int(body_index)
        if kind not in (
            "extrude",
            "revolve",
            "loft",
            "sweep",
            "brep",
            "brep_step",
            "boolean",
            "thread",
        ):
            violation: str | None = None
            if kind in ("hole", "groove", "keyway", "pocket", "intersect", "cut_prism") and (
                bi in self._fuse_targets
            ):
                violation = (
                    f"Элемент '{kind}' на body_index={bi} объявлен после объединения (fuse) тел. "
                    f"Ядро FreeCAD применяет локальные элементы ДО булевых операций, поэтому '{kind}' "
                    "не затронет присоединённые части. Объяви элемент раньше (до второго базового "
                    "примитива) или замени вырез на CSG: "
                    "cad.cylinder(diameter_mm=..., height_mm=..., base=(x,y,z), direction=(dx,dy,dz), op='cut') "
                    "или cad.box(size_x_mm=..., size_y_mm=..., size_z_mm=..., base=(x,y,z), op='cut')."
                )
            elif kind in ("chamfer", "fillet", "boss", "rib", "shell") and (
                bi in self._boolean_targets
            ):
                violation = (
                    f"Элемент '{kind}' на body_index={bi} объявлен после булевой операции (fuse/cut). "
                    "Ядро FreeCAD применяет локальные элементы ДО булевых операций. Объяви элемент "
                    "раньше (до второго базового примитива) или строй форму через CSG-примитивы "
                    "(cad.cylinder(..., op='add'|'cut') / cad.box(..., op='add'|'cut') / cad.prism(..., op='add'|'cut'))."
                )
            if violation is not None:
                if self._soft_mode:
                    self.soft_warnings.append(violation)
                    self._notes.append(violation)
                    return
                raise CadApiScriptError(violation)
        self._features.append(
            Feature3D(
                kind=kind,  # type: ignore[arg-type]
                params=params,
                param_provenance=_prov(params, detail),
                confidence=0.9,
                body_index=bi,
            )
        )

    def _steps_to_rz(
        self,
        steps: list[Any],
        *,
        start_z: float = 0.0,
        internal: bool = False,
        body_index: int = 0,
    ) -> tuple[list[dict[str, float]], float, list[dict[str, Any]]]:
        if not isinstance(steps, (list, tuple)) or not steps:
            raise CadApiScriptError("steps must be a non-empty list")
        pts: list[dict[str, float]] = []
        threads: list[dict[str, Any]] = []
        z = float(start_z)
        for idx, raw in enumerate(steps):
            d_end: float | None = None
            taper: str | None = None
            angle_deg: float | None = None
            expanding = False
            thread_spec: str | None = None
            pitch_val: float | None = None
            tolerance_val: str | None = None
            roughness_val: str | None = None
            if isinstance(raw, (list, tuple)):
                if len(raw) == 2:
                    d = _f(raw[0], f"steps[{idx}].d", positive=True)
                    length = _f(raw[1], f"steps[{idx}].l", positive=True)
                elif len(raw) == 3:
                    d = _f(raw[0], f"steps[{idx}].d", positive=True)
                    length = _f(raw[1], f"steps[{idx}].l", positive=True)
                    if isinstance(raw[2], dict):
                        meta = raw[2]
                        d_end = meta.get("d_end")
                        taper = meta.get("taper") or meta.get("taper_ratio")
                        angle_deg = meta.get("angle_deg")
                        expanding = bool(meta.get("expanding", False))
                        thread_spec = meta.get("thread")
                        pitch_val = meta.get("pitch") or meta.get("pitch_mm")
                        tolerance_val = meta.get("tolerance") or meta.get("fit") or meta.get("note")
                        roughness_val = meta.get("roughness") or meta.get("ra")
                    else:
                        d_end = _f(raw[2], f"steps[{idx}].d_end", positive=True)
                elif len(raw) == 4 and isinstance(raw[3], dict):
                    d = _f(raw[0], f"steps[{idx}].d", positive=True)
                    length = _f(raw[1], f"steps[{idx}].l", positive=True)
                    if raw[2] is not None:
                        d_end = _f(raw[2], f"steps[{idx}].d_end", positive=True)
                    meta = raw[3]
                    taper = meta.get("taper") or meta.get("taper_ratio")
                    angle_deg = meta.get("angle_deg")
                    expanding = bool(meta.get("expanding", False))
                    thread_spec = meta.get("thread")
                    pitch_val = meta.get("pitch") or meta.get("pitch_mm")
                    tolerance_val = meta.get("tolerance") or meta.get("fit") or meta.get("note")
                    roughness_val = meta.get("roughness") or meta.get("ra")
                else:
                    raise CadApiScriptError(f"Step tuple must have 2..4 items, got {raw!r}")
            elif isinstance(raw, dict):
                d_val = next(
                    (
                        raw[k]
                        for k in ("d", "d_start", "start_diameter_mm", "diameter_mm", "diameter")
                        if raw.get(k) is not None
                    ),
                    None,
                )
                d = _f(d_val, f"steps[{idx}].d", positive=True)
                l_val = next(
                    (raw[k] for k in ("l", "length_mm", "length", "len") if raw.get(k) is not None),
                    None,
                )
                length = _f(l_val, f"steps[{idx}].l", positive=True)
                d_end = raw.get("d_end", raw.get("end_diameter_mm"))
                taper = raw.get("taper") or raw.get("taper_ratio")
                angle_deg = raw.get("angle_deg")
                expanding = bool(raw.get("expanding", False))
                thread_spec = raw.get("thread")
                pitch_val = raw.get("pitch") or raw.get("pitch_mm")
                tolerance_val = raw.get("tolerance") or raw.get("fit") or raw.get("note")
                roughness_val = raw.get("roughness") or raw.get("ra")
            else:
                raise CadApiScriptError(f"Unsupported step item: {raw!r}")

            d2 = _parse_taper_end_diameter(
                d,
                length,
                d_end=d_end,
                taper=taper,
                angle_deg=angle_deg,
                expanding=expanding,
            )
            pts.append({"r": round(d / 2.0, 4), "z": round(z, 4)})
            z_next = z + length
            pts.append({"r": round(d2 / 2.0, 4), "z": round(z_next, 4)})
            slot = "bore" if internal else "outer"
            self._step_meta.setdefault(int(body_index), {}).setdefault(slot, []).append(
                {
                    "z_start": round(z, 4),
                    "z_end": round(z_next, 4),
                    "diameter_mm": round(d, 4),
                    "tolerance": str(tolerance_val).strip() if tolerance_val else None,
                    "roughness": str(roughness_val).strip() if roughness_val else None,
                    "thread": str(thread_spec).strip() if thread_spec else None,
                }
            )
            if tolerance_val:
                self.add_tolerance(
                    f"{'bore' if internal else 'outer'} Ø{d:g}",
                    str(tolerance_val),
                    nominal_mm=d,
                )
            if roughness_val:
                self.add_roughness(
                    str(roughness_val),
                    target=f"{'bore' if internal else 'outer'} Ø{d:g}",
                )
            if thread_spec:
                parsed = _parse_metric_thread(str(thread_spec))
                t_spec = parsed[0] if parsed else str(thread_spec)
                t_d = parsed[1] if parsed else d
                t_p = float(pitch_val) if pitch_val else (parsed[2] if parsed else None)
                threads.append(
                    {
                        "spec": t_spec,
                        "diameter_mm": t_d,
                        "length_mm": round(length, 4),
                        "axial_start_mm": round(z, 4),
                        "pitch_mm": t_p,
                        "internal": internal,
                        "body_index": body_index,
                    }
                )
            z = z_next
        return pts, z, threads

    def revolve_steps(
        self,
        outer: list[Any],
        bore: list[Any] | None = None,
        bore_start_mm: float = 0.0,
        bore_from: str = "left",
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
    ) -> float:
        """Build a stepped/tapered body of revolution along +Z; returns total length."""
        outer_pts, total_z, ext_threads = self._steps_to_rz(
            outer, start_z=0.0, internal=False, body_index=body_index
        )
        params: dict[str, Any] = {"profile_points": outer_pts}
        int_threads: list[dict[str, Any]] = []
        if bore:
            raw_bore_pts, bore_len, _ = self._steps_to_rz(
                bore, start_z=0.0, internal=True, body_index=body_index
            )
            if str(bore_from).lower() == "right":
                b_start = max(0.0, total_z - _f(bore_start_mm, "bore_start_mm") - bore_len)
            else:
                b_start = _f(bore_start_mm, "bore_start_mm")
            bore_pts, bore_end_z, int_threads = self._steps_to_rz(
                bore, start_z=b_start, internal=True, body_index=body_index
            )
            if bore_end_z > total_z + 1.0:
                if not self._soft_mode:
                    raise CadApiScriptError(
                        f"Bore total axial end ({bore_end_z:g} mm) exceeds outer total length "
                        f"({total_z:g} mm) — a step is missing or too short in outer profile"
                    )
                warn = (
                    f"длина расточки ({bore_end_z:g} мм) превышает наружную длину "
                    f"({total_z:g} мм) — расточка обрезана до {total_z:g} мм"
                )
                self.soft_warnings.append(warn)
                self._notes.append(warn)
                bore_pts = _clip_rz_polyline(bore_pts, total_z)
            # Validate per-station wall thickness so swapped outer/bore diameters
            # produce a clear diagnostic instead of an opaque OpenCascade 422.
            for idx in range(0, len(bore_pts) - 1, 2):
                bz0, br0 = bore_pts[idx]["z"], bore_pts[idx]["r"]
                bz1, br1 = bore_pts[idx + 1]["z"], bore_pts[idx + 1]["r"]
                z_mid = 0.5 * (bz0 + bz1)
                outer_r = _interp_radius_at(outer_pts, z_mid)
                bore_r_max = max(br0, br1)
                if outer_r is not None and bore_r_max >= outer_r - 0.1:
                    if not self._soft_mode:
                        raise CadApiScriptError(
                            f"At z={bz0:g}..{bz1:g} mm, bore Ø{2 * bore_r_max:g} >= outer Ø{2 * outer_r:g} "
                            f"(zero/negative wall thickness) — check outer vs internal bore diameters"
                        )
                    safe_r = max(0.5, round(outer_r - 1.0, 4))
                    bore_pts[idx]["r"] = min(br0, safe_r)
                    bore_pts[idx + 1]["r"] = min(br1, safe_r)
                    warn = (
                        f"на участке z={bz0:g}..{bz1:g} мм расточка Ø{2 * bore_r_max:g} >= "
                        f"наружного Ø{2 * outer_r:g} — ограничена до Ø{2 * safe_r:g}"
                    )
                    self.soft_warnings.append(warn)
                    self._notes.append(warn)
            # Extend bore slightly past open end faces so OpenCascade boolean cut is clean.
            if bore_pts and bore_pts[0]["z"] <= 0.05:
                bore_pts[0]["z"] = -0.05
            if (
                bore_pts
                and total_z - 0.05 <= bore_pts[-1]["z"] <= total_z + 0.05
                and (len(bore_pts) < 2 or bore_pts[-2]["z"] < total_z + 0.05 - 1e-4)
            ):
                bore_pts[-1]["z"] = round(total_z + 0.05, 4)
            if bore_pts:
                params["bore_points"] = bore_pts
        norm_place = _normalize_placement(placement)
        if norm_place:
            params["placement"] = norm_place
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "rotation"
        eff_body, is_aux = self._claim_base_body(body_index)
        if not is_aux:
            self._revolve_profiles[eff_body] = list(outer_pts)
            if params.get("bore_points"):
                self._revolve_bore_profiles[eff_body] = list(params["bore_points"])
            r_max = max(p["r"] for p in outer_pts)
            self._body_extents[eff_body] = {
                "kind": 1.0,
                "x_min": -r_max,
                "x_max": r_max,
                "y_min": -r_max,
                "y_max": r_max,
                "z_min": 0.0,
                "z_max": total_z,
                "r_max": r_max,
            }
        self._add("revolve", params, "revolve_steps via CAD API", body_index=eff_body)
        for t in (*ext_threads, *int_threads):
            self.thread(
                spec=t["spec"],
                diameter_mm=t["diameter_mm"],
                length_mm=t["length_mm"],
                axial_start_mm=t["axial_start_mm"],
                pitch_mm=t["pitch_mm"],
                internal=t["internal"],
                body_index=t["body_index"],
            )
        return round(total_z, 4)

    def revolve_profile(
        self,
        outer_rz: list[Any],
        bore_rz: list[Any] | None = None,
        bore_runs: list[list[Any]] | None = None,
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
    ) -> float:
        """Build a body of revolution from explicit [(r, z), ...] polyline points."""

        def _conv(raw_pts: list[Any], label: str) -> list[dict[str, float]]:
            out: list[dict[str, float]] = []
            for p in raw_pts:
                if isinstance(p, dict):
                    r, z = _f(p["r"], f"{label}.r"), _f(p["z"], f"{label}.z")
                elif isinstance(p, (list, tuple)) and len(p) == 2:
                    r, z = _f(p[0], f"{label}.r"), _f(p[1], f"{label}.z")
                else:
                    raise CadApiScriptError(f"Invalid (r, z) point in {label}: {p!r}")
                if r < 0:
                    raise CadApiScriptError(f"Negative radius in {label}: {r}")
                out.append({"r": round(r, 4), "z": round(z, 4)})
            if len(out) < 2:
                raise CadApiScriptError(f"{label} needs at least 2 points")
            return out

        outer_pts = _conv(outer_rz, "outer_rz")
        z_max = max(p["z"] for p in outer_pts)
        z_min = min(p["z"] for p in outer_pts)
        params: dict[str, Any] = {"profile_points": outer_pts}

        def _validate_bore_wall(bp: list[dict[str, float]], label: str) -> list[dict[str, float]]:
            for idx in range(len(bp) - 1):
                bz0, br0 = bp[idx]["z"], bp[idx]["r"]
                bz1, br1 = bp[idx + 1]["z"], bp[idx + 1]["r"]
                z_mid = 0.5 * (bz0 + bz1)
                outer_r = _interp_radius_at(outer_pts, z_mid)
                bore_r_max = max(br0, br1)
                if outer_r is not None and bore_r_max >= outer_r - 0.1:
                    if not self._soft_mode:
                        raise CadApiScriptError(
                            f"At z={bz0:g}..{bz1:g} mm in {label}, bore Ø{2 * bore_r_max:g} >= "
                            f"outer Ø{2 * outer_r:g} (zero/negative wall thickness)"
                        )
                    safe_r = max(0.5, round(outer_r - 1.0, 4))
                    bp[idx]["r"] = min(br0, safe_r)
                    bp[idx + 1]["r"] = min(br1, safe_r)
                    warn = (
                        f"на участке z={bz0:g}..{bz1:g} мм расточка Ø{2 * bore_r_max:g} >= "
                        f"наружного Ø{2 * outer_r:g} — ограничена до Ø{2 * safe_r:g}"
                    )
                    self.soft_warnings.append(warn)
                    self._notes.append(warn)
            return bp

        if bore_runs:
            runs = []
            for idx, run in enumerate(bore_runs):
                bp = _validate_bore_wall(_conv(run, f"bore_runs[{idx}]"), f"bore_runs[{idx}]")
                if bp[0]["z"] <= z_min + 0.05:
                    bp[0]["z"] = round(z_min - 0.05, 4)
                if bp[-1]["z"] >= z_max - 0.05:
                    bp[-1]["z"] = round(z_max + 0.05, 4)
                runs.append(bp)
            params["bore_runs"] = runs
        elif bore_rz:
            bp = _validate_bore_wall(_conv(bore_rz, "bore_rz"), "bore_rz")
            if bp[0]["z"] <= z_min + 0.05:
                bp[0]["z"] = round(z_min - 0.05, 4)
            if bp[-1]["z"] >= z_max - 0.05:
                bp[-1]["z"] = round(z_max + 0.05, 4)
            params["bore_points"] = bp
        norm_place = _normalize_placement(placement)
        if norm_place:
            params["placement"] = norm_place
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "rotation"
        eff_body, is_aux = self._claim_base_body(body_index)
        if not is_aux:
            self._revolve_profiles[eff_body] = list(outer_pts)
            if params.get("bore_points"):
                self._revolve_bore_profiles[eff_body] = list(params["bore_points"])
            r_max = max(p["r"] for p in outer_pts)
            self._body_extents[eff_body] = {
                "kind": 1.0,
                "x_min": -r_max,
                "x_max": r_max,
                "y_min": -r_max,
                "y_max": r_max,
                "z_min": z_min,
                "z_max": z_max,
                "r_max": r_max,
            }
        self._add("revolve", params, "revolve_profile via CAD API", body_index=eff_body)
        return round(z_max - z_min, 4)

    def extrude_box(
        self,
        width_mm: float,
        height_mm: float,
        depth_mm: float,
        corner_radius_mm: float | None = None,
        centered: bool = False,
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
        boolean_op: str = "fuse",
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        w = _f(width_mm, "width_mm", positive=True)
        h = _f(height_mm, "height_mm", positive=True)
        d = _f(depth_mm, "depth_mm", positive=True)
        self._record_geom_pmi("extrude_box", label=label, roughness=roughness, tolerance=tolerance)
        if centered and corner_radius_mm is None:
            pts = [
                (-w / 2.0, -h / 2.0),
                (w / 2.0, -h / 2.0),
                (w / 2.0, h / 2.0),
                (-w / 2.0, h / 2.0),
            ]
            self.extrude_sketch(
                pts, depth_mm=d, body_index=body_index, placement=placement, boolean_op=boolean_op
            )
            return
        params: dict[str, Any] = {"width_mm": w, "height_mm": h, "depth_mm": d}
        if corner_radius_mm is not None and float(corner_radius_mm) > 0:
            params["corner_radius_mm"] = _f(corner_radius_mm, "corner_radius_mm", positive=True)
        norm_place = _normalize_placement(placement)
        if norm_place:
            params["placement"] = norm_place
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, is_aux = self._claim_base_body(body_index, boolean_op=boolean_op)
        if not is_aux:
            self._body_extents[eff_body] = {
                "kind": 2.0,
                "x_min": 0.0,
                "x_max": w,
                "y_min": 0.0,
                "y_max": h,
                "z_min": 0.0,
                "z_max": d,
                "w": w,
                "h": h,
                "d": d,
            }
        self._add("extrude", params, "extrude_box via CAD API", body_index=eff_body)

    def cut_box(
        self,
        width_mm: float,
        height_mm: float,
        depth_mm: float,
        position_mm: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        axis: list[float] | tuple[float, float, float] = (0.0, 0.0, 1.0),
        angle_deg: float = 0.0,
        centered: bool = False,
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Boolean-subtract a box from body_index at any 3D position/orientation."""
        self.extrude_box(
            width_mm=width_mm,
            height_mm=height_mm,
            depth_mm=depth_mm,
            centered=centered,
            body_index=body_index,
            placement={
                "position_mm": list(position_mm),
                "axis": list(axis),
                "angle_deg": float(angle_deg),
            },
            boolean_op="cut",
            roughness=roughness,
            tolerance=tolerance,
            label=label,
        )

    def cut_cylinder(
        self,
        diameter_mm: float,
        depth_mm: float,
        position_mm: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        axis: list[float] | tuple[float, float, float] = (0.0, 0.0, 1.0),
        angle_deg: float = 0.0,
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Boolean-subtract a cylinder from body_index at any 3D position/orientation."""
        d = _f(diameter_mm, "diameter_mm", positive=True)
        depth = _f(depth_mm, "depth_mm", positive=True)
        self._record_geom_pmi(
            f"Ø{d:g}", label=label, roughness=roughness, tolerance=tolerance, nominal_mm=d
        )
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op="cut")
        params: dict[str, Any] = {
            "profile_points": [
                {"r": round(d / 2.0, 4), "z": 0.0},
                {"r": round(d / 2.0, 4), "z": round(depth, 4)},
            ],
            "placement": _normalize_placement(
                {
                    "position_mm": list(position_mm),
                    "axis": list(axis),
                    "angle_deg": float(angle_deg),
                }
            ),
        }
        self._add("revolve", params, "cut_cylinder via CAD API", body_index=eff_body)

    def extrude_cylinder(
        self,
        diameter_mm: float,
        depth_mm: float,
        bore_diameter_mm: float | None = None,
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        d = _f(diameter_mm, "diameter_mm", positive=True)
        depth = _f(depth_mm, "depth_mm", positive=True)
        self._record_geom_pmi(
            f"Ø{d:g}", label=label, roughness=roughness, tolerance=tolerance, nominal_mm=d
        )
        bore = None
        if bore_diameter_mm is not None and float(bore_diameter_mm) > 0:
            bd = _f(bore_diameter_mm, "bore_diameter_mm", positive=True)
            if bd >= d:
                raise CadApiScriptError("bore_diameter_mm must be smaller than diameter_mm")
            bore = [(bd, depth)]
        self.revolve_steps(
            outer=[(d, depth)],
            bore=bore,
            body_index=body_index,
            placement=placement,
        )

    def extrude_polygon(
        self,
        sides: int,
        depth_mm: float,
        across_flats_mm: float | None = None,
        circumdiameter_mm: float | None = None,
        bore_diameter_mm: float | None = None,
        rotation_deg: float = 0.0,
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        n = int(sides)
        if n < 3 or n > 64:
            raise CadApiScriptError(f"sides must be 3..64, got {n}")
        depth = _f(depth_mm, "depth_mm", positive=True)
        self._record_geom_pmi(
            "extrude_polygon", label=label, roughness=roughness, tolerance=tolerance
        )
        if across_flats_mm is not None:
            s = _f(across_flats_mm, "across_flats_mm", positive=True)
            radius = (s / 2.0) / math.cos(math.pi / n)
        elif circumdiameter_mm is not None:
            radius = _f(circumdiameter_mm, "circumdiameter_mm", positive=True) / 2.0
        else:
            raise CadApiScriptError("extrude_polygon needs across_flats_mm or circumdiameter_mm")
        rot = math.radians(_f(rotation_deg, "rotation_deg"))
        pts = [
            (
                round(radius * math.cos(rot + 2.0 * math.pi * k / n), 5),
                round(radius * math.sin(rot + 2.0 * math.pi * k / n), 5),
            )
            for k in range(n)
        ]
        eff_body = self.extrude_sketch(
            pts, depth_mm=depth, body_index=body_index, placement=placement
        )
        if bore_diameter_mm is not None and float(bore_diameter_mm) > 0:
            self.hole(
                diameter_mm=_f(bore_diameter_mm, "bore_diameter_mm", positive=True),
                center_x_mm=0.0,
                center_y_mm=0.0,
                through=True,
                body_index=eff_body,
            )

    def extrude_sketch(
        self,
        contour: list[Any] | None = None,
        depth_mm: float = 0.0,
        start: tuple[float, float] | None = None,
        body_index: int = 0,
        placement: dict[str, Any] | None = None,
        points: list[Any] | None = None,
        boolean_op: str = "fuse",
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> int:
        raw_contour = contour if contour is not None else points
        depth = _f(depth_mm, "depth_mm", positive=True)
        self._record_geom_pmi(
            "extrude_sketch", label=label, roughness=roughness, tolerance=tolerance
        )
        sketch_start, segments = _contour_to_sketch(raw_contour, start=start)
        params: dict[str, Any] = {
            "sketch_start": sketch_start,
            "sketch_profile": segments,
            "depth_mm": depth,
        }
        norm_place = _normalize_placement(placement)
        if norm_place:
            params["placement"] = norm_place
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "plate"
        eff_body, is_aux = self._claim_base_body(body_index, boolean_op=boolean_op)
        if not is_aux:
            xs = [sketch_start[0], *(s["to"][0] for s in segments)]
            ys = [sketch_start[1], *(s["to"][1] for s in segments)]
            self._body_extents[eff_body] = {
                "kind": 3.0,
                "x_min": min(xs),
                "x_max": max(xs),
                "y_min": min(ys),
                "y_max": max(ys),
                "z_min": 0.0,
                "z_max": depth,
            }
        self._add("extrude", params, "extrude_sketch via CAD API", body_index=eff_body)
        return eff_body

    # ── Global-coordinate CSG primitives (strict call-order fuse/cut) ────

    @staticmethod
    def _validate_csg_op(op: str) -> str:
        val = str(op or "add").strip().lower()
        if val in ("add", "fuse"):
            return "fuse"
        if val == "cut":
            return "cut"
        if val in ("common", "intersect"):
            return "common"
        raise CadApiScriptError(f"Parameter 'op' must be 'add', 'cut', or 'common', got {op!r}")

    def cylinder(
        self,
        diameter_mm: float,
        height_mm: float,
        base: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        direction: list[float] | tuple[float, float, float] = (0.0, 0.0, 1.0),
        op: str = "add",
        bore_diameter_mm: float | None = None,
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Add or cut a cylinder along any 3D direction in global mm coordinates."""
        bool_op = self._validate_csg_op(op)
        d = _f(diameter_mm, "diameter_mm", positive=True)
        h = _f(height_mm, "height_mm", positive=True)
        self._record_geom_pmi(
            f"Ø{d:g}", label=label, roughness=roughness, tolerance=tolerance, nominal_mm=d
        )
        bx, by, bz = _vec3(base, "base")
        axis, angle = _axis_angle_from_z(direction)
        r = round(d / 2.0, 4)
        params: dict[str, Any] = {
            "profile_points": [{"r": r, "z": 0.0}, {"r": r, "z": round(h, 4)}],
            "placement": {
                "position_mm": [round(bx, 6), round(by, 6), round(bz, 6)],
                "axis": axis,
                "angle_deg": angle,
            },
        }
        if bore_diameter_mm is not None and float(bore_diameter_mm) > 0:
            bd = _f(bore_diameter_mm, "bore_diameter_mm", positive=True)
            if bd >= d:
                raise CadApiScriptError("bore_diameter_mm must be smaller than diameter_mm")
            rb = round(bd / 2.0, 4)
            params["bore_points"] = [{"r": rb, "z": -0.05}, {"r": rb, "z": round(h + 0.05, 4)}]
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op=bool_op)
        self._add("revolve", params, f"cylinder ({op}) via CAD API", body_index=eff_body)

    def cone(
        self,
        diameter1_mm: float,
        diameter2_mm: float,
        height_mm: float,
        base: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        direction: list[float] | tuple[float, float, float] = (0.0, 0.0, 1.0),
        op: str = "add",
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Add or cut a cone/frustum along any 3D direction in global mm coordinates."""
        bool_op = self._validate_csg_op(op)
        d1 = _f(diameter1_mm, "diameter1_mm")
        d2 = _f(diameter2_mm, "diameter2_mm")
        if d1 < 0 or d2 < 0 or (d1 <= 0 and d2 <= 0):
            raise CadApiScriptError(
                "cone requires non-negative diameter1_mm and diameter2_mm with at least one > 0"
            )
        h = _f(height_mm, "height_mm", positive=True)
        self._record_geom_pmi("cone", label=label, roughness=roughness, tolerance=tolerance)
        bx, by, bz = _vec3(base, "base")
        axis, angle = _axis_angle_from_z(direction)
        params: dict[str, Any] = {
            "profile_points": [
                {"r": round(d1 / 2.0, 4), "z": 0.0},
                {"r": round(d2 / 2.0, 4), "z": round(h, 4)},
            ],
            "placement": {
                "position_mm": [round(bx, 6), round(by, 6), round(bz, 6)],
                "axis": axis,
                "angle_deg": angle,
            },
        }
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op=bool_op)
        self._add("revolve", params, f"cone ({op}) via CAD API", body_index=eff_body)

    def box(
        self,
        size_x_mm: float,
        size_y_mm: float,
        size_z_mm: float,
        base: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        centered: bool = False,
        op: str = "add",
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Add or cut an axis-aligned box in global mm coordinates."""
        bool_op = self._validate_csg_op(op)
        sx = _f(size_x_mm, "size_x_mm", positive=True)
        sy = _f(size_y_mm, "size_y_mm", positive=True)
        sz = _f(size_z_mm, "size_z_mm", positive=True)
        self._record_geom_pmi("box", label=label, roughness=roughness, tolerance=tolerance)
        bx, by, bz = _vec3(base, "base")
        if centered:
            pos = [round(bx - sx / 2.0, 6), round(by - sy / 2.0, 6), round(bz - sz / 2.0, 6)]
        else:
            pos = [round(bx, 6), round(by, 6), round(bz, 6)]
        params: dict[str, Any] = {
            "width_mm": sx,
            "height_mm": sy,
            "depth_mm": sz,
            "placement": {
                "position_mm": pos,
                "axis": [0.0, 0.0, 1.0],
                "angle_deg": 0.0,
            },
        }
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op=bool_op)
        self._add("extrude", params, f"box ({op}) via CAD API", body_index=eff_body)

    def revolve(
        self,
        profile_rz: list[Any],
        base: list[float] | tuple[float, float, float] = (0.0, 0.0, 0.0),
        direction: list[float] | tuple[float, float, float] = (0.0, 0.0, 1.0),
        op: str = "add",
        bore_rz: list[Any] | None = None,
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
    ) -> None:
        """Add or cut a revolved (r, z) profile along any 3D direction."""
        bool_op = self._validate_csg_op(op)
        self._record_geom_pmi("revolve", label=label, roughness=roughness, tolerance=tolerance)

        def _conv_rz(raw_pts: list[Any], label: str) -> list[dict[str, float]]:
            out: list[dict[str, float]] = []
            for p in raw_pts:
                if isinstance(p, dict):
                    r_val, z_val = _f(p["r"], f"{label}.r"), _f(p["z"], f"{label}.z")
                elif isinstance(p, (list, tuple)) and len(p) == 2:
                    r_val, z_val = _f(p[0], f"{label}.r"), _f(p[1], f"{label}.z")
                else:
                    raise CadApiScriptError(f"Invalid (r, z) point in {label}: {p!r}")
                if r_val < 0:
                    raise CadApiScriptError(f"Negative radius in {label}: {r_val}")
                out.append({"r": round(r_val, 4), "z": round(z_val, 4)})
            if len(out) < 2:
                raise CadApiScriptError(f"{label} needs at least 2 points")
            return out

        outer_pts = _conv_rz(profile_rz, "profile_rz")
        z_min = min(p["z"] for p in outer_pts)
        z_max = max(p["z"] for p in outer_pts)
        bx, by, bz = _vec3(base, "base")
        axis, angle = _axis_angle_from_z(direction)
        params: dict[str, Any] = {
            "profile_points": outer_pts,
            "placement": {
                "position_mm": [round(bx, 6), round(by, 6), round(bz, 6)],
                "axis": axis,
                "angle_deg": angle,
            },
        }
        if bore_rz:
            bp = _conv_rz(bore_rz, "bore_rz")
            for idx in range(len(bp) - 1):
                bz0, br0 = bp[idx]["z"], bp[idx]["r"]
                bz1, br1 = bp[idx + 1]["z"], bp[idx + 1]["r"]
                z_mid = 0.5 * (bz0 + bz1)
                outer_r = _interp_radius_at(outer_pts, z_mid)
                bore_r_max = max(br0, br1)
                if outer_r is not None and bore_r_max >= outer_r - 0.1:
                    if not self._soft_mode:
                        raise CadApiScriptError(
                            f"At z={bz0:g}..{bz1:g} mm in bore_rz, bore Ø{2 * bore_r_max:g} >= "
                            f"outer Ø{2 * outer_r:g} (zero/negative wall thickness)"
                        )
                    safe_r = max(0.5, round(outer_r - 1.0, 4))
                    bp[idx]["r"] = min(br0, safe_r)
                    bp[idx + 1]["r"] = min(br1, safe_r)
                    warn = (
                        f"на участке z={bz0:g}..{bz1:g} мм расточка Ø{2 * bore_r_max:g} >= "
                        f"наружного Ø{2 * outer_r:g} — ограничена до Ø{2 * safe_r:g}"
                    )
                    self.soft_warnings.append(warn)
                    self._notes.append(warn)
            if bp[0]["z"] <= z_min + 0.05:
                bp[0]["z"] = round(z_min - 0.05, 4)
            if bp[-1]["z"] >= z_max - 0.05:
                bp[-1]["z"] = round(z_max + 0.05, 4)
            params["bore_points"] = bp
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op=bool_op)
        self._add("revolve", params, f"revolve ({op}) via CAD API", body_index=eff_body)

    def prism(
        self,
        points: list[Any],
        depth_mm: float | None = None,
        plane: str = "XY",
        offset_mm: float = 0.0,
        centered: bool = False,
        op: str = "add",
        body_index: int = 0,
        roughness: str | None = None,
        tolerance: str | None = None,
        label: str | None = None,
        span: list[float] | tuple[float, float] | None = None,
        span_mm: list[float] | tuple[float, float] | None = None,
    ) -> None:
        """Add, cut, or intersect an extruded 2D polygon on plane XY (+Z), YZ (+X), or XZ (-Y).

        When ``span=(lo, hi)`` (or ``span_mm=(lo, hi)``) is provided, the extrusion spans
        strictly across ``[min(lo, hi), max(lo, hi)]`` along the plane's perpendicular axis
        (``Z`` for ``XY``, ``X`` for ``YZ``, ``Y`` for ``XZ``), eliminating sign confusion.
        """
        bool_op = self._validate_csg_op(op)
        eff_span = span if span is not None else span_mm
        eff_centered = bool(centered)
        if eff_span is not None:
            if not isinstance(eff_span, (list, tuple)) or len(eff_span) != 2:
                raise CadApiScriptError(
                    f"prism 'span' must be a 2-tuple (min_mm, max_mm), got {eff_span!r}"
                )
            c0 = _f(eff_span[0], "span[0]")
            c1 = _f(eff_span[1], "span[1]")
            lo, hi = (c0, c1) if c0 <= c1 else (c1, c0)
            d = hi - lo
            if d <= 1e-6:
                raise CadApiScriptError(f"prism 'span' must have positive length, got {eff_span!r}")
            p_norm = str(plane or "XY").strip().upper()
            # XZ plane extrudes along -Y, so starting at y=hi spans strictly [lo, hi].
            off = hi if p_norm == "XZ" else lo
            eff_centered = False
        else:
            if depth_mm is None:
                raise CadApiScriptError("prism requires either 'depth_mm' or 'span=(lo, hi)'")
            d = _f(depth_mm, "depth_mm", positive=True)
            off = _f(offset_mm, "offset_mm")
        self._record_geom_pmi("prism", label=label, roughness=roughness, tolerance=tolerance)
        sketch_start, segments = _contour_to_sketch(points)
        placement = _plane_frame_for_prism(plane, off, d, eff_centered)
        params: dict[str, Any] = {
            "sketch_start": sketch_start,
            "sketch_profile": segments,
            "depth_mm": d,
            "placement": placement,
        }
        if self.part_info.get("archetype") == "other":
            self.part_info["archetype"] = "prismatic"
        eff_body, _is_aux = self._claim_base_body(body_index, boolean_op=bool_op)
        self._add("extrude", params, f"prism ({op}) via CAD API", body_index=eff_body)

    def sheet_metal_bend(
        self,
        flanges_mm: list[float],
        turns: list[int],
        radius_mm: float,
        thickness_mm: float,
        width_mm: float,
        bend_angles_deg: list[float] | None = None,
        body_index: int = 0,
    ) -> None:
        from app.ai.sheet_metal import bent_section

        flanges = [_f(v, "flanges_mm", positive=True) for v in flanges_mm]
        turn_vals = [int(v) for v in turns]
        rad = _f(radius_mm, "radius_mm", positive=True)
        thick = _f(thickness_mm, "thickness_mm", positive=True)
        width = _f(width_mm, "width_mm", positive=True)
        angles = (
            [_f(v, "bend_angles_deg", positive=True) for v in bend_angles_deg]
            if bend_angles_deg
            else None
        )
        sketch = bent_section(flanges, turn_vals, rad, thick, angles)
        self.part_info["archetype"] = "sheet_metal"
        self._sheet_metal_meta = {
            "flanges_mm": flanges,
            "turns": turn_vals,
            "bend_radius_mm": rad,
            "thickness_mm": thick,
            "width_mm": width,
        }
        self._add(
            "extrude",
            {"sketch_profile": sketch, "depth_mm": width},
            "sheet_metal_bend via CAD API",
            body_index=body_index,
        )

    def hole(
        self,
        diameter_mm: float,
        center_x_mm: float = 0.0,
        center_y_mm: float = 0.0,
        through: bool = True,
        depth_mm: float | None = None,
        from_face: str = "zmax",
        entry_offset_mm: float = 0.0,
        thread: str | None = None,
        pitch_mm: float | None = None,
        placement: dict[str, Any] | None = None,
        on_plane: str | None = None,
        inclination_deg: float | None = None,
        radial_direction: str = "outward",
        tolerance: str | None = None,
        roughness: str | None = None,
        label: str | None = None,
        body_index: int = 0,
    ) -> None:
        d = _f(diameter_mm, "diameter_mm", positive=True)
        pilot_d = d
        parsed_thread = _parse_metric_thread(thread) if thread else None
        if parsed_thread is not None:
            t_spec, t_d, t_p = parsed_thread
            eff_p = _f(pitch_mm, "pitch_mm", positive=True) if pitch_mm else t_p
            if eff_p and t_d - eff_p > 0.5:
                pilot_d = round(t_d - eff_p, 3)
        if tolerance:
            self.add_tolerance(label or f"hole Ø{d:g}", str(tolerance), nominal_mm=d)
        if roughness:
            self.add_roughness(str(roughness), target=label or f"hole Ø{d:g}")
        params: dict[str, Any] = {
            "diameter_mm": pilot_d,
            "through": bool(through),
        }
        if not through:
            params["depth_mm"] = _f(depth_mm, "depth_mm", positive=True)
        cx = round(_f(center_x_mm, "center_x_mm"), 4)
        cy = round(_f(center_y_mm, "center_y_mm"), 4)
        eff_from_face = str(from_face) if str(from_face) in ("zmin", "zmax") else "zmax"
        norm_place = _normalize_placement(placement)
        if norm_place is None and on_plane is not None:
            plane = str(on_plane).lower()
            ext = self._body_extents.get(int(body_index)) or {}
            xmin, xmax = float(ext.get("x_min", 0.0)), float(ext.get("x_max", 100.0))
            ymin, ymax = float(ext.get("y_min", 0.0)), float(ext.get("y_max", 100.0))
            zmin, zmax = float(ext.get("z_min", 0.0)), float(ext.get("z_max", 100.0))
            plane_map = {
                "top": ([cx, cy, zmax], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]),
                "bottom": ([cx, cy, zmin], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]),
                "front": ([cx, ymin, cy], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]),
                "back": ([cx, ymax, cy], [0.0, -1.0, 0.0], [1.0, 0.0, 0.0]),
                "left": ([xmin, cx, cy], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
                "right": ([xmax, cx, cy], [-1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
            }
            if plane not in plane_map:
                raise CadApiScriptError(
                    f"Unknown on_plane {on_plane!r}; expected top|bottom|front|back|left|right"
                )
            orig, ax, rf = plane_map[plane]
            norm_place = {"origin": orig, "axis": ax, "ref": rf}

        # Universal flange protection on stepped bodies of revolution:
        # 1) Never drill a flange hole into thin air on the narrower tail end.
        # 2) Never let through=True gouge a semicircular groove down a narrower shaft neck.
        if (
            norm_place is None
            and inclination_deg is None
            and int(body_index) in self._revolve_profiles
        ):
            outer_pts = self._revolve_profiles[int(body_index)]
            boss_spans = self._boss_flange_spans.get(int(body_index), ())
            z_min = min([p["z"] for p in outer_pts] + [bz0 for bz0, _bz1, _rb in boss_spans])
            z_max = max([p["z"] for p in outer_pts] + [bz1 for _bz0, bz1, _rb in boss_spans])
            r_center = math.hypot(cx, cy)
            r_need = r_center + pilot_d / 2.0 - 0.05
            r_at_zmin = _interp_radius_at(outer_pts, z_min + 0.05) or 0.0
            r_at_zmax = _interp_radius_at(outer_pts, z_max - 0.05) or 0.0
            for bz0, bz1, rb in boss_spans:
                if bz0 <= z_min + 0.05 <= bz1:
                    r_at_zmin = max(r_at_zmin, rb)
                if bz0 <= z_max - 0.05 <= bz1:
                    r_at_zmax = max(r_at_zmax, rb)
            if eff_from_face == "zmax" and r_at_zmax < r_need and r_at_zmin >= r_need:
                eff_from_face = "zmin"
            elif eff_from_face == "zmin" and r_at_zmin < r_need and r_at_zmax >= r_need:
                eff_from_face = "zmax"
            if through:
                has_narrower_step = any(float(p["r"]) < r_need for p in outer_pts)
                if has_narrower_step:
                    raw_spans: list[tuple[float, float]] = []
                    for i in range(len(outer_pts) - 1):
                        z0, r0 = float(outer_pts[i]["z"]), float(outer_pts[i]["r"])
                        z1, r1 = float(outer_pts[i + 1]["z"]), float(outer_pts[i + 1]["r"])
                        if min(r0, r1) >= r_need and z1 > z0 + 1e-4:
                            raw_spans.append((z0, z1))
                    for bz0, bz1, rb in boss_spans:
                        if rb >= r_need and bz1 > bz0 + 1e-4:
                            raw_spans.append((bz0, bz1))
                    valid_spans: list[tuple[float, float]] = []
                    for sz0, sz1 in sorted(raw_spans):
                        if valid_spans and sz0 <= valid_spans[-1][1] + 0.05:
                            valid_spans[-1] = (valid_spans[-1][0], max(valid_spans[-1][1], sz1))
                        else:
                            valid_spans.append((sz0, sz1))
                    chosen_span: tuple[float, float] | None = None
                    if valid_spans:
                        if eff_from_face == "zmin" and valid_spans[0][0] <= z_min + 0.05:
                            chosen_span = valid_spans[0]
                        elif eff_from_face == "zmax" and valid_spans[-1][1] >= z_max - 0.05:
                            chosen_span = valid_spans[-1]
                        else:
                            chosen_span = max(valid_spans, key=lambda sp: sp[1] - sp[0])
                    if chosen_span is not None and (chosen_span[1] - chosen_span[0]) > 0.5:
                        seg_z0, seg_z1 = chosen_span
                        norm_place = {
                            "origin": [cx, cy, round(seg_z0 - 0.5, 4)],
                            "axis": [0.0, 0.0, 1.0],
                            "ref": [1.0, 0.0, 0.0],
                        }
                        params["through"] = False
                        params["depth_mm"] = round((seg_z1 - seg_z0) + 1.0, 4)

                # Guard against unrealistic L/D > 12 off-axis axial gun-barrel tunnels
                # through a long stepped shaft when bolt_circle/hole omitted depth_mm.
                if r_center > 0.5:
                    tunnel_z0, tunnel_z1 = (
                        (
                            float(norm_place["origin"][2]) + 0.5,
                            float(norm_place["origin"][2]) + float(params["depth_mm"]) - 0.5,
                        )
                        if norm_place is not None
                        and isinstance(params.get("depth_mm"), (int, float))
                        else (z_min, z_max)
                    )
                    tunnel_len = max(0.0, tunnel_z1 - tunnel_z0)
                    max_sane_through = max(60.0, 12.0 * pilot_d)
                    if tunnel_len > max_sane_through:
                        step_segs: list[tuple[float, float, float]] = []
                        for i in range(len(outer_pts) - 1):
                            sz0, sr0 = float(outer_pts[i]["z"]), float(outer_pts[i]["r"])
                            sz1, sr1 = float(outer_pts[i + 1]["z"]), float(outer_pts[i + 1]["r"])
                            if sz1 > sz0 + 1e-4:
                                step_segs.append((sz0, sz1, max(sr0, sr1)))
                        flange_len: float | None = None
                        if step_segs:
                            ordered = (
                                step_segs if eff_from_face == "zmin" else list(reversed(step_segs))
                            )
                            r_entry = ordered[0][2]
                            acc_len = 0.0
                            for sz0, sz1, sr in ordered:
                                if sr <= r_entry - max(1.5, 0.06 * r_entry):
                                    break
                                acc_len += sz1 - sz0
                            if 0.5 < acc_len <= max_sane_through:
                                flange_len = acc_len
                        clamped_len = (
                            flange_len
                            if flange_len is not None
                            else min(tunnel_len, max(4.0 * pilot_d, 25.0))
                        )
                        if eff_from_face == "zmin":
                            norm_place = {
                                "origin": [cx, cy, round(z_min - 0.5, 4)],
                                "axis": [0.0, 0.0, 1.0],
                                "ref": [1.0, 0.0, 0.0],
                            }
                        else:
                            norm_place = {
                                "origin": [cx, cy, round(z_max + 0.5, 4)],
                                "axis": [0.0, 0.0, -1.0],
                                "ref": [1.0, 0.0, 0.0],
                            }
                        params["through"] = False
                        params["depth_mm"] = round(clamped_len + 0.5, 4)
                        warn = (
                            f"осевое отверстие Ø{d:g} на радиусе {r_center:g} мм с through=True "
                            f"давало нереалистичную сквозную глубину {tunnel_len:g} мм "
                            f"(L/D={tunnel_len / pilot_d:.0f}) — глубина ограничена фланцем "
                            f"({clamped_len:g} мм); укажите through=False, depth_mm=... или cross_hole"
                        )
                        if warn not in self.soft_warnings:
                            self.soft_warnings.append(warn)
                            self._notes.append(warn)

        if norm_place:
            params["placement"] = norm_place
        else:
            params["center_x_mm"] = cx
            params["center_y_mm"] = cy
            params["from_face"] = eff_from_face
            if entry_offset_mm and float(entry_offset_mm) > 0:
                params["entry_offset_mm"] = round(_f(entry_offset_mm, "entry_offset_mm"), 4)
            if inclination_deg is not None:
                params["axis"] = "inclined"
                params["inclination_deg"] = _f(inclination_deg, "inclination_deg", positive=True)
                params["radial_direction"] = (
                    "inward" if str(radial_direction).lower() == "inward" else "outward"
                )
        self._add("hole", params, "hole via CAD API", body_index=body_index)
        if parsed_thread is not None and inclination_deg is None:
            t_spec, t_d, t_p = parsed_thread
            t_params: dict[str, Any] = {
                "spec": t_spec,
                "diameter_mm": t_d,
                "internal": True,
                "center_x_mm": cx,
                "center_y_mm": cy,
                "from_face": eff_from_face,
            }
            eff_p = _f(pitch_mm, "pitch_mm", positive=True) if pitch_mm else t_p
            if eff_p:
                t_params["pitch_mm"] = eff_p
            if depth_mm:
                t_params["length_mm"] = _f(depth_mm, "depth_mm", positive=True)
            elif params.get("depth_mm"):
                t_params["length_mm"] = round(max(1.0, float(params["depth_mm"]) - 1.0), 4)
            self._add("thread", t_params, f"thread {t_spec} on hole", body_index=body_index)

    def bolt_circle(
        self,
        count: int,
        pcd_mm: float,
        hole_diameter_mm: float,
        through: bool = True,
        depth_mm: float | None = None,
        start_angle_deg: float = 0.0,
        spacing_deg: float | None = None,
        from_face: str = "zmax",
        entry_offset_mm: float = 0.0,
        center_x_mm: float = 0.0,
        center_y_mm: float = 0.0,
        thread: str | None = None,
        pitch_mm: float | None = None,
        inclination_deg: float | None = None,
        radial_direction: str = "outward",
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        n = int(count)
        if n < 1 or n > 64:
            raise CadApiScriptError(f"bolt_circle count must be 1..64, got {n}")
        r = _f(pcd_mm, "pcd_mm", positive=True) / 2.0
        step = _f(spacing_deg, "spacing_deg") if spacing_deg is not None else (360.0 / n)
        cx0 = _f(center_x_mm, "center_x_mm")
        cy0 = _f(center_y_mm, "center_y_mm")
        ang0 = _f(start_angle_deg, "start_angle_deg")
        bc_entry: dict[str, Any] = {
            "count": n,
            "bolt_circle_diameter_mm": round(2.0 * r, 4),
            "hole_diameter_mm": _f(hole_diameter_mm, "hole_diameter_mm", positive=True),
            "start_angle_deg": round(ang0, 4),
            "from_face": str(from_face),
            "through": bool(through),
            "body_index": int(body_index),
        }
        if depth_mm is not None:
            bc_entry["depth_mm"] = _f(depth_mm, "depth_mm", positive=True)
        if inclination_deg is not None:
            bc_entry["axis_mode"] = "inclined"
            bc_entry["inclination_deg"] = _f(inclination_deg, "inclination_deg", positive=True)
            bc_entry["radial_direction"] = (
                "inward" if str(radial_direction).lower() == "inward" else "outward"
            )
        if thread:
            bc_entry["thread"] = str(thread).strip()
        self._bolt_circles.append(bc_entry)
        for i in range(n):
            a = math.radians(ang0 + i * step)
            self.hole(
                diameter_mm=hole_diameter_mm,
                center_x_mm=round(cx0 + r * math.cos(a), 4),
                center_y_mm=round(cy0 + r * math.sin(a), 4),
                through=through,
                depth_mm=depth_mm,
                from_face=from_face,
                entry_offset_mm=entry_offset_mm,
                thread=thread,
                pitch_mm=pitch_mm,
                inclination_deg=inclination_deg,
                radial_direction=radial_direction,
                tolerance=tolerance if i == 0 else None,
                roughness=roughness if i == 0 else None,
                body_index=body_index,
            )

    def cross_hole(
        self,
        diameter_mm: float,
        axial_z_mm: float,
        count: int = 1,
        angle_deg: float = 0.0,
        spacing_deg: float | None = None,
        through: bool = True,
        depth_mm: float | None = None,
        single_wall: bool = False,
        counterbore_diameter_mm: float | None = None,
        counterbore_depth_mm: float | None = None,
        inner_counterbore_diameter_mm: float | None = None,
        inner_counterbore_depth_mm: float | None = None,
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        n = int(count)
        if n < 1 or n > 32:
            raise CadApiScriptError(f"cross_hole count must be 1..32, got {n}")
        d = _f(diameter_mm, "diameter_mm", positive=True)
        z = _f(axial_z_mm, "axial_z_mm")
        step = _f(spacing_deg, "spacing_deg") if spacing_deg is not None else (360.0 / n)
        ang0 = _f(angle_deg, "angle_deg")
        if tolerance:
            self.add_tolerance(f"cross_hole Ø{d:g}", str(tolerance), nominal_mm=d)
        if roughness:
            self.add_roughness(str(roughness), target=f"cross_hole Ø{d:g}")
        outer_pts = self._revolve_profiles.get(int(body_index)) or []
        bore_pts = self._revolve_bore_profiles.get(int(body_index)) or []
        r_outer = _interp_radius_at(outer_pts, z) if outer_pts else None
        r_bore = _interp_radius_at(bore_pts, z) if bore_pts else None
        eff_through = bool(through)
        eff_depth = depth_mm
        if single_wall and eff_through and r_outer and r_bore and r_outer > r_bore:
            eff_through = False
            eff_depth = round(max(r_outer - 0.5 * r_bore, r_outer - r_bore + 1.5), 4)
        for i in range(n):
            ang = round(ang0 + i * step, 4)
            params: dict[str, Any] = {
                "axis": "radial",
                "diameter_mm": d,
                "center_x_mm": 0.0,
                "center_y_mm": 0.0,
                "axial_position_mm": z,
                "angle_deg": ang,
                "through": eff_through,
            }
            if not eff_through:
                params["depth_mm"] = _f(eff_depth, "depth_mm", positive=True)
            self._add("hole", params, "cross_hole via CAD API", body_index=body_index)
            meta_entry: dict[str, Any] = {
                "diameter_mm": d,
                "axial_position_mm": z,
                "angle_deg": ang,
                "through": eff_through,
                "body_index": int(body_index),
            }
            if not eff_through and eff_depth is not None:
                meta_entry["depth_mm"] = float(eff_depth)
            if counterbore_diameter_mm is not None or counterbore_depth_mm is not None:
                if counterbore_diameter_mm is None or counterbore_depth_mm is None:
                    if not self._soft_mode:
                        raise CadApiScriptError(
                            "cross_hole counterbore requires both counterbore_diameter_mm "
                            "and counterbore_depth_mm"
                        )
                    if counterbore_diameter_mm is not None:
                        cbd = _f(counterbore_diameter_mm, "counterbore_diameter_mm", positive=True)
                        cbh = round(min(2.5, max(0.5, 0.2 * cbd)), 4)
                        warn = f"цековка Ø{cbd:g} без глубины — принята глубина {cbh:g} мм"
                        self.soft_warnings.append(warn)
                        self._notes.append(warn)
                    else:
                        cbd = cbh = 0.0
                else:
                    cbd = _f(counterbore_diameter_mm, "counterbore_diameter_mm", positive=True)
                    cbh = _f(counterbore_depth_mm, "counterbore_depth_mm", positive=True)
                if cbd > d + 1e-3 and cbh > 0.0:
                    self._extra_diam_dims.append(cbd)
                    self._extra_linear_dims.append(cbh)
                    meta_entry["counterbore_diameter_mm"] = cbd
                    meta_entry["counterbore_depth_mm"] = cbh
                    cb_params: dict[str, Any] = {
                        "axis": "radial",
                        "diameter_mm": cbd,
                        "center_x_mm": 0.0,
                        "center_y_mm": 0.0,
                        "axial_position_mm": z,
                        "angle_deg": ang,
                        "through": False,
                        "depth_mm": cbh,
                    }
                    self._add(
                        "hole",
                        cb_params,
                        "cross_hole counterbore via CAD API",
                        body_index=body_index,
                    )
            if inner_counterbore_diameter_mm is not None or inner_counterbore_depth_mm is not None:
                icbd_check = (
                    _f(
                        inner_counterbore_diameter_mm,
                        "inner_counterbore_diameter_mm",
                        positive=True,
                    )
                    if inner_counterbore_diameter_mm is not None
                    else None
                )
                # Ignore redundant inner counterbore when VLM sets inner_counterbore_diameter_mm <= d.
                if icbd_check is not None and icbd_check <= d + 1e-3:
                    icbd = icbh = 0.0
                elif icbd_check is None or inner_counterbore_depth_mm is None:
                    if not self._soft_mode:
                        raise CadApiScriptError(
                            "cross_hole inner counterbore requires both "
                            "inner_counterbore_diameter_mm and inner_counterbore_depth_mm"
                        )
                    icbd = icbd_check or 0.0
                    icbh = round(min(2.5, max(0.5, 0.2 * icbd)), 4) if icbd > 0 else 0.0
                else:
                    icbd = icbd_check
                    icbh = _f(
                        inner_counterbore_depth_mm, "inner_counterbore_depth_mm", positive=True
                    )
                if icbd > d + 1e-3 and icbh > 0.0:
                    self._extra_diam_dims.append(icbd)
                    self._extra_linear_dims.append(icbh)
                    meta_entry["inner_counterbore_diameter_mm"] = icbd
                    meta_entry["inner_counterbore_depth_mm"] = icbh
                    rb_local = float(r_bore or 0.0)
                    if rb_local > 0.0:
                        rad_ang = math.radians(ang)
                        # Rotate +Z by +90 deg around (-sin(a), cos(a), 0) -> (cos(a), sin(a), 0)
                        ax_x, ax_y = -math.sin(rad_ang), math.cos(rad_ang)
                        self.cut_cylinder(
                            diameter_mm=round(icbd, 4),
                            depth_mm=round(rb_local + icbh, 4),
                            position_mm=[0.0, 0.0, round(z, 4)],
                            axis=[round(ax_x, 6), round(ax_y, 6), 0.0],
                            angle_deg=90.0,
                            body_index=body_index,
                        )
            self._cross_hole_meta.append(meta_entry)

    def _add_profile_op(
        self,
        kind: str,
        *,
        profile: str = "rectangle",
        depth_mm: float,
        center_x_mm: float = 0.0,
        center_y_mm: float = 0.0,
        diameter_mm: float | None = None,
        inner_diameter_mm: float | None = None,
        width_mm: float | None = None,
        height_mm: float | None = None,
        sketch: list[Any] | None = None,
        sketch_start: tuple[float, float] | None = None,
        on_plane: str | None = None,
        axial_start_mm: float | None = None,
        placement: dict[str, Any] | None = None,
        body_index: int = 0,
    ) -> None:
        params: dict[str, Any] = {
            "profile": str(profile),
            "depth_mm": _f(depth_mm, "depth_mm", positive=True),
        }
        norm_place = _normalize_placement(placement)
        if norm_place:
            params["placement"] = norm_place
        else:
            params["center_x_mm"] = round(_f(center_x_mm, "center_x_mm"), 4)
            params["center_y_mm"] = round(_f(center_y_mm, "center_y_mm"), 4)
            if on_plane and str(on_plane).lower() not in ("zmax", "zmin"):
                params["on_plane"] = str(on_plane)
            if axial_start_mm is not None:
                params["axial_start_mm"] = round(_f(axial_start_mm, "axial_start_mm"), 4)
        if profile == "circle":
            params["diameter_mm"] = _f(diameter_mm, "diameter_mm", positive=True)
            if inner_diameter_mm is not None:
                params["inner_diameter_mm"] = _f(
                    inner_diameter_mm, "inner_diameter_mm", positive=True
                )
        elif profile in ("rectangle", "slot"):
            params["width_mm"] = _f(width_mm, "width_mm", positive=True)
            params["height_mm"] = _f(height_mm, "height_mm", positive=True)
        elif profile == "sketch":
            if not sketch:
                raise CadApiScriptError(f"{kind}(profile='sketch') requires sketch contour")
            st, segs = _contour_to_sketch(sketch, start=sketch_start)
            params["sketch_start"] = st
            params["sketch_profile"] = segs
        else:
            raise CadApiScriptError(f"Unsupported profile {profile!r} for {kind}")
        if (
            kind == "boss"
            and profile == "circle"
            and axial_start_mm is not None
            and norm_place is None
            and abs(params.get("center_x_mm", 0.0)) < 1e-4
            and abs(params.get("center_y_mm", 0.0)) < 1e-4
        ):
            r_boss = float(params["diameter_mm"]) / 2.0
            bz0 = float(params["axial_start_mm"])
            bz1 = bz0 + float(params["depth_mm"])
            self._boss_flange_spans.setdefault(int(body_index), []).append((bz0, bz1, r_boss))
            ext = self._body_extents.get(int(body_index))
            if ext is not None:
                ext["r_max"] = max(float(ext.get("r_max", 0.0)), r_boss)
                ext["x_min"] = min(float(ext.get("x_min", -r_boss)), -r_boss)
                ext["x_max"] = max(float(ext.get("x_max", r_boss)), r_boss)
                ext["y_min"] = min(float(ext.get("y_min", -r_boss)), -r_boss)
                ext["y_max"] = max(float(ext.get("y_max", r_boss)), r_boss)
                ext["z_min"] = min(float(ext.get("z_min", bz0)), bz0)
                ext["z_max"] = max(float(ext.get("z_max", bz1)), bz1)
        self._add(kind, params, f"{kind} via CAD API", body_index=body_index)

    def boss(self, **kwargs: Any) -> None:
        self._add_profile_op("boss", **kwargs)

    def pocket(self, **kwargs: Any) -> None:
        self._add_profile_op("pocket", **kwargs)

    def rib(self, **kwargs: Any) -> None:
        self._add_profile_op("rib", **kwargs)

    def slot_cut(
        self,
        width_mm: float,
        height_mm: float,
        depth_mm: float,
        origin_mm: list[float] | tuple[float, float, float],
        axis: list[float] | tuple[float, float, float] = (0.0, 0.0, -1.0),
        ref: list[float] | tuple[float, float, float] = (1.0, 0.0, 0.0),
        body_index: int = 0,
    ) -> None:
        self._add_profile_op(
            "pocket",
            profile="slot",
            width_mm=width_mm,
            height_mm=height_mm,
            depth_mm=depth_mm,
            placement={"origin": list(origin_mm), "axis": list(axis), "ref": list(ref)},
            body_index=body_index,
        )

    def keyway(
        self,
        axial_start_mm: float = 0.0,
        length_mm: float | None = None,
        width_mm: float = 0.0,
        depth_mm: float | None = None,
        angle_deg: float = 0.0,
        end_type: str | None = None,
        internal: bool = False,
        bore_height_mm: float | None = None,
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        w = _f(width_mm, "width_mm", positive=True)
        z_start = round(_f(axial_start_mm, "axial_start_mm"), 4)
        ext = self._body_extents.get(int(body_index)) or {}
        if length_mm is None:
            z_max = float(ext.get("z_max", 0.0))
            eff_len = _f(z_max - z_start, "length_mm", positive=True)
        else:
            eff_len = _f(length_mm, "length_mm", positive=True)
        is_internal = bool(internal) or (bore_height_mm is not None)
        if is_internal:
            bore_pts = self._revolve_bore_profiles.get(int(body_index)) or []
            r_bore = _interp_radius_at(bore_pts, z_start + eff_len / 2.0) if bore_pts else None
            if bore_height_mm is not None:
                bh = _f(bore_height_mm, "bore_height_mm", positive=True)
                self._extra_linear_dims.append(bh)
                if r_bore and bh > 2.0 * r_bore + 1e-4:
                    eff_depth = round(bh - 2.0 * r_bore, 4)
                elif depth_mm is not None:
                    eff_depth = _f(depth_mm, "depth_mm", positive=True)
                else:
                    raise CadApiScriptError(
                        f"bore_height_mm ({bh:g}) must exceed bore diameter ({2.0 * (r_bore or 0.0):g})"
                    )
            else:
                raw_dep = _f(depth_mm, "depth_mm", positive=True)
                if r_bore and raw_dep > 2.0 * r_bore + 1e-4:
                    # Caller passed GOST 23360 hub dimension d + t2 as depth_mm
                    self._extra_linear_dims.append(raw_dep)
                    eff_depth = round(raw_dep - 2.0 * r_bore, 4)
                else:
                    eff_depth = raw_dep
            eff_end_type = (
                "closed" if end_type is not None and str(end_type).lower() == "closed" else "open"
            )
        else:
            eff_depth = _f(depth_mm, "depth_mm", positive=True)
            eff_end_type = (
                "open" if end_type is not None and str(end_type).lower() == "open" else "closed"
            )
        if tolerance:
            self.add_tolerance(f"keyway {w:g}", str(tolerance), nominal_mm=w)
        if roughness:
            self.add_roughness(str(roughness), target=f"keyway {w:g}")
        params: dict[str, Any] = {
            "axial_start_mm": z_start,
            "length_mm": eff_len,
            "width_mm": w,
            "depth_mm": eff_depth,
            "angle_deg": round(_f(angle_deg, "angle_deg"), 4),
            "end_type": eff_end_type,
        }
        if is_internal:
            params["internal"] = True
        self._add("keyway", params, "keyway via CAD API", body_index=body_index)

    def internal_keyway(
        self,
        width_mm: float,
        depth_mm: float | None = None,
        bore_height_mm: float | None = None,
        axial_start_mm: float = 0.0,
        length_mm: float | None = None,
        angle_deg: float = 0.0,
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        """Broach an internal keyway inside the central bore of a gear/hub/sleeve (ГОСТ 23360)."""
        self.keyway(
            axial_start_mm=axial_start_mm,
            length_mm=length_mm,
            width_mm=width_mm,
            depth_mm=depth_mm,
            angle_deg=angle_deg,
            end_type="open",
            internal=True,
            bore_height_mm=bore_height_mm,
            tolerance=tolerance,
            roughness=roughness,
            body_index=body_index,
        )

    def woodruff_keyway(
        self,
        axial_center_mm: float,
        width_mm: float,
        depth_mm: float,
        cutter_radius_mm: float | None = None,
        cutter_diameter_mm: float | None = None,
        angle_deg: float = 0.0,
        tolerance: str | None = None,
        body_index: int = 0,
    ) -> None:
        """Mill a circular-segment (Woodruff / ГОСТ 24071) keyseat on a turned shaft."""
        z_c = _f(axial_center_mm, "axial_center_mm")
        w = _f(width_mm, "width_mm", positive=True)
        dep = _f(depth_mm, "depth_mm", positive=True)
        if cutter_radius_mm is not None:
            r_cut = _f(cutter_radius_mm, "cutter_radius_mm", positive=True)
        elif cutter_diameter_mm is not None:
            r_cut = _f(cutter_diameter_mm, "cutter_diameter_mm", positive=True) / 2.0
        else:
            r_cut = max(dep * 1.35, w * 1.5)
        if tolerance:
            self.add_tolerance(f"woodruff_keyway {w:g}", str(tolerance), nominal_mm=w)
        outer_pts = self._revolve_profiles.get(int(body_index)) or []
        r_shaft = _interp_radius_at(outer_pts, z_c) or float(
            (self._body_extents.get(int(body_index)) or {}).get("r_max", 10.0)
        )
        r_center = r_shaft - dep + r_cut
        ang = math.radians(_f(angle_deg, "angle_deg"))
        # cut_cylinder builds along +Z=(0,0,1); rotating +Z by +90 deg around the
        # radial vector r=(cos(a), sin(a), 0) maps +Z -> r x +Z = (sin(a), -cos(a), 0).
        rx, ry = math.cos(ang), math.sin(ang)
        tx, ty = ry, -rx
        cx = r_center * rx - 0.5 * w * tx
        cy = r_center * ry - 0.5 * w * ty
        self.cut_cylinder(
            diameter_mm=round(2.0 * r_cut, 4),
            depth_mm=round(w, 4),
            position_mm=[round(cx, 4), round(cy, 4), round(z_c, 4)],
            axis=[round(rx, 6), round(ry, 6), 0.0],
            angle_deg=90.0,
            body_index=body_index,
        )

    def gear_teeth(
        self,
        module_mm: float,
        teeth: int,
        width_mm: float | None = None,
        axial_start_mm: float = 0.0,
        pressure_angle_deg: float = 20.0,
        pitch_diameter_mm: float | None = None,
        tip_diameter_mm: float | None = None,
        root_diameter_mm: float | None = None,
        body_index: int = 0,
    ) -> None:
        """Cut cylindrical spur gear teeth around a turned gear blank (ГОСТ 2.403 / 13755)."""
        m = _f(module_mm, "module_mm", positive=True)
        z = int(teeth)
        if z < 6 or z > 200:
            raise CadApiScriptError(f"gear_teeth count must be 6..200, got {z}")
        d_p = (
            _f(pitch_diameter_mm, "pitch_diameter_mm", positive=True)
            if pitch_diameter_mm is not None
            else round(m * z, 4)
        )
        d_a = (
            _f(tip_diameter_mm, "tip_diameter_mm", positive=True)
            if tip_diameter_mm is not None
            else round(d_p + 2.0 * m, 4)
        )
        d_f = (
            _f(root_diameter_mm, "root_diameter_mm", positive=True)
            if root_diameter_mm is not None
            else round(max(0.35 * d_p, d_p - 2.5 * m), 4)
        )
        r_p, r_a, r_f = d_p / 2.0, d_a / 2.0, d_f / 2.0
        if r_f >= r_a - 1e-3:
            raise CadApiScriptError("gear_teeth root diameter must be smaller than tip diameter")
        z0 = _f(axial_start_mm, "axial_start_mm")
        ext = self._body_extents.get(int(body_index)) or {}
        outer_pts = self._revolve_profiles.get(int(body_index)) or []
        bore_pts = self._revolve_bore_profiles.get(int(body_index)) or []
        if width_mm is not None:
            w = _f(width_mm, "width_mm", positive=True)
        else:
            # Infer rim width from the revolved segment matching r_a, or full body length.
            inferred_w = None
            for idx in range(0, len(outer_pts) - 1, 2):
                p0, p1 = outer_pts[idx], outer_pts[idx + 1]
                if abs(max(p0["r"], p1["r"]) - r_a) <= max(1.0, 0.5 * m):
                    if z0 <= p0["z"] + 0.5:
                        z0 = float(p0["z"])
                        inferred_w = max(0.5, float(p1["z"]) - float(p0["z"]))
                        break
            w = (
                inferred_w
                if inferred_w is not None
                else max(1.0, float(ext.get("z_max", 10.0)) - z0)
            )
        self._extra_diam_dims.extend([d_p, d_a, d_f])
        self._extra_linear_dims.extend([m, d_p])

        z_mid = z0 + 0.5 * w
        r_local = _interp_radius_at(outer_pts, z_mid) if outer_pts else None
        r_bore = _interp_radius_at(bore_pts, z_mid) if bore_pts else None
        if r_local is not None and r_local < r_a - 0.1:
            self.extrude_cylinder(
                diameter_mm=round(d_a, 4),
                depth_mm=round(w, 4),
                bore_diameter_mm=round(2.0 * r_bore, 4) if r_bore and r_bore > 0 else None,
                placement={"position_mm": [0.0, 0.0, round(z0, 4)]},
                body_index=body_index,
            )

        r_prev = _interp_radius_at(outer_pts, z0 - 0.25) if outer_pts else None
        r_next = _interp_radius_at(outer_pts, z0 + w + 0.25) if outer_pts else None
        z_cut_0 = (z0 + 0.02) if (r_prev is not None and r_prev > r_f + 1e-3) else (z0 - 0.05)
        z_cut_1 = (
            (z0 + w - 0.02) if (r_next is not None and r_next > r_f + 1e-3) else (z0 + w + 0.05)
        )
        cut_depth = round(max(0.2, z_cut_1 - z_cut_0), 4)
        tau = 2.0 * math.pi / z
        alpha = math.radians(_f(pressure_angle_deg, "pressure_angle_deg", positive=True))
        ha_root = max(0.09 * tau, 0.25 * tau - ((r_p - r_f) * math.tan(alpha)) / max(r_p, 1.0))
        ha_tip = min(0.39 * tau, 0.25 * tau + ((r_a - r_p) * math.tan(alpha)) / max(r_p, 1.0))
        r_bridge = r_a + max(0.25, 0.25 * m)
        r_clear = r_a + max(1.2, 0.9 * m)
        n_sectors = max(2, math.ceil(z / 16))
        for s_idx in range(n_sectors):
            k0 = (s_idx * z) // n_sectors
            k1 = ((s_idx + 1) * z) // n_sectors
            if k1 <= k0:
                continue
            pts: list[tuple[float, float]] = []
            pts.append((r_clear * math.cos(k0 * tau), r_clear * math.sin(k0 * tau)))
            for k in range(k0, k1):
                theta_c = (k + 0.5) * tau
                t0 = theta_c - ha_tip
                t1 = theta_c - ha_root
                t2 = theta_c + ha_root
                t3 = theta_c + ha_tip
                pts.append((r_bridge * math.cos(t0), r_bridge * math.sin(t0)))
                pts.append((r_f * math.cos(t1), r_f * math.sin(t1)))
                pts.append((r_f * math.cos(t2), r_f * math.sin(t2)))
                pts.append((r_bridge * math.cos(t3), r_bridge * math.sin(t3)))
                if k + 1 < k1:
                    tb = (k + 1) * tau
                    pts.append((r_bridge * math.cos(tb), r_bridge * math.sin(tb)))
            # Close back along outer clearance arc so the sector polygon never self-intersects.
            arc_steps = max(4, (k1 - k0) + 1)
            for j in range(arc_steps + 1):
                th = (k1 - (k1 - k0) * (j / arc_steps)) * tau
                pts.append((r_clear * math.cos(th), r_clear * math.sin(th)))
            self.extrude_sketch(
                pts,
                depth_mm=cut_depth,
                placement={"position_mm": [0.0, 0.0, round(z_cut_0, 4)]},
                boolean_op="cut",
                body_index=body_index,
            )

    def spur_gear_teeth(self, **kwargs: Any) -> None:
        self.gear_teeth(**kwargs)

    def splines(
        self,
        count: int,
        inner_diameter_mm: float,
        outer_diameter_mm: float,
        width_mm: float,
        axial_start_mm: float = 0.0,
        length_mm: float | None = None,
        internal: bool = False,
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        """Cut straight-sided external or internal splines on a shaft/hub (ГОСТ 1139)."""
        n = int(count)
        if n < 3 or n > 64:
            raise CadApiScriptError(f"splines count must be 3..64, got {n}")
        d_in = _f(inner_diameter_mm, "inner_diameter_mm", positive=True)
        d_out = _f(outer_diameter_mm, "outer_diameter_mm", positive=True)
        if d_in >= d_out:
            raise CadApiScriptError("splines inner_diameter_mm must be < outer_diameter_mm")
        b = _f(width_mm, "width_mm", positive=True)
        z0 = _f(axial_start_mm, "axial_start_mm")
        ext = self._body_extents.get(int(body_index)) or {}
        eff_len = (
            _f(length_mm, "length_mm", positive=True)
            if length_mm is not None
            else _f(float(ext.get("z_max", 0.0)) - z0, "length_mm", positive=True)
        )
        r_in, r_out = d_in / 2.0, d_out / 2.0
        self._extra_diam_dims.extend([d_in, d_out])
        self._extra_linear_dims.append(b)
        if tolerance:
            self.add_tolerance(f"splines {n}x{d_in:g}x{d_out:g}", str(tolerance))
        if roughness:
            self.add_roughness(str(roughness), target=f"splines {n}x{d_in:g}x{d_out:g}")

        if internal:
            dep = round(r_out - r_in, 4)
            for k in range(n):
                self.keyway(
                    axial_start_mm=z0,
                    length_mm=eff_len,
                    width_mm=b,
                    depth_mm=dep,
                    angle_deg=round(k * 360.0 / n, 4),
                    end_type="open",
                    internal=True,
                    body_index=body_index,
                )
            return

        outer_pts = self._revolve_profiles.get(int(body_index)) or []
        bore_pts = self._revolve_bore_profiles.get(int(body_index)) or []
        z_mid = z0 + 0.5 * eff_len
        r_local = _interp_radius_at(outer_pts, z_mid) if outer_pts else None
        r_bore = _interp_radius_at(bore_pts, z_mid) if bore_pts else None
        if r_local is not None and r_local < r_out - 0.1:
            self.extrude_cylinder(
                diameter_mm=round(d_out, 4),
                depth_mm=round(eff_len, 4),
                bore_diameter_mm=round(2.0 * r_bore, 4) if r_bore and r_bore > 0 else None,
                placement={"position_mm": [0.0, 0.0, round(z0, 4)]},
                body_index=body_index,
            )

        r_prev = _interp_radius_at(outer_pts, z0 - 0.25) if outer_pts else None
        r_next = _interp_radius_at(outer_pts, z0 + eff_len + 0.25) if outer_pts else None
        z_cut_0 = (z0 + 0.02) if (r_prev is not None and r_prev > r_in + 1e-3) else (z0 - 0.05)
        z_cut_1 = (
            (z0 + eff_len - 0.02)
            if (r_next is not None and r_next > r_in + 1e-3)
            else (z0 + eff_len + 0.05)
        )
        cut_depth = round(max(0.2, z_cut_1 - z_cut_0), 4)
        tau = 2.0 * math.pi / n
        a_in = math.asin(min(0.90, (b / 2.0) / r_in))
        a_out = math.asin(min(0.90, (b / 2.0) / r_out))
        if 2.0 * a_in >= 0.92 * tau:
            a_in = 0.40 * tau
            a_out = min(a_out, 0.36 * tau)
        r_bridge = r_out + 0.6
        r_clear = r_out + 2.0
        n_sectors = max(2, math.ceil(n / 10))
        for s_idx in range(n_sectors):
            k0 = (s_idx * n) // n_sectors
            k1 = ((s_idx + 1) * n) // n_sectors
            if k1 <= k0:
                continue
            pts: list[tuple[float, float]] = []
            pts.append((r_clear * math.cos(k0 * tau), r_clear * math.sin(k0 * tau)))
            for k in range(k0, k1):
                t_start_out = k * tau + a_out
                t_start_in = k * tau + a_in
                t_end_in = (k + 1) * tau - a_in
                t_end_out = (k + 1) * tau - a_out
                pts.append((r_bridge * math.cos(t_start_out), r_bridge * math.sin(t_start_out)))
                for step_i in range(4):
                    th = t_start_in + (t_end_in - t_start_in) * (step_i / 3.0)
                    pts.append((r_in * math.cos(th), r_in * math.sin(th)))
                pts.append((r_bridge * math.cos(t_end_out), r_bridge * math.sin(t_end_out)))
                if k + 1 < k1:
                    tb = (k + 1) * tau
                    pts.append((r_bridge * math.cos(tb), r_bridge * math.sin(tb)))
            arc_steps = max(4, (k1 - k0) + 1)
            for j in range(arc_steps + 1):
                th = (k1 - (k1 - k0) * (j / arc_steps)) * tau
                pts.append((r_clear * math.cos(th), r_clear * math.sin(th)))
            self.extrude_sketch(
                pts,
                depth_mm=cut_depth,
                placement={"position_mm": [0.0, 0.0, round(z_cut_0, 4)]},
                boolean_op="cut",
                body_index=body_index,
            )

    def face_groove(
        self,
        outer_diameter_mm: float,
        inner_diameter_mm: float,
        depth_mm: float,
        from_face: str = "zmin",
        body_index: int = 0,
    ) -> None:
        """Cut an annular groove into an end face of a turned body."""
        od = _f(outer_diameter_mm, "outer_diameter_mm", positive=True)
        id_ = _f(inner_diameter_mm, "inner_diameter_mm", positive=True)
        dep = _f(depth_mm, "depth_mm", positive=True)
        if id_ >= od:
            raise CadApiScriptError("face_groove inner_diameter_mm must be < outer_diameter_mm")
        z_max = float((self._body_extents.get(int(body_index)) or {}).get("z_max", dep))
        end_tag = "left" if str(from_face).lower() in ("zmin", "left") else "right"
        ax_start = 0.0 if end_tag == "left" else max(0.0, z_max - dep)
        self.pocket(
            profile="circle",
            diameter_mm=od,
            inner_diameter_mm=id_,
            depth_mm=dep,
            axial_start_mm=round(ax_start, 4),
            body_index=body_index,
        )
        self._face_grooves.append(
            {
                "end": end_tag,
                "depth_mm": dep,
                "outer_diameter_mm": od,
                "inner_diameter_mm": id_,
                "body_index": int(body_index),
            }
        )

    def flats(
        self,
        axial_start_mm: float,
        length_mm: float,
        across_flats_mm: float | None = None,
        flat_distance_mm: float | None = None,
        count: int = 2,
        start_angle_deg: float = 0.0,
        body_index: int = 0,
    ) -> None:
        """Mill wrench flats (count=2), 3-lug flange flats (count=3), or hex flats (count=6)."""
        z0 = _f(axial_start_mm, "axial_start_mm")
        length = _f(length_mm, "length_mm", positive=True)
        n = int(count)
        if n < 1 or n > 12:
            raise CadApiScriptError(f"flats count must be 1..12, got {n}")
        if across_flats_mm is not None:
            d_flat = _f(across_flats_mm, "across_flats_mm", positive=True) / 2.0
        elif flat_distance_mm is not None:
            d_flat = _f(flat_distance_mm, "flat_distance_mm", positive=True)
        else:
            raise CadApiScriptError("flats requires across_flats_mm or flat_distance_mm")
        r_max = float((self._body_extents.get(int(body_index)) or {}).get("r_max", d_flat * 2.0))
        box_w = max(r_max * 2.5, d_flat * 4.0)
        box_h = max(r_max * 2.0, d_flat * 2.0)
        step = 360.0 / n
        ang0 = _f(start_angle_deg, "start_angle_deg")
        for k in range(n):
            ang_deg = ang0 + k * step
            rad = math.radians(ang_deg)
            nx, ny = math.cos(rad), math.sin(rad)
            # Center of cutting box lies at distance d_flat + box_h/2 along normal (nx, ny)
            dist = d_flat + box_h / 2.0
            cx = dist * nx
            cy = dist * ny
            self.cut_box(
                width_mm=round(box_w, 4),
                height_mm=round(box_h, 4),
                depth_mm=round(length + 0.2, 4),
                position_mm=[round(cx, 4), round(cy, 4), round(z0 - 0.1, 4)],
                axis=[0.0, 0.0, 1.0],
                angle_deg=round(ang_deg - 90.0, 4),
                centered=True,
                body_index=body_index,
            )

    def groove(
        self,
        axial_z_mm: float,
        width_mm: float,
        depth_mm: float | None = None,
        root_diameter_mm: float | None = None,
        internal: bool = False,
        tolerance: str | None = None,
        roughness: str | None = None,
        body_index: int = 0,
    ) -> None:
        if tolerance:
            self.add_tolerance(f"groove @ {axial_z_mm:g}", str(tolerance))
        if roughness:
            self.add_roughness(str(roughness), target=f"groove @ {axial_z_mm:g}")
        z_pos = round(_f(axial_z_mm, "axial_z_mm"), 4)
        w_val = _f(width_mm, "width_mm", positive=True)
        params: dict[str, Any] = {
            "axial_position_mm": z_pos,
            "width_mm": w_val,
            "internal": bool(internal),
        }
        root_d: float | None = None
        if root_diameter_mm is not None:
            root_d = _f(root_diameter_mm, "root_diameter_mm", positive=True)
            params["root_diameter_mm"] = root_d
        else:
            params["depth_mm"] = _f(depth_mm, "depth_mm", positive=True)

        if int(body_index) in self._revolve_profiles:
            outer_pts = self._revolve_profiles[int(body_index)]
            z_lo = min(float(p["z"]) for p in outer_pts)
            z_hi = max(float(p["z"]) for p in outer_pts)
            if z_pos < z_lo - 0.5 or z_pos > z_hi + 0.5:
                msg = (
                    f"groove at axial_z_mm={z_pos:g} is outside revolved body span "
                    f"[{z_lo:g}, {z_hi:g}] mm"
                )
                if not self._soft_mode:
                    raise CadApiScriptError(msg)
                self.soft_warnings.append(msg)
                self._notes.append(msg)
                return
            if root_d is not None and not internal:
                r_outer = _interp_radius_at(outer_pts, z_pos)
                if r_outer is not None and root_d >= 2.0 * r_outer - 0.05:
                    msg = (
                        f"groove at axial_z_mm={z_pos:g} has root_diameter_mm={root_d:g} >= "
                        f"local outer diameter Ø{2.0 * r_outer:g} — check axial_z_mm position "
                        f"or step diameter"
                    )
                    if not self._soft_mode:
                        raise CadApiScriptError(msg)
                    self.soft_warnings.append(msg)
                    self._notes.append(msg)
                    return
            elif root_d is not None and internal:
                bore_pts = self._revolve_bore_profiles.get(int(body_index)) or []
                r_bore = _interp_radius_at(bore_pts, z_pos) if bore_pts else None
                if r_bore is not None and root_d <= 2.0 * r_bore + 0.05:
                    msg = (
                        f"internal groove at axial_z_mm={z_pos:g} has root_diameter_mm={root_d:g} <= "
                        f"local bore diameter Ø{2.0 * r_bore:g} — check axial_z_mm or bore diameter"
                    )
                    if not self._soft_mode:
                        raise CadApiScriptError(msg)
                    self.soft_warnings.append(msg)
                    self._notes.append(msg)
                    return
        self._add("groove", params, "groove via CAD API", body_index=body_index)

    def thread(
        self,
        spec: str,
        diameter_mm: float,
        length_mm: float,
        axial_start_mm: float = 0.0,
        pitch_mm: float | None = None,
        internal: bool = False,
        tolerance: str | None = None,
        body_index: int = 0,
    ) -> None:
        parsed = _parse_metric_thread(spec)
        t_spec = str(spec).strip()
        if not (2 <= len(t_spec) <= 40):
            raise CadApiScriptError(f"Invalid thread spec: {spec!r}")
        if tolerance:
            self.add_tolerance(f"thread {t_spec}", str(tolerance))
        d_thr = _f(diameter_mm, "diameter_mm", positive=True)
        l_thr = _f(length_mm, "length_mm", positive=True)
        z_thr = max(0.0, round(_f(axial_start_mm, "axial_start_mm"), 4))
        params: dict[str, Any] = {
            "spec": t_spec,
            "diameter_mm": d_thr,
            "length_mm": l_thr,
            "axial_start_mm": z_thr,
            "internal": bool(internal),
        }
        if int(body_index) in self._revolve_profiles:
            z_mid = z_thr + 0.5 * l_thr
            pts = (
                self._revolve_bore_profiles.get(int(body_index))
                if internal
                else self._revolve_profiles.get(int(body_index))
            )
            r_local = _interp_radius_at(pts, z_mid) if pts else None
            if r_local is not None and abs(d_thr - 2.0 * r_local) > max(3.0, 0.15 * d_thr):
                warn = (
                    f"резьба {t_spec} (Ø{d_thr:g}) не совпадает с диаметром тела "
                    f"Ø{2.0 * r_local:g} на z={z_mid:g} мм"
                )
                self.soft_warnings.append(warn)
                self._notes.append(warn)
                params["unmatched_geometry"] = True
        eff_pitch = pitch_mm if pitch_mm is not None else (parsed[2] if parsed else None)
        if eff_pitch is not None:
            params["pitch_mm"] = _f(eff_pitch, "pitch_mm", positive=True)
        self._add("thread", params, f"thread {t_spec} via CAD API", body_index=body_index)

    def chamfer(
        self,
        size_mm: float | None = None,
        at_z_mm: float | None = None,
        diameter_mm: float | None = None,
        angle_deg: float = 45.0,
        body_index: int = 0,
        radius_mm: float | None = None,
        width_mm: float | None = None,
    ) -> None:
        eff_size = (
            size_mm if size_mm is not None else (width_mm if width_mm is not None else radius_mm)
        )
        s = _f(eff_size, "size_mm", positive=True)
        if at_z_mm is None or diameter_mm is None:
            self._notes.append(
                f"фаска {s:g}×{float(angle_deg):g}° записана как аннотация (без точного селектора ребра)"
            )
            return
        params: dict[str, Any] = {
            "size_mm": s,
            "angle_deg": _f(angle_deg, "angle_deg", positive=True),
            "edge_selector": {
                "at_z_mm": round(_f(at_z_mm, "at_z_mm"), 4),
                "diameter_mm": _f(diameter_mm, "diameter_mm", positive=True),
            },
        }
        self._add("chamfer", params, "chamfer via CAD API", body_index=body_index)

    def fillet(
        self,
        radius_mm: float | None = None,
        at_z_mm: float | None = None,
        diameter_mm: float | None = None,
        body_index: int = 0,
        size_mm: float | None = None,
    ) -> None:
        eff_r = radius_mm if radius_mm is not None else size_mm
        r = _f(eff_r, "radius_mm", positive=True)
        if at_z_mm is None or diameter_mm is None:
            self._notes.append(
                f"скругление R{r:g} записано как аннотация (без точного селектора ребра)"
            )
            return
        params: dict[str, Any] = {
            "size_mm": r,
            "edge_selector": {
                "at_z_mm": round(_f(at_z_mm, "at_z_mm"), 4),
                "diameter_mm": _f(diameter_mm, "diameter_mm", positive=True),
            },
        }
        self._add("fillet", params, "fillet via CAD API", body_index=body_index)

    def shell(self, thickness_mm: float, body_index: int = 0) -> None:
        self._add(
            "shell",
            {"thickness_mm": _f(thickness_mm, "thickness_mm", positive=True)},
            "shell via CAD API",
            body_index=body_index,
        )

    def intersect_view(self, normal: str, outline: list[Any], body_index: int = 0) -> None:
        n = str(normal).lower()
        if n not in ("x", "y", "z"):
            raise CadApiScriptError(f"intersect_view normal must be x|y|z, got {normal!r}")
        pts = [[round(_f(p[0], "u"), 4), round(_f(p[1], "v"), 4)] for p in outline]
        self._add(
            "intersect",
            {"normal": n, "polygon_mm": pts},
            "intersect_view via CAD API",
            body_index=body_index,
        )

    def cut_prism(
        self,
        normal: str,
        outline: list[Any],
        range_mm: tuple[float, float] | list[float] | None = None,
        body_index: int = 0,
    ) -> None:
        n = str(normal).lower()
        if n not in ("x", "y", "z"):
            raise CadApiScriptError(f"cut_prism normal must be x|y|z, got {normal!r}")
        pts = [[round(_f(p[0], "u"), 4), round(_f(p[1], "v"), 4)] for p in outline]
        params: dict[str, Any] = {"normal": n, "polygon_mm": pts}
        if range_mm is not None:
            params["range_mm"] = [round(_f(range_mm[0], "lo"), 4), round(_f(range_mm[1], "hi"), 4)]
        self._add("cut_prism", params, "cut_prism via CAD API", body_index=body_index)

    def boolean(self, operation: str, target_body: int = 0, tool_body: int = 1) -> None:
        op = str(operation).lower()
        if op not in ("fuse", "cut", "common"):
            raise CadApiScriptError(f"boolean operation must be fuse|cut|common, got {operation!r}")
        target = int(target_body)
        self._boolean_targets.add(target)
        if op == "fuse":
            self._fuse_targets.add(target)
        self._add(
            "boolean",
            {
                "operation": op,
                "target_body_index": target,
                "tool_body_index": int(tool_body),
            },
            f"boolean {op} via CAD API",
            body_index=target,
        )

    def _build_compat_spec(
        self, name: str, tb: dict[str, Any], all_features: list[Feature3D]
    ) -> dict[str, Any]:
        """Build a semantic EngineeringDrawingSpec-compatible dict with ``main_view``."""

        def _rz_to_sections(
            pts: list[dict[str, float]], *, z_lo: float = 0.0, z_hi: float | None = None
        ) -> list[dict[str, Any]]:
            secs: list[dict[str, Any]] = []
            for a, b in zip(pts, pts[1:], strict=False):
                za = max(z_lo, float(a["z"]))
                zb = float(b["z"])
                if z_hi is not None:
                    zb = min(z_hi, zb)
                length = zb - za
                ra, rb = float(a["r"]), float(b["r"])
                if length <= 1e-4 or ra <= 0 or rb <= 0:
                    continue
                sec: dict[str, Any] = {
                    "diameter_mm": round(2.0 * ra, 4),
                    "length_mm": round(length, 4),
                }
                if abs(rb - ra) > 1e-3:
                    sec["taper"] = {
                        "kind": "end_diameter",
                        "end_diameter_mm": round(2.0 * rb, 4),
                    }
                secs.append(sec)
            return secs

        body0_features = [f for f in all_features if int(f.body_index) == 0]
        base_feat = next(
            (f for f in body0_features if f.kind in ("revolve", "extrude", "loft", "sweep")),
            None,
        )
        bc_body0 = [bc for bc in self._bolt_circles if int(bc.get("body_index", 0)) == 0]
        main_view: dict[str, Any] | None = None
        views: list[dict[str, Any]] = [
            {"kind": "front", "view_id": "cad-api-front", "relation": "primary"},
            {"kind": "top", "view_id": "cad-api-top"},
            {"kind": "side", "view_id": "cad-api-side"},
        ]

        has_multi_body_fuse = any(
            f.kind == "boolean" and (f.params or {}).get("operation") == "fuse"
            for f in all_features
        )
        csg_dimensions: list[dict[str, Any]] = []
        csg_threads: list[dict[str, Any]] = []
        spec_engine: str | None = None

        if self._sheet_metal_meta is not None:
            main_view = {
                "type": "sheet_metal",
                "sheet_metal": dict(self._sheet_metal_meta),
            }
            views = [{"kind": "side"}, {"kind": "top"}]
        elif has_multi_body_fuse:
            # Multi-primitive CSG housings/brackets should render 3 orthographic views
            # ("other" class) rather than being misclassified as a flat plate from feat[0].
            spec_engine = "cad_api_csg"
            main_view = None
            views = [
                {"kind": "front", "view_id": "cad-api-front", "relation": "primary"},
                {"kind": "top", "view_id": "cad-api-top"},
                {"kind": "side", "view_id": "cad-api-side"},
            ]
            seen_csg: set[tuple[str, float]] = set()
            for feat in all_features:
                fp = feat.params or {}
                if feat.kind == "extrude":
                    for k in ("width_mm", "height_mm", "depth_mm"):
                        val = fp.get(k)
                        if isinstance(val, (int, float)) and float(val) > 0.5:
                            rv = round(float(val), 2)
                            if ("linear", rv) not in seen_csg:
                                seen_csg.add(("linear", rv))
                                csg_dimensions.append(
                                    {"kind": "linear", "value_mm": rv, "label": f"{rv:g}"}
                                )
                elif feat.kind == "revolve":
                    pts = fp.get("profile_points") or []
                    for pt in pts:
                        if isinstance(pt, dict) and isinstance(pt.get("r"), (int, float)):
                            dv = round(2.0 * float(pt["r"]), 2)
                            if dv > 0.5 and ("diameter", dv) not in seen_csg:
                                seen_csg.add(("diameter", dv))
                                csg_dimensions.append(
                                    {"kind": "diameter", "value_mm": dv, "label": f"Ø{dv:g}"}
                                )
                elif feat.kind == "hole":
                    dv = fp.get("diameter_mm")
                    if isinstance(dv, (int, float)) and float(dv) > 0.5:
                        rv = round(float(dv), 2)
                        if ("diameter", rv) not in seen_csg:
                            seen_csg.add(("diameter", rv))
                            csg_dimensions.append(
                                {"kind": "diameter", "value_mm": rv, "label": f"Ø{rv:g}"}
                            )
                elif feat.kind == "thread":
                    t_spec = str(fp.get("spec") or "").strip()
                    t_d = fp.get("diameter_mm")
                    if t_spec and isinstance(t_d, (int, float)) and float(t_d) > 0:
                        rv = round(float(t_d), 2)
                        csg_threads.append(
                            {
                                "designation": t_spec,
                                "diameter_mm": rv,
                                "pitch_mm": fp.get("pitch_mm"),
                                "internal": bool(fp.get("internal", False)),
                            }
                        )
                        if ("thread", rv) not in seen_csg:
                            seen_csg.add(("thread", rv))
                            csg_dimensions.append(
                                {
                                    "kind": "thread",
                                    "value_mm": rv,
                                    "label": t_spec,
                                    "pitch_mm": fp.get("pitch_mm"),
                                }
                            )
        elif base_feat is not None and base_feat.kind == "revolve":
            p = base_feat.params or {}
            outer_pts = p.get("profile_points") or []
            z_lo = min((float(pt["z"]) for pt in outer_pts), default=0.0)
            z_hi = max((float(pt["z"]) for pt in outer_pts), default=0.0)
            outer_secs = _rz_to_sections(outer_pts, z_lo=z_lo, z_hi=z_hi)
            meta0 = self._step_meta.get(0) or {}
            for sec, sm in zip(outer_secs, meta0.get("outer") or [], strict=False):
                if sm.get("tolerance"):
                    sec["tolerance"] = sm["tolerance"]
                if sm.get("roughness"):
                    sec["roughness"] = sm["roughness"]
            raw_bore = p.get("bore_points") or []
            if not raw_bore and isinstance(p.get("bore_runs"), list) and p["bore_runs"]:
                raw_bore = max(
                    p["bore_runs"],
                    key=lambda run: (
                        abs(float(run[-1]["z"]) - float(run[0]["z"])) if len(run) >= 2 else 0.0
                    ),
                )
            bore_secs = _rz_to_sections(raw_bore, z_lo=z_lo, z_hi=z_hi) if raw_bore else []
            for sec, sm in zip(bore_secs, meta0.get("bore") or [], strict=False):
                if sm.get("tolerance"):
                    sec["tolerance"] = sm["tolerance"]
                if sm.get("roughness"):
                    sec["roughness"] = sm["roughness"]
            if (
                len(outer_secs) == 1
                and not outer_secs[0].get("taper")
                and outer_secs[0]["length_mm"] <= 0.6 * outer_secs[0]["diameter_mm"]
            ):
                central_holes: list[dict[str, Any]] = []
                if bore_secs:
                    central_holes.append(
                        {
                            "center_x_mm": 0.0,
                            "center_y_mm": 0.0,
                            "diameter_mm": bore_secs[0]["diameter_mm"],
                        }
                    )
                hole_patterns = [
                    {
                        "kind": "bolt_circle",
                        "count": bc["count"],
                        "bolt_circle_diameter_mm": bc["bolt_circle_diameter_mm"],
                        "hole_diameter_mm": bc["hole_diameter_mm"],
                        "start_angle_deg": bc["start_angle_deg"],
                    }
                    for bc in bc_body0
                ]
                main_view = {
                    "type": "plate",
                    "profile": {
                        "shape": "circle",
                        "diameter_mm": outer_secs[0]["diameter_mm"],
                        "thickness_mm": outer_secs[0]["length_mm"],
                        "holes": central_holes,
                        **({"hole_patterns": hole_patterns} if hole_patterns else {}),
                    },
                }
                views = [{"kind": "section", "label": "А-А"}, {"kind": "side"}]
            elif outer_secs:
                rot_outer = list(outer_secs)
                if len(rot_outer) == 1:
                    half_l = round(rot_outer[0]["length_mm"] / 2.0, 4)
                    rot_outer = [
                        {**rot_outer[0], "length_mm": half_l},
                        {**rot_outer[0], "length_mm": round(rot_outer[0]["length_mm"] - half_l, 4)},
                    ]
                main_view = {"type": "rotation", "outer": rot_outer}
                if bore_secs:
                    main_view["bore"] = bore_secs
                keyways = [
                    dict(f.params)
                    for f in body0_features
                    if f.kind == "keyway"
                    and 0.0 <= float(f.params.get("axial_start_mm", 0.0)) < z_hi - 0.1
                ]
                if keyways:
                    main_view["keyways"] = keyways
                grooves = [
                    dict(f.params)
                    for f in body0_features
                    if f.kind == "groove"
                    and 0.0 <= float(f.params.get("axial_position_mm", 0.0)) <= z_hi
                ]
                if grooves:
                    main_view["grooves"] = grooves
                fg_body0 = [
                    {k: v for k, v in fg.items() if k != "body_index"}
                    for fg in self._face_grooves
                    if int(fg.get("body_index", 0)) == 0
                ]
                if fg_body0:
                    main_view["face_grooves"] = fg_body0
                surviving_radial = {
                    (
                        round(float(f.params.get("axial_position_mm", 0.0)), 2),
                        round(float(f.params.get("angle_deg", 0.0)), 1),
                    )
                    for f in body0_features
                    if f.kind == "hole" and f.params.get("axis") == "radial"
                }
                if self._cross_hole_meta:
                    cross_holes = [
                        {k: v for k, v in ch.items() if k != "body_index"}
                        for ch in self._cross_hole_meta
                        if int(ch.get("body_index", 0)) == 0
                        and (
                            round(float(ch.get("axial_position_mm", 0.0)), 2),
                            round(float(ch.get("angle_deg", 0.0)), 1),
                        )
                        in surviving_radial
                    ]
                else:
                    cross_holes = [
                        {
                            "diameter_mm": f.params.get("diameter_mm"),
                            "axial_position_mm": f.params.get("axial_position_mm"),
                            "angle_deg": f.params.get("angle_deg", 0.0),
                            "through": bool(f.params.get("through", True)),
                        }
                        for f in body0_features
                        if f.kind == "hole" and f.params.get("axis") == "radial"
                    ]
                if cross_holes:
                    main_view["cross_holes"] = cross_holes
                if bc_body0:
                    main_view["circular_hole_patterns"] = [
                        {k: v for k, v in bc.items() if k != "body_index"} for bc in bc_body0
                    ]
                views = (
                    [{"kind": "section", "label": "А-А"}]
                    if bore_secs
                    else [{"kind": "front", "view_id": "cad-api-front", "relation": "primary"}]
                )
        elif base_feat is not None and base_feat.kind == "extrude":
            p = base_feat.params or {}
            depth = float(p.get("depth_mm") or 10.0)
            if p.get("width_mm") is not None and p.get("height_mm") is not None:
                profile: dict[str, Any] = {
                    "shape": "rectangle",
                    "width_mm": float(p["width_mm"]),
                    "height_mm": float(p["height_mm"]),
                    "thickness_mm": depth,
                }
            else:
                profile = {
                    "shape": "sketch",
                    "sketch": list(p.get("sketch_profile") or []),
                    "thickness_mm": depth,
                }
            bc_total = sum(int(bc["count"]) for bc in bc_body0)
            axial_holes = [
                {
                    "center_x_mm": float(f.params.get("center_x_mm", 0.0)),
                    "center_y_mm": float(f.params.get("center_y_mm", 0.0)),
                    "diameter_mm": float(f.params.get("diameter_mm", 1.0)),
                }
                for f in body0_features
                if f.kind == "hole"
                and f.params.get("axis") != "radial"
                and not f.params.get("placement")
            ]
            if bc_body0:
                profile["hole_patterns"] = [
                    {
                        "kind": "bolt_circle",
                        "count": bc["count"],
                        "bolt_circle_diameter_mm": bc["bolt_circle_diameter_mm"],
                        "hole_diameter_mm": bc["hole_diameter_mm"],
                        "start_angle_deg": bc["start_angle_deg"],
                    }
                    for bc in bc_body0
                ]
                if bc_total and len(axial_holes) > bc_total:
                    axial_holes = axial_holes[:-bc_total]
                elif bc_total and len(axial_holes) == bc_total:
                    axial_holes = []
            if axial_holes:
                profile["holes"] = axial_holes
            main_view = {"type": "plate", "profile": profile}

        annotations: list[dict[str, Any]] = []
        if self.pmi.get("default_roughness"):
            annotations.append(
                {
                    "kind": "roughness",
                    "text": f"Ra {self.pmi['default_roughness']} (✓)"
                    if not str(self.pmi["default_roughness"]).lower().startswith(("ra", "rz"))
                    else str(self.pmi["default_roughness"]),
                    "value": str(self.pmi["default_roughness"]),
                }
            )
        for r_item in self.pmi.get("roughness") or []:
            val = str(r_item.get("value") or "").strip()
            tgt = str(r_item.get("target") or "").strip()
            if val:
                annotations.append(
                    {
                        "kind": "roughness",
                        "text": f"{val} ({tgt})" if tgt else val,
                        "value": val,
                    }
                )
        for d_item in self.pmi.get("datums") or []:
            sym = str(d_item.get("symbol") or "").strip()
            if sym:
                annotations.append({"kind": "datum", "text": sym, "symbol": sym})
        for g_item in self.pmi.get("gdt") or []:
            txt = str(g_item.get("text") or "").strip()
            if txt:
                annotations.append(
                    {
                        "kind": "tolerance",
                        "text": txt,
                        "symbol": g_item.get("symbol"),
                        "value": g_item.get("value"),
                        "datum_refs": [g_item["datum"]] if g_item.get("datum") else [],
                    }
                )
        for h_item in self.pmi.get("hardness") or []:
            txt = str(h_item.get("text") or "").strip()
            if txt:
                annotations.append({"kind": "hardness", "text": txt})

        spec: dict[str, Any] = {
            "schema_version": 1,
            "part": name,
            "title_block": tb,
            "views": views,
            "unresolved": [],
        }
        if spec_engine is not None:
            spec["engine"] = spec_engine
        if csg_dimensions:
            spec["dimensions"] = csg_dimensions
        if csg_threads:
            spec["threads"] = csg_threads
        if main_view is not None:
            spec["main_view"] = main_view
        if annotations:
            spec["annotations"] = annotations
        if self.pmi.get("technical_requirements"):
            spec["technical_requirements"] = list(self.pmi["technical_requirements"])
        if self.pmi.get("default_roughness"):
            spec["default_roughness"] = str(self.pmi["default_roughness"])
        return spec

    def build_result(self, code: str) -> CadApiBuildResult:
        assumptions = list(self._assumptions)
        if self._refused:
            return CadApiBuildResult(
                ok=False,
                refused=True,
                refusal_reason=self._refusal_reason,
                part_info=dict(self.part_info),
                pmi=dict(self.pmi),
                notes=list(self._notes),
                soft_warnings=list(self.soft_warnings),
                assumptions=assumptions,
                code=code,
            )
        if not self._features:
            raise CadApiScriptError("Script completed without creating any 3D base feature")
        base_kinds = {"extrude", "revolve", "loft", "sweep", "brep"}
        if not any(f.kind in base_kinds for f in self._features):
            raise CadApiScriptError(
                "Feature tree must include at least one base feature (revolve/extrude)"
            )
        name = str(self.part_info.get("name") or "Деталь")
        all_features = [*self._features, *self._pending_booleans]
        if assumptions and all_features:
            all_features[0].param_provenance["assumed_dimension"] = ParamProvenance(
                origin="guessed",
                detail="; ".join(assumptions)[:240],
            )
        candidate = FeatureTreeCandidate(
            features=all_features,
            score=0.92,
            label=f"{name} (CAD API FreeCAD)"[:500],
            missing_data=assumptions,
        )
        tb: dict[str, Any] = {"name": name}
        for k in ("designation", "material", "scale", "mass_kg", "sheet_format"):
            if self.part_info.get(k):
                tb[k] = self.part_info[k]
        compat_spec = self._build_compat_spec(name, tb, all_features)
        return CadApiBuildResult(
            ok=True,
            candidate=candidate,
            compatibility_spec=compat_spec,
            part_info=dict(self.part_info),
            pmi={k: (list(v) if isinstance(v, list) else v) for k, v in self.pmi.items()},
            notes=list(self._notes),
            soft_warnings=list(self.soft_warnings),
            assumptions=assumptions,
            extra_diam_dims=list(self._extra_diam_dims),
            extra_linear_dims=list(self._extra_linear_dims),
            code=code,
        )


def rebuild_compat_spec_from_result(
    build_res: CadApiBuildResult, candidate: FeatureTreeCandidate
) -> dict[str, Any] | None:
    """Sync ``compatibility_spec`` with surviving ``candidate`` features after isolation."""
    spec = build_res.compatibility_spec
    if not isinstance(spec, dict):
        return spec
    mv = spec.get("main_view")
    if not isinstance(mv, dict) or mv.get("type") != "rotation":
        return spec
    body0 = [f for f in candidate.features if int(f.body_index) == 0]
    rev = next((f for f in body0 if f.kind == "revolve"), None)
    outer_pts = (rev.params or {}).get("profile_points") if rev else []
    z_hi = max((float(pt["z"]) for pt in outer_pts), default=0.0)
    updated_mv = dict(mv)
    surviving_kw = [
        dict(f.params)
        for f in body0
        if f.kind == "keyway" and 0.0 <= float(f.params.get("axial_start_mm", 0.0)) < z_hi - 0.1
    ]
    if surviving_kw:
        updated_mv["keyways"] = surviving_kw
    else:
        updated_mv.pop("keyways", None)
    surviving_gr = [
        dict(f.params)
        for f in body0
        if f.kind == "groove" and 0.0 <= float(f.params.get("axial_position_mm", 0.0)) <= z_hi
    ]
    if surviving_gr:
        updated_mv["grooves"] = surviving_gr
    else:
        updated_mv.pop("grooves", None)
    surviving_rad = {
        (
            round(float(f.params.get("axial_position_mm", 0.0)), 2),
            round(float(f.params.get("angle_deg", 0.0)), 1),
        )
        for f in body0
        if f.kind == "hole" and f.params.get("axis") == "radial"
    }
    if "cross_holes" in updated_mv:
        kept_ch = [
            ch
            for ch in (updated_mv.get("cross_holes") or [])
            if (
                round(float(ch.get("axial_position_mm", 0.0)), 2),
                round(float(ch.get("angle_deg", 0.0)), 1),
            )
            in surviving_rad
        ]
        if kept_ch:
            updated_mv["cross_holes"] = kept_ch
        else:
            updated_mv.pop("cross_holes", None)
    return {**spec, "main_view": updated_mv}


# ---------------------------------------------------------------------------
# Pure-AST Safe Interpreter (Zero exec() / eval() / filesystem / network)
# ---------------------------------------------------------------------------

_SAFE_MATH: dict[str, Any] = {
    "pi": math.pi,
    "tau": math.tau,
    "e": math.e,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "radians": math.radians,
    "degrees": math.degrees,
    "sqrt": math.sqrt,
    "hypot": math.hypot,
    "fabs": math.fabs,
    "floor": math.floor,
    "ceil": math.ceil,
}


class _MathNamespace:
    def __getattr__(self, name: str) -> Any:
        if name in _SAFE_MATH:
            return _SAFE_MATH[name]
        raise CadApiScriptError(f"Unsupported math attribute: math.{name}")


def _safe_range(*args: Any) -> range:
    r = range(*(int(a) for a in args))
    if len(r) > 512:
        raise CadApiScriptError(f"range length {len(r)} exceeds safety limit 512")
    return r


def _safe_pow(base: Any, exp: Any) -> Any:
    if isinstance(exp, (int, float)) and abs(exp) > 12:
        raise CadApiScriptError("Exponent exceeds safety limit")
    return pow(base, exp)


_SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "sum": sum,
    "len": len,
    "range": _safe_range,
    "enumerate": enumerate,
    "zip": zip,
    "float": float,
    "int": int,
    "bool": bool,
    "str": str,
    "list": list,
    "tuple": tuple,
    "dict": dict,
    "set": set,
    "pow": _safe_pow,
    "sorted": sorted,
    "reversed": reversed,
    "isinstance": isinstance,
    "any": any,
    "all": all,
    "print": lambda *_args, **_kwargs: None,
}

_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}

_CMP_OPS: dict[type[ast.cmpop], Any] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_UNCLOSED_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*)$", re.DOTALL | re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_PY_START_LINE_RE = re.compile(
    r"^\s*(?:cad\.|import\s+|from\s+|#|def\s+|for\s+|if\s+|assert\s+|[A-Za-z_][A-Za-z0-9_]*\s*=)"
)


def extract_python_code(text: str) -> str:
    """Extract the largest fenced Python block from a VLM response, handling unclosed fences and prose."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    if not cleaned:
        return ""
    blocks = _CODE_BLOCK_RE.findall(cleaned)
    if blocks:
        cad_blocks = [b for b in blocks if "cad." in b or "CadBuilder" in b]
        pool = cad_blocks or blocks
        return max(pool, key=len).strip()
    unclosed = _UNCLOSED_CODE_BLOCK_RE.search(cleaned)
    if unclosed:
        return unclosed.group(1).strip()
    lines = cleaned.splitlines()
    for idx, line in enumerate(lines):
        if _PY_START_LINE_RE.match(line):
            return "\n".join(lines[idx:]).strip()
    return cleaned


class _ReturnSignal(Exception):
    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


class _BudgetExceededError(CadApiScriptError):
    pass


@dataclass
class _UserFunction:
    name: str
    args: ast.arguments
    body: list[ast.stmt]
    defaults: tuple[Any, ...]
    kw_defaults: tuple[Any, ...]
    closure_env: dict[str, Any]


class _SafeAstEvaluator:
    """Deterministic AST walker allowing only arithmetic, safe helpers, and CadBuilder calls."""

    _MAX_STEPS = 120_000
    _MAX_CALL_DEPTH = 16
    _MAX_WHILE_ITERS = 2048

    def __init__(self, builder: CadBuilder, *, soft_asserts: bool = False) -> None:
        self.builder = builder
        self.soft_asserts = bool(soft_asserts)
        self.steps = 0
        self._call_depth = 0
        self.env: dict[str, Any] = {
            "cad": builder,
            "CadBuilder": self._construct_builder,
            "math": _MathNamespace(),
            **_SAFE_BUILTINS,
        }

    def _construct_builder(self, name: str = "Деталь") -> CadBuilder:
        self.builder.set_part(name=name)
        return self.builder

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > self._MAX_STEPS:
            raise _BudgetExceededError("Script exceeded maximum evaluation step budget")

    def run(self, tree: ast.Module) -> None:
        for stmt in tree.body:
            self._exec_stmt(stmt)

    def _assign_target(self, target: ast.AST, value: Any) -> None:
        if isinstance(target, ast.Name):
            if target.id == "_":
                return
            if target.id.startswith("__"):
                raise CadApiScriptError(f"Assignment to dunder name {target.id!r} is forbidden")
            self.env[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            seq = list(value)
            if len(seq) != len(target.elts):
                raise CadApiScriptError("Unpacking length mismatch")
            for sub, item in zip(target.elts, seq, strict=True):
                self._assign_target(sub, item)
        elif isinstance(target, ast.Subscript):
            container = self._eval_expr(target.value)
            key = self._eval_expr(target.slice)
            container[key] = value
        else:
            raise CadApiScriptError(f"Unsupported assignment target: {type(target).__name__}")

    def _call_user_function(
        self, fn: _UserFunction, args: list[Any], kwargs: dict[str, Any]
    ) -> Any:
        if self._call_depth >= self._MAX_CALL_DEPTH:
            raise CadApiScriptError(
                f"Function call depth exceeds limit {self._MAX_CALL_DEPTH} in '{fn.name}'"
            )
        pos_args = [a.arg for a in fn.args.posonlyargs] + [a.arg for a in fn.args.args]
        kwonly_args = [a.arg for a in fn.args.kwonlyargs]
        bound: dict[str, Any] = {}
        n_pos = len(pos_args)
        if len(args) > n_pos and fn.args.vararg is None:
            raise CadApiScriptError(
                f"{fn.name}() takes at most {n_pos} positional arguments ({len(args)} given)"
            )
        for name, val in zip(pos_args, args, strict=False):
            bound[name] = val
        if fn.args.vararg is not None:
            bound[fn.args.vararg.arg] = tuple(args[n_pos:])

        extra_kw: dict[str, Any] = {}
        posonly_names = {a.arg for a in fn.args.posonlyargs}
        for k, v in kwargs.items():
            if k in bound:
                raise CadApiScriptError(f"{fn.name}() got multiple values for argument '{k}'")
            if (k in pos_args and k not in posonly_names) or k in kwonly_args:
                bound[k] = v
            elif fn.args.kwarg is not None:
                extra_kw[k] = v
            else:
                raise CadApiScriptError(f"{fn.name}() got an unexpected keyword argument '{k}'")
        if fn.args.kwarg is not None:
            bound[fn.args.kwarg.arg] = extra_kw

        if fn.defaults:
            def_offset = n_pos - len(fn.defaults)
            for idx, def_val in enumerate(fn.defaults):
                name = pos_args[def_offset + idx]
                if name not in bound:
                    bound[name] = def_val
        for name, def_val in zip(kwonly_args, fn.kw_defaults, strict=True):
            if name not in bound and def_val is not None:
                bound[name] = def_val

        for name in [*pos_args, *kwonly_args]:
            if name not in bound:
                raise CadApiScriptError(f"{fn.name}() missing required argument '{name}'")

        saved_env = self.env
        self._call_depth += 1
        try:
            # Inherit live globals + closure so module-level constants and sibling helpers work.
            self.env = {**saved_env, **fn.closure_env, **bound}
            for sub in fn.body:
                self._exec_stmt(sub)
            return None
        except _ReturnSignal as ret:
            return ret.value
        finally:
            self._call_depth -= 1
            self.env = saved_env

    def _eval_comprehension(
        self,
        generators: list[ast.comprehension],
        emit: Any,
        *,
        limit: int = 1024,
    ) -> None:
        if len(generators) > 3:
            raise CadApiScriptError("Comprehensions with more than 3 clauses are not supported")
        count = 0

        def _walk(idx: int) -> None:
            nonlocal count
            gen = generators[idx]
            items = list(self._eval_expr(gen.iter))
            if len(items) > 512:
                raise CadApiScriptError("Comprehension iterable exceeds 512 items")
            for item in items:
                self._tick()
                self._assign_target(gen.target, item)
                if not all(bool(self._eval_expr(cond)) for cond in gen.ifs):
                    continue
                if idx + 1 < len(generators):
                    _walk(idx + 1)
                else:
                    count += 1
                    if count > limit:
                        raise CadApiScriptError(f"Comprehension exceeds {limit} items")
                    emit()

        saved = dict(self.env)
        try:
            _walk(0)
        finally:
            self.env = saved

    def _exec_stmt(self, stmt: ast.AST) -> None:
        self._tick()
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Break):
            raise _BreakSignal()
        if isinstance(stmt, ast.Continue):
            raise _ContinueSignal()
        if isinstance(stmt, ast.Return):
            val = self._eval_expr(stmt.value) if stmt.value is not None else None
            raise _ReturnSignal(val)
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name.startswith("__"):
                raise CadApiScriptError(f"Defining dunder function {stmt.name!r} is forbidden")
            if stmt.decorator_list:
                raise CadApiScriptError("Function decorators are not supported")
            defaults = tuple(self._eval_expr(d) for d in stmt.args.defaults)
            kw_defaults = tuple(
                self._eval_expr(d) if d is not None else None for d in stmt.args.kw_defaults
            )
            self.env[stmt.name] = _UserFunction(
                name=stmt.name,
                args=stmt.args,
                body=stmt.body,
                defaults=defaults,
                kw_defaults=kw_defaults,
                closure_env=dict(self.env),
            )
            return
        if isinstance(stmt, ast.Expr):
            self._eval_expr(stmt.value)
            return
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name != "math":
                    raise CadApiScriptError(
                        f"Import not allowed: '{alias.name}' (only math is allowed)"
                    )
                self.env[alias.asname or "math"] = _MathNamespace()
            return
        if isinstance(stmt, ast.ImportFrom):
            if stmt.module != "math":
                raise CadApiScriptError(
                    f"Import not allowed: 'from {stmt.module}' (only math is allowed)"
                )
            for alias in stmt.names:
                if alias.name == "*":
                    self.env.update(_SAFE_MATH)
                elif alias.name in _SAFE_MATH:
                    self.env[alias.asname or alias.name] = _SAFE_MATH[alias.name]
                else:
                    raise CadApiScriptError(f"Unsupported math symbol: {alias.name}")
            return
        if isinstance(stmt, ast.Assign):
            val = self._eval_expr(stmt.value)
            for target in stmt.targets:
                self._assign_target(target, val)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._assign_target(stmt.target, self._eval_expr(stmt.value))
            return
        if isinstance(stmt, ast.AugAssign):
            op_fn = _BIN_OPS.get(type(stmt.op))
            if op_fn is None:
                raise CadApiScriptError(f"Unsupported augmented operator: {type(stmt.op).__name__}")
            cur = self._eval_expr(stmt.target)
            rhs = self._eval_expr(stmt.value)
            self._assign_target(stmt.target, op_fn(cur, rhs))
            return
        if isinstance(stmt, ast.If):
            branch = stmt.body if bool(self._eval_expr(stmt.test)) else stmt.orelse
            for sub in branch:
                self._exec_stmt(sub)
            return
        if isinstance(stmt, ast.For):
            iterable = list(self._eval_expr(stmt.iter))
            if len(iterable) > 512:
                raise CadApiScriptError(f"Loop length {len(iterable)} exceeds limit 512")
            for item in iterable:
                self._assign_target(stmt.target, item)
                try:
                    for sub in stmt.body:
                        self._exec_stmt(sub)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    break
            return
        if isinstance(stmt, ast.While):
            iters = 0
            while bool(self._eval_expr(stmt.test)):
                iters += 1
                if iters > self._MAX_WHILE_ITERS:
                    raise CadApiScriptError(
                        f"While loop exceeded limit {self._MAX_WHILE_ITERS} iterations"
                    )
                try:
                    for sub in stmt.body:
                        self._exec_stmt(sub)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    break
            return
        if isinstance(stmt, ast.Try):
            try:
                for sub in stmt.body:
                    self._exec_stmt(sub)
            except (_ReturnSignal, _BreakSignal, _ContinueSignal, _BudgetExceededError):
                raise
            except Exception as exc:  # noqa: BLE001
                handled = False
                for handler in stmt.handlers:
                    handled = True
                    if handler.name:
                        self.env[handler.name] = str(exc)
                    for sub in handler.body:
                        self._exec_stmt(sub)
                    break
                if not handled:
                    raise
            else:
                for sub in stmt.orelse:
                    self._exec_stmt(sub)
            finally:
                for sub in stmt.finalbody:
                    self._exec_stmt(sub)
            return
        if isinstance(stmt, ast.Assert):
            if not bool(self._eval_expr(stmt.test)):
                msg = (
                    str(self._eval_expr(stmt.msg))
                    if stmt.msg is not None
                    else "Dimension assertion failed"
                )
                if self.soft_asserts:
                    warn = f"предупреждение самопроверки скрипта: {msg}"
                    self.builder.soft_warnings.append(warn)
                    self.builder.note(warn)
                    return
                raise CadApiScriptError(f"AssertionError: {msg}")
            return
        raise CadApiScriptError(f"Unsupported Python statement: {type(stmt).__name__}")

    def _eval_expr(self, node: ast.AST) -> Any:
        self._tick()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id.startswith("__"):
                raise CadApiScriptError(f"Access to {node.id!r} is forbidden")
            if node.id in self.env:
                return self.env[node.id]
            raise CadApiScriptError(f"Undefined variable: {node.id!r}")
        if isinstance(node, ast.List):
            return [self._eval_expr(e) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._eval_expr(e) for e in node.elts)
        if isinstance(node, ast.Set):
            return {self._eval_expr(e) for e in node.elts}
        if isinstance(node, ast.Dict):
            return {
                self._eval_expr(k): self._eval_expr(v)
                for k, v in zip(node.keys, node.values, strict=True)
                if k is not None
            }
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            out_list: list[Any] = []
            self._eval_comprehension(
                node.generators, lambda: out_list.append(self._eval_expr(node.elt))
            )
            return out_list
        if isinstance(node, ast.SetComp):
            out_set: set[Any] = set()
            self._eval_comprehension(
                node.generators, lambda: out_set.add(self._eval_expr(node.elt))
            )
            return out_set
        if isinstance(node, ast.DictComp):
            out_dict: dict[Any, Any] = {}
            self._eval_comprehension(
                node.generators,
                lambda: out_dict.__setitem__(
                    self._eval_expr(node.key), self._eval_expr(node.value)
                ),
            )
            return out_dict
        if isinstance(node, ast.BinOp):
            op_fn = _BIN_OPS.get(type(node.op))
            if op_fn is None:
                raise CadApiScriptError(f"Unsupported binary operator: {type(node.op).__name__}")
            left = self._eval_expr(node.left)
            right = self._eval_expr(node.right)
            if isinstance(node.op, ast.Pow) and isinstance(right, (int, float)) and abs(right) > 12:
                raise CadApiScriptError("Exponent exceeds safety limit")
            return op_fn(left, right)
        if isinstance(node, ast.UnaryOp):
            op_fn = _UNARY_OPS.get(type(node.op))
            if op_fn is None:
                raise CadApiScriptError(f"Unsupported unary operator: {type(node.op).__name__}")
            return op_fn(self._eval_expr(node.operand))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                res: Any = True
                for val_node in node.values:
                    res = self._eval_expr(val_node)
                    if not res:
                        return res
                return res
            res = False
            for val_node in node.values:
                res = self._eval_expr(val_node)
                if res:
                    return res
            return res
        if isinstance(node, ast.Compare):
            left = self._eval_expr(node.left)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                fn = _CMP_OPS.get(type(op))
                if fn is None:
                    raise CadApiScriptError(f"Unsupported comparison: {type(op).__name__}")
                right = self._eval_expr(comp)
                if not fn(left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return (
                self._eval_expr(node.body)
                if bool(self._eval_expr(node.test))
                else self._eval_expr(node.orelse)
            )
        if isinstance(node, ast.Subscript):
            val = self._eval_expr(node.value)
            if isinstance(node.slice, ast.Slice):
                lo = self._eval_expr(node.slice.lower) if node.slice.lower else None
                hi = self._eval_expr(node.slice.upper) if node.slice.upper else None
                st = self._eval_expr(node.slice.step) if node.slice.step else None
                return val[slice(lo, hi, st)]
            return val[self._eval_expr(node.slice)]
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise CadApiScriptError(f"Access to private attribute '{node.attr}' is forbidden")
            obj = self._eval_expr(node.value)
            if not isinstance(obj, (CadBuilder, _MathNamespace, list, tuple, dict, set, str)):
                raise CadApiScriptError(f"Attribute access on {type(obj).__name__} is not allowed")
            try:
                return getattr(obj, node.attr)
            except AttributeError as exc:
                msg = f"Unknown method/attribute '{node.attr}': {exc}"
                if isinstance(obj, CadBuilder):
                    pub_methods = [m for m in dir(CadBuilder) if not m.startswith("_")]
                    close = difflib.get_close_matches(node.attr, pub_methods, n=5, cutoff=0.5)
                    if close:
                        msg += f". Похожие методы: {', '.join(close)}"
                    if node.attr in {
                        "Placement",
                        "Vector",
                        "Rotation",
                        "Part",
                        "App",
                        "FreeCAD",
                        "makeCylinder",
                        "makeBox",
                    }:
                        msg += (
                            ". Подсказка: объекты FreeCAD недоступны; размещение задаётся словарём "
                            'placement={"position_mm":[x,y,z],"axis":[ax,ay,az],"angle_deg":a} '
                            "или CSG-методами cad.cylinder/cone/box/prism/revolve(base=..., direction=...)"
                        )
                raise CadApiScriptError(msg) from exc
        if isinstance(node, ast.Call):
            fn = self._eval_expr(node.func)
            args = [self._eval_expr(a) for a in node.args]
            kwargs = {
                kw.arg: self._eval_expr(kw.value) for kw in node.keywords if kw.arg is not None
            }
            if isinstance(fn, _UserFunction):
                return self._call_user_function(fn, args, kwargs)
            if (
                fn in _SAFE_BUILTINS.values()
                or fn in _SAFE_MATH.values()
                or fn == self._construct_builder
            ):
                try:
                    return fn(*args, **kwargs)
                except TypeError as exc:
                    raise CadApiScriptError(f"Invalid call arguments: {exc}") from exc
            bound_self = getattr(fn, "__self__", None)
            if isinstance(bound_self, (CadBuilder, list, tuple, dict, set, str)):
                try:
                    return fn(*args, **kwargs)
                except TypeError as exc:
                    msg = f"Invalid call arguments: {exc}"
                    if isinstance(bound_self, CadBuilder):
                        fn_name = getattr(fn, "__name__", "")
                        sig_target = (
                            bound_self._add_profile_op
                            if fn_name in ("pocket", "boss", "rib")
                            else fn
                        )
                        try:
                            sig_str = str(inspect.signature(sig_target))[:400]
                            msg += f". Сигнатура {fn_name or 'method'}{sig_str}"
                        except (TypeError, ValueError):
                            pass
                    raise CadApiScriptError(msg) from exc
            raise CadApiScriptError(f"Calling {fn!r} is not allowed")
        if isinstance(node, ast.JoinedStr):
            return "".join(
                str(self._eval_expr(v.value)) if isinstance(v, ast.FormattedValue) else str(v.value)
                for v in node.values
            )
        raise CadApiScriptError(f"Unsupported Python expression: {type(node).__name__}")


def execute_cad_api_script(
    raw_code: str,
    *,
    allow_trailing_recovery: bool = False,
    soft_asserts: bool = False,
) -> CadApiBuildResult:
    """Safely parse and evaluate a VLM-authored CadBuilder script without exec/eval."""
    code = extract_python_code(raw_code)
    if not code:
        raise CadApiScriptError("Empty CadBuilder script")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise CadApiScriptError(f"SyntaxError at line {exc.lineno}: {exc.msg}") from exc
    builder = CadBuilder(soft_mode=soft_asserts)
    evaluator = _SafeAstEvaluator(builder, soft_asserts=soft_asserts)
    try:
        evaluator.run(tree)
    except CadApiScriptError as exc:
        if allow_trailing_recovery and builder._features:
            builder.note(f"игнорирована завершающая ошибка скрипта: {str(exc)[:140]}")
            return builder.build_result(code)
        raise
    return builder.build_result(code)
