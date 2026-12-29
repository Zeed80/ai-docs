"""Headless FreeCAD/OpenCascade compiler for confirmed Engineering IR trees."""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import itertools
import json
import math
import re
import subprocess
import sys
import tempfile
import threading
import zipfile
import zlib
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

import FreeCAD as App
import Mesh
import Part
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from step_canonical import canonicalize_step_bytes


class Feature(BaseModel):
    # Strict boundary is deliberate (sandboxed kernel); the traceability
    # fields the backend attaches (param_provenance — D2) are accepted but
    # unused here: the kernel builds geometry from ``params`` only.
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "extrude", "hole", "boss", "pocket", "fillet", "chamfer",
        # D3/Ф2.4: revolve/loft/sweep are alternative BASE features (a shaft
        # profile spun about Z; circle-or-sketch sections lofted along Z; a
        # circle-or-sketch profile swept along a real 3D path); shell
        # hollows the final solid; thread is cosmetic per ЕСКД (reported,
        # not modeled).
        "revolve", "loft", "sweep", "shell", "thread",
        # Turned-part cuts a pocket cannot express: a pocket is cut from the top
        # face straight down -Z, while an annular groove goes all the way round
        # a cylindrical surface and a keyway is milled into that surface from
        # the side. Both are on every real shaft drawing.
        "groove", "keyway",
        # Ф2.5: rib — a thin reinforcing wall, fused exactly like a boss
        # (same primitives), kept as its own kind so a downstream DFM/
        # technology-process reader can tell "structural rib" from
        # "bolt boss" without re-deriving it from shape heuristics.
        "rib",
        # Призматическая деталь по трём видам (метод views): контур вида,
        # выдавленный насквозь вдоль оси взгляда, пересекается с телом;
        # cut_prism — полость: контур сечения, выдавленный в пределах
        # ``range_mm`` вдоль оси взгляда, вычитается.
        "intersect", "cut_prism",
        # Multi-body boolean operations (fuse / cut / common between bodies).
        "boolean",
        # Pre-built OpenCascade B-Rep solid from sandboxed FreeCAD Python (`cad_native`).
        "brep",
        # Editable step fragment of a `cad_native` FreeCAD script (P7.1 / A6).
        "brep_step",
    ]
    source_entity_ids: list[str] = Field(default_factory=list, max_length=500)
    # Ф2.6c: native EMG Feature node id(s) this operation realizes — a
    # different id namespace than source_entity_ids above, accepted but
    # unused here for the same reason (the backend draws the realizes edge;
    # the kernel builds geometry from params only).
    source_feature_ids: list[str] = Field(default_factory=list, max_length=500)
    params: dict[str, Any] = Field(default_factory=dict)
    param_provenance: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(ge=0, le=1)
    # Ф2.1: independent body this feature belongs to. Default 0 — every
    # existing single-body candidate is one implicit group and compiles
    # exactly as before (see _build_shape).
    body_index: int = Field(default=0, ge=0, le=511)


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    features: list[Feature] = Field(min_length=1, max_length=1200)
    score: float = Field(ge=0, le=1)
    label: str = Field(min_length=1, max_length=500)
    missing_data: list[str] = Field(default_factory=list, max_length=500)
    correspondences: list[str] = Field(default_factory=list, max_length=500)


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: Candidate
    confirm_assumptions: bool = False
    metadata: dict[str, str | int | float | bool | None] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def metadata_is_bounded(cls, value: dict) -> dict:
        if len(value) > 30 or any(len(str(key)) > 100 or len(str(item)) > 1000 for key, item in value.items()):
            raise ValueError("metadata is too large")
        return value


class CompareStepIouRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    truth_step_b64: str = Field(min_length=16, max_length=32 * 1024 * 1024)
    pred_step_b64: str = Field(min_length=16, max_length=32 * 1024 * 1024)


app = FastAPI(title="Engineering CAD Kernel", version="1.0.0")

# Only independent bodies may be reused. Intermediate operations inside one
# body are deliberately excluded: OCC booleans are order-sensitive and a
# cached prefix is not a proof that a changed downstream tree is equivalent.
# BREP text is detached from FreeCAD documents and bounded to avoid retaining
# native Shape objects or growing process memory without limit.
_BODY_CACHE_MAX_ENTRIES = 128
_body_cache: OrderedDict[
    str, tuple[str, list[str], list[dict[str, Any]], str]
] = OrderedDict()
_body_cache_lock = threading.RLock()

# Operation checkpoints are detached BREP snapshots after every operation in
# the deterministic staged execution order. They are separate from the complete
# body cache above: the latter is an all-or-nothing optimization, while these
# entries may only resume the longest exact chain prefix. Every cache hit is
# reopened and matched against its stored topology signature before use.
_OPERATION_CHECKPOINT_CACHE_MAX_ENTRIES = 512
_operation_checkpoint_cache: OrderedDict[
    str, tuple[str, list[str], list[dict[str, Any]], str]
] = OrderedDict()
_operation_checkpoint_cache_lock = threading.RLock()


def _number(params: dict[str, Any], name: str, *, maximum: float = 100_000) -> float:
    value = params.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(422, f"Feature parameter {name!r} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result <= 0 or result > maximum:
        raise HTTPException(422, f"Feature parameter {name!r} is outside supported bounds")
    return result


def _coordinate(params: dict[str, Any], name: str, *, limit: float = 100_000) -> float:
    """A feature CENTRE, which may legitimately be zero or negative.

    ``_number`` rejects anything <= 0 because it reads sizes; a hole on the axis
    of a flange sits at exactly (0, 0), and holes on a bolt circle sit at
    negative coordinates for half the pattern.
    """
    value = params.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(422, f"Feature parameter {name!r} must be numeric")
    result = float(value)
    if not math.isfinite(result) or abs(result) > limit:
        raise HTTPException(422, f"Feature parameter {name!r} is outside supported bounds")
    return result


# X2 (корпуса): рабочая плоскость — грань призматического основания. Элемент
# строится в системе этой грани (её плоскость — местный «верх», местный +Z
# смотрит наружу детали, местные x/y — от угла грани, как у верхней) и
# переносится на место матрицей. Без этого бобышка, карман и ребро возможны
# только по +Z, а у корпуса приливы и карманы есть на каждой стороне.
_WORK_PLANES = ("top", "bottom", "front", "back", "left", "right")


def _work_plane_frame(name: str, width: float, height: float, depth: float):
    """(ширина, высота, толщина под гранью, матрица местная → мировая)."""
    if name == "top":
        u, v, n, origin = (1, 0, 0), (0, 1, 0), (0, 0, 1), (0.0, 0.0, 0.0)
        extents = (width, height, depth)
    elif name == "bottom":
        u, v, n, origin = (1, 0, 0), (0, -1, 0), (0, 0, -1), (0.0, height, depth)
        extents = (width, height, depth)
    elif name == "front":
        u, v, n, origin = (1, 0, 0), (0, 0, 1), (0, -1, 0), (0.0, height, 0.0)
        extents = (width, depth, height)
    elif name == "back":
        u, v, n, origin = (0, 0, 1), (1, 0, 0), (0, 1, 0), (0.0, 0.0, 0.0)
        extents = (depth, width, height)
    elif name == "left":
        u, v, n, origin = (0, 0, 1), (0, 1, 0), (-1, 0, 0), (width, 0.0, 0.0)
        extents = (depth, height, width)
    else:  # right
        u, v, n, origin = (0, 1, 0), (0, 0, 1), (1, 0, 0), (0.0, 0.0, 0.0)
        extents = (height, depth, width)
    matrix = App.Matrix(
        u[0], v[0], n[0], origin[0],
        u[1], v[1], n[1], origin[1],
        u[2], v[2], n[2], origin[2],
        0.0, 0.0, 0.0, 1.0,
    )
    return extents[0], extents[1], extents[2], matrix


def _check_footprint(
    kind: str, x: float, y: float, radius: float,
    *, axis_centred: bool, outer_radius: float, width: float, height: float,
) -> None:
    """Does this cut/boss stay inside the material it is applied to?"""
    if axis_centred:
        if math.hypot(x, y) + radius > outer_radius + 1e-6:
            raise HTTPException(
                422,
                f"{kind} at ({x:g}, {y:g}) reaches past the turned outer radius "
                f"{outer_radius:g} mm",
            )
        return
    if x - radius < -1e-6 or y - radius < -1e-6 or x + radius > width + 1e-6 or y + radius > height + 1e-6:
        raise HTTPException(422, f"{kind} lies outside the base footprint")


def _top_z_at(shape: Part.Shape, x: float, y: float) -> float:
    probe = Part.makeLine(
        App.Vector(x, y, shape.BoundBox.ZMin - 1.0),
        App.Vector(x, y, shape.BoundBox.ZMax + 1.0),
    )
    section = shape.copy().section(probe)
    levels = [vertex.Point.z for vertex in section.Vertexes]
    if not levels:
        raise HTTPException(422, "Hole center has no supporting material")
    return max(levels)


def _heal_and_check_solid(cand: Part.Shape) -> Part.Shape | None:
    """Verify a solid satisfies full B-Rep manifold/validity invariants, healing if needed."""
    def _ok(s: Part.Shape) -> bool:
        return (
            not s.isNull()
            and s.Volume > 1e-6
            and len(s.Solids) >= 1
            and s.isClosed()
            and s.isValid()
        )

    if _ok(cand):
        return cand
    try:
        cleaned = cand.removeSplitter()
        if _ok(cleaned):
            return cleaned
    except Exception:  # noqa: BLE001
        pass
    try:
        healed = cand.copy()
        healed.fix(1e-4, 1e-4, 1e-4)
        healed = _clean_boolean_shape(healed)
        if _ok(healed):
            return healed
    except Exception:  # noqa: BLE001
        pass
    return None


def _cut_feature(
    shape: Part.Shape, tool: Part.Shape, label: str, warnings: list[str]
) -> Part.Shape:
    """Subtract one feature, and never let it cost the whole part."""
    try:
        candidate = shape.copy().cut(tool)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"{label} not built: OpenCascade rejected the cut ({str(exc)[:100]})")
        return shape
    healed = _heal_and_check_solid(candidate)
    if healed is not None:
        return healed
    warnings.append(
        f"{label} not built: OpenCascade returned invalid geometry for this cut"
    )
    return shape


def _bottom_z_at(shape: Part.Shape, x: float, y: float) -> float:
    """The LOWEST material level under a point — the mirror of _top_z_at.

    A hole drilled from the right-hand face needs the face it starts at, and
    that is the bottom of the material, not the top.
    """
    probe = Part.makeLine(
        App.Vector(x, y, shape.BoundBox.ZMin - 1.0),
        App.Vector(x, y, shape.BoundBox.ZMax + 1.0),
    )
    section = shape.copy().section(probe)
    levels = [vertex.Point.z for vertex in section.Vertexes]
    if not levels:
        raise HTTPException(422, "Hole center has no supporting material")
    return min(levels)


def _radial_hole_tool(
    shape: Part.Shape,
    feature: "Feature",
    radius: float,
    through: Any,
    warnings: list[str],
    request: "CompileRequest",
) -> Part.Shape:
    """A hole drilled ACROSS the axis, at an angular position round the shaft."""
    z = _coordinate(feature.params, "axial_position_mm")
    angle = (
        _coordinate(feature.params, "angle_deg")
        if "angle_deg" in feature.params
        else 0.0
    )
    bounds = shape.BoundBox
    if z < bounds.ZMin - 1e-6 or z > bounds.ZMax + 1e-6:
        raise HTTPException(422, "Cross hole lies outside the part along its axis")
    surface_radius = _radius_at(shape, z, inner=False)
    if surface_radius <= 0.0:
        raise HTTPException(422, "Cross hole has no supporting material at that position")
    if radius >= surface_radius:
        raise HTTPException(422, "Cross hole is wider than the material it passes through")

    if through is False:
        depth = _number(feature.params, "depth_mm", maximum=2.0 * surface_radius)
        start_x = surface_radius + 1.0
        length = depth + 1.0
        origin = App.Vector(start_x, 0.0, z)
        direction = App.Vector(-1.0, 0.0, 0.0)
    else:
        if through is None and not request.confirm_assumptions:
            raise HTTPException(409, "Unknown cross-hole depth requires explicit confirmation")
        if through is None:
            warnings.append(
                f"Cross hole {2 * radius:g}mm compiled as through because depth is unknown"
            )
        length = 2.0 * (surface_radius + 1.0)
        origin = App.Vector(-(surface_radius + 1.0), 0.0, z)
        direction = App.Vector(1.0, 0.0, 0.0)

    tool = Part.makeCylinder(radius, length, origin, direction)
    if abs(angle) > 1e-9:
        tool.rotate(App.Vector(0.0, 0.0, 0.0), App.Vector(0.0, 0.0, 1.0), angle)
    return tool


# Дорожка У (У4): элемент по 3D-размещению — точка на поверхности, ось
# (у выреза — в материал, у прибавления — наружу) и опорное направление в
# плоскости элемента. Инструмент строится в системе элемента (местная Z — ось)
# и переносится матрицей, как элемент на грани корпуса. Радиальное отверстие
# под любым углом, наклонное отверстие, лыска (прямоугольный карман на
# цилиндре), отверстие во фланце не по оси — частные случаи одного пути.
def _feature_frame_matrix(params: dict) -> App.Matrix:
    placement = params.get("placement")
    if not isinstance(placement, dict):
        raise HTTPException(422, "placement must be an object")

    def vector(name: str, default: list[float] | None = None) -> App.Vector:
        raw = placement.get(name, default)
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            raise HTTPException(422, f"placement.{name} must be three numbers")
        values = []
        for value in raw:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise HTTPException(422, f"placement.{name} must be three numbers")
            if not math.isfinite(float(value)) or abs(float(value)) > 100_000:
                raise HTTPException(422, f"placement.{name} is outside supported bounds")
            values.append(float(value))
        return App.Vector(*values)

    origin = vector("origin")
    axis = vector("axis")
    if axis.Length < 1e-9:
        raise HTTPException(422, "placement.axis must not be zero")
    axis.normalize()
    ref = vector("ref", [1.0, 0.0, 0.0])
    ref = ref - axis * ref.dot(axis)
    if ref.Length < 1e-6:
        ref = App.Vector(0.0, 0.0, 1.0) - axis * axis.z
        if ref.Length < 1e-6:
            ref = App.Vector(1.0, 0.0, 0.0) - axis * axis.x
    ref.normalize()
    side = axis.cross(ref)
    return App.Matrix(
        ref.x, side.x, axis.x, origin.x,
        ref.y, side.y, axis.y, origin.y,
        ref.z, side.z, axis.z, origin.z,
        0.0, 0.0, 0.0, 1.0,
    )


def _view_prism(shape: Part.Shape, feature: "Feature") -> Part.Shape:
    """Контур вида в координатах детали, выдавленный насквозь вдоль оси взгляда.

    ``normal`` — ось взгляда ("x" | "y" | "z"); ``polygon_mm`` — вершины
    контура в двух остальных координатах: для "z" — (x, y), для "y" — (x, z),
    для "x" — (y, z). Направления видов листа приводит к детали вызывающий
    (он знает раскладку ЕСКД); ядро не угадывает знаки.
    """
    normal = feature.params.get("normal")
    if normal not in ("x", "y", "z"):
        raise HTTPException(422, f"{feature.kind}.normal must be 'x', 'y' or 'z'")
    raw = feature.params.get("polygon_mm") or feature.params.get("outline")
    if not isinstance(raw, list) or not (3 <= len(raw) <= 400):
        raise HTTPException(422, "intersect.polygon_mm must list 3..400 points")
    points = [_sketch_point(item, f"intersect.polygon_mm[{i}]") for i, item in enumerate(raw)]

    def lift(a: float, b: float) -> App.Vector:
        if normal == "z":
            return App.Vector(a, b, 0.0)
        if normal == "y":
            return App.Vector(a, 0.0, b)
        return App.Vector(0.0, a, b)

    vertices = [lift(a, b) for a, b in points]
    if (vertices[0] - vertices[-1]).Length > 1e-6:
        vertices.append(vertices[0])
    try:
        wire = Part.makePolygon(vertices)
        face = Part.Face(wire)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the intersect outline: {exc}") from exc
    if face.isNull() or not face.isValid() or face.Area <= 1e-6:
        raise HTTPException(422, "intersect outline is not a valid face")
    direction = {"x": App.Vector(1, 0, 0), "y": App.Vector(0, 1, 0), "z": App.Vector(0, 0, 1)}[normal]
    span = feature.params.get("range_mm")
    if span is not None:
        # Пределы вдоль оси взгляда (полость по разрезу и невидимому контуру).
        if not (isinstance(span, list) and len(span) == 2):
            raise HTTPException(422, f"{feature.kind}.range_mm must be [from, to]")
        low, high = (float(v) for v in span)
        if not (math.isfinite(low) and math.isfinite(high)) or high - low <= 1e-6:
            raise HTTPException(422, f"{feature.kind}.range_mm must be increasing")
        face.translate(direction * low)
        prism = face.extrude(direction * (high - low))
    else:
        reach = shape.BoundBox.DiagonalLength + 10.0
        face.translate(direction * (-reach))
        prism = face.extrude(direction * (2 * reach))
    if prism.isNull() or not prism.isValid() or prism.Volume <= 0:
        raise HTTPException(422, "intersect prism is not a valid solid")
    return prism


def _placed_tool(shape: Part.Shape, feature: "Feature", *, adds_material: bool) -> Part.Shape:
    """Инструмент элемента с ``placement``: круг, прямоугольник или капсула."""
    params = feature.params
    # Не _placement_matrix: так уже названо размещение ТЕЛ (ниже), и
    # одноимённая функция молча перекрывала эту — элемент вставал в (0; 0).
    matrix = _feature_frame_matrix(params)
    diagonal = shape.BoundBox.DiagonalLength
    if feature.kind == "hole":
        radius = _number(params, "diameter_mm", maximum=diagonal) / 2
        if params.get("through", True) is not False:
            tool = Part.makeCylinder(radius, 2 * diagonal + 2, App.Vector(0, 0, -diagonal - 1))
        else:
            depth = _number(params, "depth_mm", maximum=diagonal)
            tool = Part.makeCylinder(radius, depth + 1.0, App.Vector(0, 0, -1.0))
    else:
        depth = _number(params, "depth_mm", maximum=diagonal)
        # Вырез начинается над поверхностью (на кривой поверхности иначе
        # остаётся тонкая корка); прибавление уходит в материал на полразмера
        # следа, чтобы слиться с кривой поверхностью.
        profile = params.get("profile") or "circle"
        if profile == "circle":
            half = _number(params, "diameter_mm", maximum=diagonal) / 2
        elif profile == "sketch":
            half = 5.0
        else:
            half = min(
                _number(params, "width_mm", maximum=diagonal),
                _number(params, "height_mm", maximum=diagonal),
            ) / 2
        start = -min(half, 5.0) if adds_material else -1.0
        height = depth - start
        if profile == "circle":
            tool = Part.makeCylinder(half, height, App.Vector(0, 0, start))
        elif profile == "sketch":
            tool = _sketch_tool(feature, 0.0, 0.0, start, height)
        elif profile in ("rectangle", "slot"):
            width = _number(params, "width_mm", maximum=diagonal)
            length = _number(params, "height_mm", maximum=diagonal)
            if profile == "rectangle":
                tool = Part.makeBox(width, length, height, App.Vector(-width / 2, -length / 2, start))
            else:
                # Капсула: ``width_mm`` — габарит вдоль опорного направления,
                # ``height_mm`` — ширина прорези.
                r = length / 2
                straight = max(width - length, 0.0)
                tool = Part.makeBox(straight, length, height, App.Vector(-straight / 2, -r, start))
                for end in (-straight / 2, straight / 2):
                    tool = tool.fuse(Part.makeCylinder(r, height, App.Vector(end, 0, start)))
                tool = tool.removeSplitter()
        else:
            raise HTTPException(422, f"Unsupported placed {feature.kind} profile {profile!r}")
    tool = tool.transformShape(matrix, True)
    if not adds_material and tool.common(shape).Volume <= 1e-6:
        raise HTTPException(422, f"placed {feature.kind} does not reach any material")
    return tool


def _edge_key(edge: Part.Edge) -> str:
    bounds = edge.BoundBox
    try:
        curve_name = edge.Curve.__class__.__name__
    except Exception:  # noqa: BLE001
        curve_name = "Degenerated" if getattr(edge, "Degenerated", False) else "Undefined"
    payload = {
        "curve": curve_name,
        "length": round(edge.Length, 6),
        "bounds": [round(value, 6) for value in (
            bounds.XMin, bounds.YMin, bounds.ZMin,
            bounds.XMax, bounds.YMax, bounds.ZMax,
        )],
        "vertices": sorted([
            [round(vertex.Point.x, 6), round(vertex.Point.y, 6), round(vertex.Point.z, 6)]
            for vertex in edge.Vertexes
        ]),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return f"edge-{digest}"


def _edge_curve_geometry(edge: Part.Edge) -> dict[str, Any]:
    """Return diameter and center for circular/arc edges when available."""
    extra: dict[str, Any] = {}
    try:
        curve = edge.Curve
        if hasattr(curve, "Radius"):
            radius = float(curve.Radius)
            if math.isfinite(radius) and radius > 0:
                extra["diameter_mm"] = round(2.0 * radius, 4)
        if hasattr(curve, "Center"):
            center = curve.Center
            extra["center_mm"] = {
                "x": round(float(center.x), 4),
                "y": round(float(center.y), 4),
                "z": round(float(center.z), 4),
            }
    except Exception:  # noqa: BLE001 — non-analytical curves simply omit circle fields
        pass
    return extra


def _edge_descriptors(
    shape: Part.Shape,
    edge_body_map: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, edge in enumerate(shape.Edges, start=1):
        key = _edge_key(edge)
        item: dict[str, Any] = {
            "key": key,
            "index": index,
            "curve": edge.Curve.__class__.__name__,
            "length_mm": edge.Length,
            "body_index": (edge_body_map or {}).get(key, 0),
            "vertices": [
                {"x": vertex.Point.x, "y": vertex.Point.y, "z": vertex.Point.z}
                for vertex in edge.Vertexes
            ],
            **_edge_curve_geometry(edge),
        }
        result.append(item)
    return result


def _face_normal_and_axes(face: Part.Face) -> dict[str, Any]:
    """Compute outward unit normal, local tangent u_axis, and cylinder metadata."""
    extra: dict[str, Any] = {}
    normal_vec = None
    try:
        u0, u1, v0, v1 = face.ParameterRange
        u_mid = 0.5 * (u0 + u1)
        v_mid = 0.5 * (v0 + v1)
        normal_vec = face.normalAt(u_mid, v_mid)
    except Exception:  # noqa: BLE001
        try:
            if hasattr(face.Surface, "Axis"):
                normal_vec = App.Vector(face.Surface.Axis)
        except Exception:  # noqa: BLE001
            normal_vec = None
    if normal_vec is not None and normal_vec.Length > 1e-9:
        normal_vec.normalize()
        extra["normal"] = {
            "x": round(float(normal_vec.x), 6),
            "y": round(float(normal_vec.y), 6),
            "z": round(float(normal_vec.z), 6),
        }
        up = App.Vector(0.0, 0.0, 1.0) if abs(normal_vec.z) < 0.9 else App.Vector(1.0, 0.0, 0.0)
        u_vec = up.cross(normal_vec)
        if u_vec.Length > 1e-9:
            u_vec.normalize()
            extra["u_axis"] = {
                "x": round(float(u_vec.x), 6),
                "y": round(float(u_vec.y), 6),
                "z": round(float(u_vec.z), 6),
            }
    try:
        surface = face.Surface
        if isinstance(surface, Part.Cylinder):
            extra["cylinder_diameter_mm"] = round(2.0 * float(surface.Radius), 4)
            extra["radius_mm"] = round(float(surface.Radius), 4)
            axis = surface.Axis
            extra["cylinder_axis"] = [
                round(float(axis.x), 6),
                round(float(axis.y), 6),
                round(float(axis.z), 6),
            ]
            center = surface.Center
            extra["cylinder_center_mm"] = {
                "x": round(float(center.x), 4),
                "y": round(float(center.y), 4),
                "z": round(float(center.z), 4),
            }
        elif isinstance(surface, Part.Toroid):
            extra["radius_mm"] = round(float(surface.MinorRadius), 4)
        elif isinstance(surface, Part.Sphere):
            extra["radius_mm"] = round(float(surface.Radius), 4)
        elif isinstance(surface, Part.Cone):
            extra["radius_mm"] = round(float(surface.Radius), 4)
        elif isinstance(surface, Part.Plane) and normal_vec is not None:
            c = face.CenterOfMass
            if abs(normal_vec.x) > 0.999:
                extra["plane_axis"] = "x"
                extra["plane_coord_mm"] = round(float(c.x), 4)
            elif abs(normal_vec.y) > 0.999:
                extra["plane_axis"] = "y"
                extra["plane_coord_mm"] = round(float(c.y), 4)
            elif abs(normal_vec.z) > 0.999:
                extra["plane_axis"] = "z"
                extra["plane_coord_mm"] = round(float(c.z), 4)
    except Exception:  # noqa: BLE001
        pass
    return extra


def _face_key(face: Part.Face) -> str:
    """Ф3.1: a content-stable face id — hashed from geometry, never the raw
    FreeCAD ``Face{n}`` index (which depends on rebuild order and would
    silently rename a user's earlier selection on the next compile). Same
    approach as ``_edge_key`` above, extended with the surface type and
    area — a face additionally needs those to disambiguate two faces that
    happen to share every vertex a pure edge-vertex hash would see (a thin
    slot's two side walls, for one).
    """
    bounds = face.BoundBox
    payload = {
        "surface": face.Surface.__class__.__name__,
        "area": round(face.Area, 6),
        "bounds": [round(value, 6) for value in (
            bounds.XMin, bounds.YMin, bounds.ZMin,
            bounds.XMax, bounds.YMax, bounds.ZMax,
        )],
        "vertices": sorted([
            [round(vertex.Point.x, 6), round(vertex.Point.y, 6), round(vertex.Point.z, 6)]
            for vertex in face.Vertexes
        ]),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return f"face-{digest}"


def _face_descriptors(
    shape: Part.Shape,
    face_body_map: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, face in enumerate(shape.Faces, start=1):
        key = _face_key(face)
        fb = face.BoundBox
        result.append(
            {
                "key": key,
                "index": index,
                "surface": face.Surface.__class__.__name__,
                "area_mm2": face.Area,
                "body_index": (face_body_map or {}).get(key, 0),
                "center_of_mass_mm": {
                    "x": face.CenterOfMass.x,
                    "y": face.CenterOfMass.y,
                    "z": face.CenterOfMass.z,
                },
                "bbox_mm": [
                    round(float(fb.XMin), 4),
                    round(float(fb.YMin), 4),
                    round(float(fb.ZMin), 4),
                    round(float(fb.XMax), 4),
                    round(float(fb.YMax), 4),
                    round(float(fb.ZMax), 4),
                ],
                **_face_normal_and_axes(face),
            }
        )
    return result


def _topology_mesh(
    shape: Part.Shape,
    *,
    linear_deflection: float = 0.3,
    body_shapes: list[tuple[int, Part.Shape]] | None = None,
) -> dict[str, Any]:
    """Ф3.1: per-face tessellation, each face tagged with its own stable
    ``_face_key`` and ``body_index`` — the data an interactive 3D viewer needs
    to raycast against a NAMED primitive per face, isolate bodies, and render
    live exploded views.
    """
    face_body_map: dict[str, int] = {}
    edge_body_map: dict[str, int] = {}
    bodies_meta: list[dict[str, Any]] = []
    if body_shapes:
        for body_index, body_shape in body_shapes:
            for face in body_shape.Faces:
                face_body_map[_face_key(face)] = body_index
            for edge in body_shape.Edges:
                edge_body_map[_edge_key(edge)] = body_index
            try:
                com = body_shape.CenterOfMass
                centroid = [round(float(com.x), 4), round(float(com.y), 4), round(float(com.z), 4)]
            except Exception:  # noqa: BLE001
                bb = body_shape.BoundBox
                centroid = [
                    round(0.5 * (bb.XMin + bb.XMax), 4),
                    round(0.5 * (bb.YMin + bb.YMax), 4),
                    round(0.5 * (bb.ZMin + bb.ZMax), 4),
                ]
            bodies_meta.append(
                {
                    "body_index": body_index,
                    "centroid": centroid,
                    "volume_mm3": round(float(body_shape.Volume), 4),
                    "bounds_mm": _shape_bounds(body_shape),
                }
            )

    faces = []
    for face in shape.Faces:
        try:
            vertices, triangles = face.tessellate(linear_deflection)
        except Exception:  # noqa: BLE001 — one bad face must not sink the export
            continue
        if not vertices or not triangles:
            continue
        key = _face_key(face)
        faces.append({
            "key": key,
            "body_index": face_body_map.get(key, 0),
            "vertices": [[v.x, v.y, v.z] for v in vertices],
            "triangles": [list(t) for t in triangles],
        })
    edges = []
    for edge in shape.Edges:
        try:
            points = edge.discretize(Deflection=linear_deflection)
        except Exception:  # noqa: BLE001 — one bad edge must not sink the export
            continue
        if len(points) < 2:
            continue
        key = _edge_key(edge)
        edges.append({
            "key": key,
            "body_index": edge_body_map.get(key, 0),
            "polyline": [[p.x, p.y, p.z] for p in points],
        })
    return {
        "schema": "cad-kernel-topology/1.1",
        "faces": faces,
        "edges": edges,
        "bodies": bodies_meta,
    }


def _topology_signature(
    shape: Part.Shape,
    *,
    face_keys: list[str] | None = None,
    edge_keys: list[str] | None = None,
) -> str:
    """Content signature for checkpoint validation, independent of OCC indices."""
    bounds = shape.BoundBox
    f_keys = face_keys if face_keys is not None else sorted(_face_key(face) for face in shape.Faces)
    e_keys = edge_keys if edge_keys is not None else sorted(_edge_key(edge) for edge in shape.Edges)
    payload = {
        "schema": "cad-kernel-topology-signature/1.0",
        "solids": len(shape.Solids),
        "shells": len(shape.Shells),
        "faces": f_keys,
        "edges": e_keys,
        "volume_mm3": round(float(shape.Volume), 6),
        "area_mm2": round(float(shape.Area), 6),
        "bounds_mm": [round(value, 6) for value in (
            bounds.XMin, bounds.YMin, bounds.ZMin,
            bounds.XMax, bounds.YMax, bounds.ZMax,
        )],
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def _checkpoint_topology(
    shape: Part.Shape, *, already_validated: bool = False
) -> dict[str, Any]:
    """Minimal exact topology mapping and invariants for one stage boundary."""
    face_keys = sorted(_face_key(face) for face in shape.Faces)
    edge_keys = sorted(_edge_key(edge) for edge in shape.Edges)
    return {
        "topology_signature": _topology_signature(
            shape, face_keys=face_keys, edge_keys=edge_keys
        ),
        "face_keys": face_keys,
        "edge_keys": edge_keys,
        "solid_count": len(shape.Solids),
        "shell_count": len(shape.Shells),
        "face_count": len(face_keys),
        "edge_count": len(edge_keys),
        "volume_mm3": float(shape.Volume),
        "brep_valid": (
            bool(not shape.isNull())
            if already_validated
            else bool(not shape.isNull() and shape.isValid())
        ),
        "manifold": bool(shape.isClosed()),
    }


_EXECUTION_STAGE_ORDER = (
    "base", "profile_operations", "turned_cuts", "holes",
    "edge_operations", "shell", "annotations",
)


def _operation_checkpoint_plan(
    request: CompileRequest,
    body_features: list[tuple[int, Feature]],
    base_index: int,
) -> list[dict[str, Any]]:
    """Return the exact staged execution chain used by ``_build_one_body``.

    The input list is not itself an execution order: holes are deliberately
    sorted and edge operations run after every cut. Encoding that truth here
    prevents a superficially equal array prefix from becoming a cache proof.
    """
    by_stage: dict[str, list[tuple[int, Feature]]] = {
        "base": [(index, feature) for index, feature in body_features if index == base_index],
        "profile_operations": [
            (index, feature) for index, feature in body_features
            if feature.kind in ("boss", "pocket", "rib", "intersect", "cut_prism")
        ],
        "turned_cuts": [
            (index, feature) for index, feature in body_features
            if feature.kind in ("groove", "keyway")
        ],
        "holes": sorted(
            [
                (index, feature) for index, feature in body_features
                if feature.kind == "hole"
            ],
            key=lambda item: (
                0 if item[1].params.get("axis") == "radial" else 1,
                float(item[1].params.get("diameter_mm") or 0.0),
                item[0],
            ),
        ),
        "edge_operations": [
            (index, feature) for index, feature in body_features
            if feature.kind in ("fillet", "chamfer")
        ],
        "shell": [
            (index, feature) for index, feature in body_features
            if feature.kind == "shell"
        ],
        "annotations": [
            (index, feature) for index, feature in body_features
            if feature.kind in ("thread", "brep_step")
        ],
    }
    base = next(feature for index, feature in body_features if index == base_index)
    chain = hashlib.sha256(json.dumps({
        "schema": "cad-kernel-operation-chain/1.0",
        "body_index": base.body_index,
        "confirm_assumptions": request.confirm_assumptions,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    result: list[dict[str, Any]] = []
    sequence = 0
    for stage in _EXECUTION_STAGE_ORDER:
        for ordinal, (index, feature) in enumerate(by_stage[stage]):
            # Global indices are intentional: audit addresses must remain true
            # when another body changes feature cardinality.
            stage_payload = {
                "previous_sha256": chain,
                "stage": stage,
                "stage_ordinal": ordinal,
                "feature_index": index,
                "feature": feature.model_dump(mode="json"),
            }
            chain = hashlib.sha256(json.dumps(
                stage_payload, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            result.append({
                "sequence": sequence,
                "checkpoint_id": f"{stage}:{ordinal}:{index}",
                "stage": stage,
                "feature_indices": [index],
                "prefix_sha256": chain,
            })
            sequence += 1
    return result


def _find_edge(shape: Part.Shape, key: str) -> Part.Edge:
    matches = [edge for edge in shape.Edges if _edge_key(edge) == key]
    if len(matches) != 1:
        raise HTTPException(422, "Selected edge no longer exists after preceding operations")
    return matches[0]


def _resolve_edge(shape: Part.Shape, params: dict[str, Any]) -> Part.Edge:
    """The edge an operation applies to: by key, or by what it IS.

    An edge_key can only be known AFTER a solid exists, which is fine for a
    human picking in the editor and impossible for a drawing being redrawn: the
    reader knows "1x45° on the shoulder at Ø80", not a hash. So an operation may
    instead describe the edge — a circle, at this axial position, of this
    diameter — and it is resolved against the shape as it stands at that moment,
    with every preceding cut already applied.

    Ambiguity is an error rather than a guess, and the error LISTS the
    candidates: picking the wrong shoulder silently produces a plausible part
    that is not the one on the sheet.
    """
    key = params.get("edge_key")
    if isinstance(key, str) and key:
        return _find_edge(shape, key)
    selector = params.get("edge_selector")
    if not isinstance(selector, dict):
        raise HTTPException(422, "Edge operation requires edge_key or edge_selector")

    tolerance = selector.get("tolerance_mm")
    tolerance = float(tolerance) if isinstance(tolerance, (int, float)) else 0.25
    wanted_curve = selector.get("curve")
    at_z = selector.get("at_z_mm")
    diameter = selector.get("diameter_mm")

    candidates: list[tuple[float, float, Part.Edge]] = []
    for edge in shape.Edges:
        curve = edge.Curve.__class__.__name__
        if wanted_curve and curve != wanted_curve:
            continue
        centre = edge.BoundBox.Center
        # A circular edge on a turned part lies in a plane of constant z, and
        # its diameter is what the drawing calls the step.
        edge_z = centre.z
        edge_diameter = 2.0 * getattr(edge.Curve, "Radius", 0.0) if curve == "Circle" else 0.0
        if at_z is not None and abs(edge_z - float(at_z)) > tolerance:
            continue
        if diameter is not None and abs(edge_diameter - float(diameter)) > tolerance:
            continue
        candidates.append((edge_z, edge_diameter, edge))

    if not candidates:
        raise HTTPException(
            422,
            "No edge matches the selector "
            f"{ {k: v for k, v in selector.items() if k != 'tolerance_mm'} }",
        )
    candidates.sort(key=lambda item: (item[0], item[1]))
    index = selector.get("index")
    if isinstance(index, int) and not isinstance(index, bool):
        if not 0 <= index < len(candidates):
            raise HTTPException(
                422, f"Edge selector index {index} out of range (0..{len(candidates) - 1})"
            )
        return candidates[index][2]
    if len(candidates) > 1:
        described = ", ".join(
            f"(z={z:.3f}, Ø{d:.3f})" for z, d, _edge in candidates[:8]
        )
        raise HTTPException(
            422,
            f"Edge selector matches {len(candidates)} edges: {described}. "
            "Add index or narrow at_z_mm/diameter_mm.",
        )
    return candidates[0][2]


def _resolve_edges(shape: Part.Shape, params: dict[str, Any]) -> list[Part.Edge]:
    """Resolve one edge or a co-ring set of circular arcs split by a hole/keyway."""
    key = params.get("edge_key")
    if isinstance(key, str) and key:
        return [_find_edge(shape, key)]
    selector = params.get("edge_selector")
    if not isinstance(selector, dict):
        raise HTTPException(422, "Edge operation requires edge_key or edge_selector")
    index = selector.get("index")
    if isinstance(index, int) and not isinstance(index, bool):
        return [_resolve_edge(shape, params)]

    tolerance = selector.get("tolerance_mm")
    tolerance = float(tolerance) if isinstance(tolerance, (int, float)) else 0.25
    wanted_curve = selector.get("curve")
    at_z = selector.get("at_z_mm")
    diameter = selector.get("diameter_mm")

    candidates: list[tuple[float, float, Part.Edge]] = []
    for edge in shape.Edges:
        curve = edge.Curve.__class__.__name__
        if wanted_curve and curve != wanted_curve:
            continue
        centre = edge.BoundBox.Center
        edge_z = centre.z
        edge_diameter = 2.0 * getattr(edge.Curve, "Radius", 0.0) if curve == "Circle" else 0.0
        if at_z is not None and abs(edge_z - float(at_z)) > tolerance:
            continue
        if diameter is not None and abs(edge_diameter - float(diameter)) > tolerance:
            continue
        candidates.append((edge_z, edge_diameter, edge))

    if not candidates:
        raise HTTPException(
            422,
            "No edge matches the selector "
            f"{ {k: v for k, v in selector.items() if k != 'tolerance_mm'} }",
        )
    candidates.sort(key=lambda item: (item[0], item[1]))
    if len(candidates) == 1:
        return [candidates[0][2]]
    zs = [item[0] for item in candidates]
    ds = [item[1] for item in candidates]
    if (
        at_z is not None
        and diameter is not None
        and (max(zs) - min(zs)) <= tolerance * 2.0
        and (max(ds) - min(ds)) <= tolerance * 2.0
    ):
        return [item[2] for item in candidates]
    described = ", ".join(f"(z={z:.3f}, Ø{d:.3f})" for z, d, _edge in candidates[:8])
    raise HTTPException(
        422,
        f"Edge selector matches {len(candidates)} edges: {described}. "
        "Add index or narrow at_z_mm/diameter_mm.",
    )


def _groove_tool(shape: Part.Shape, feature: "Feature") -> Part.Shape:
    """The material an annular groove removes (ГОСТ 8820 and friends).

    A groove goes all the way round the turned surface, so the tool is a ring:
    the cylinder that reaches the surface minus the one that stays. Depth is
    measured inward from the LOCAL surface, which is what the sheet dimensions
    — a groove on a Ø80 step and the same groove on a Ø102 step are the same
    groove, at different radii.
    """
    position = _coordinate(feature.params, "axial_position_mm")
    width = _number(feature.params, "width_mm")
    internal = bool(feature.params.get("internal"))
    z0 = position - width / 2.0
    bounds = shape.BoundBox
    if z0 < bounds.ZMin - 1e-6 or z0 + width > bounds.ZMax + 1e-6:
        raise HTTPException(422, "Groove lies outside the part along its axis")

    surface_radius = _radius_at(shape, position, inner=internal)
    if surface_radius <= 0.0:
        raise HTTPException(422, "Groove has no supporting material at that position")
    root = feature.params.get("root_diameter_mm")
    if isinstance(root, (int, float)) and not isinstance(root, bool):
        root_radius = float(root) / 2.0
    else:
        depth = _number(feature.params, "depth_mm")
        root_radius = (
            surface_radius + depth if internal else surface_radius - depth
        )
    if not internal and root_radius <= 0.0:
        raise HTTPException(422, "Groove is deeper than the material it cuts into")

    origin = App.Vector(0.0, 0.0, z0)
    if internal:
        # An internal groove widens the bore: cut out to the root radius.
        return Part.makeCylinder(root_radius, width, origin).cut(
            Part.makeCylinder(surface_radius, width, origin)
        )
    outer = Part.makeCylinder(surface_radius + 1.0, width, origin)
    return outer.cut(Part.makeCylinder(root_radius, width, origin))


def _keyway_tool(shape: Part.Shape, feature: "Feature") -> Part.Shape:
    """The slot a keyway cutter leaves in a shaft or hub bore (ГОСТ 23360).

    Built lying along the axis at angle 0 and then rotated into place, because
    that is how the sheet states it: a start, a length, a width, a depth from
    the surface, and an angular position. A closed keyway ends in two radii, so
    the tool is a rectangle with a cylinder at each end. When ``internal`` is
    true, the slot is broached radially outward from the central bore wall.
    """
    start = _coordinate(feature.params, "axial_start_mm")
    length = _number(feature.params, "length_mm")
    width = _number(feature.params, "width_mm")
    depth = _number(feature.params, "depth_mm")
    angle = _coordinate(feature.params, "angle_deg") if "angle_deg" in feature.params else 0.0
    is_internal = bool(feature.params.get("internal"))
    end_type = feature.params.get("end_type") or ("open" if is_internal else "closed")

    bounds = shape.BoundBox
    if start < bounds.ZMin - 1e-6 or start + length > bounds.ZMax + 1e-6:
        raise HTTPException(422, "Keyway runs past the end of the part")
    outer_radius = _radius_at(shape, start + length / 2.0, inner=False)
    if outer_radius <= 0.0:
        raise HTTPException(422, "Keyway has no supporting material at that position")
    if is_internal:
        bore_radius = _radius_at(shape, start + length / 2.0, inner=True)
        if bore_radius <= 0.0 or bore_radius >= outer_radius - 1e-4:
            raise HTTPException(422, "Internal keyway requires a central bore at that axial position")
        if bore_radius + depth >= outer_radius - 1e-4:
            raise HTTPException(422, "Internal keyway cuts past the outer wall of the hub")
        # Overshoot 1 mm into the bore cavity so no coplanar cylindrical sliver remains.
        x0 = max(0.05, bore_radius - 1.0)
        height = (bore_radius + depth) - x0
    else:
        if depth >= outer_radius:
            raise HTTPException(422, "Keyway is deeper than the shaft radius")
        # The cutter is built in x: it spans from the surface inward by `depth`,
        # plus 1 mm of overshoot above the surface so the cut is clean.
        x0 = outer_radius - depth
        height = depth + 1.0
    if end_type == "closed":
        if length < width - 1e-6:
            raise HTTPException(
                422,
                f"Closed keyway length_mm ({length:g}) must be >= width_mm ({width:g})",
            )
        body_length = length - width
        if body_length > 1e-6:
            tool = Part.makeBox(
                height, width, body_length,
                App.Vector(x0, -width / 2.0, start + width / 2.0),
            )
            for centre_z in (start + width / 2.0, start + length - width / 2.0):
                cap = Part.makeCylinder(
                    width / 2.0, height,
                    App.Vector(x0, 0.0, centre_z),
                    App.Vector(1.0, 0.0, 0.0),
                )
                tool = tool.fuse(cap)
        else:
            tool = Part.makeCylinder(
                width / 2.0, height,
                App.Vector(x0, 0.0, start + width / 2.0),
                App.Vector(1.0, 0.0, 0.0),
            )
    else:
        # An open keyway runs out through the end face; no end radii.
        tool = Part.makeBox(
            height, width, length, App.Vector(x0, -width / 2.0, start)
        )
    if abs(angle) > 1e-9:
        tool.rotate(App.Vector(0.0, 0.0, 0.0), App.Vector(0.0, 0.0, 1.0), angle)
    return tool


def _radius_at(shape: Part.Shape, z: float, *, inner: bool) -> float:
    """The material radius of a turned part at one axial position.

    Measured off the solid rather than taken from the request: by the time a
    groove is cut, earlier features have already changed the shape, and a depth
    applied to the wrong radius cuts either air or the axis.
    """
    plane = Part.makePlane(
        max(shape.BoundBox.XLength, shape.BoundBox.YLength) * 4.0 + 10.0,
        max(shape.BoundBox.XLength, shape.BoundBox.YLength) * 4.0 + 10.0,
        App.Vector(
            -(max(shape.BoundBox.XLength, shape.BoundBox.YLength) * 2.0 + 5.0),
            -(max(shape.BoundBox.XLength, shape.BoundBox.YLength) * 2.0 + 5.0),
            z,
        ),
    )
    section = shape.copy().section(plane)
    radii = [
        math.hypot(vertex.Point.x, vertex.Point.y) for vertex in section.Vertexes
    ]
    if not radii:
        return 0.0
    return min(radii) if inner else max(radii)


def _revolve_points(raw: Any, label: str) -> list[App.Vector]:
    """Validate and convert an (r, z) profile polyline into kernel vectors."""
    if not isinstance(raw, list) or len(raw) < 2 or len(raw) > 200:
        raise HTTPException(422, f"{label} must be a list of 2..200 points of {{r, z}}")
    points: list[App.Vector] = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(422, f"{label} point must be an object {{r, z}}")
        r, z = item.get("r"), item.get("z")
        for name, value in (("r", r), ("z", z)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise HTTPException(422, f"{label} point {name!r} must be a finite number")
        if float(r) < 0 or float(r) > 100_000 or abs(float(z)) > 100_000:
            raise HTTPException(422, f"{label} point is outside supported bounds")
        points.append(App.Vector(float(r), 0.0, float(z)))
    if max(p.x for p in points) <= 0:
        raise HTTPException(422, f"{label} never leaves the axis — nothing to spin")
    return points


def _revolve_solid(points: list[App.Vector], label: str) -> Part.Shape:
    # close the loop onto the axis (r=0) at both ends unless already there
    closed = list(points)
    if closed[0].x > 1e-9:
        closed.insert(0, App.Vector(0.0, 0.0, closed[0].z))
    if closed[-1].x > 1e-9:
        closed.append(App.Vector(0.0, 0.0, closed[-1].z))
    closed.append(closed[0])
    try:
        face = Part.Face(Part.makePolygon(closed))
        return face.revolve(App.Vector(0, 0, 0), App.Vector(0, 0, 1), 360)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the {label}: {exc}") from exc


def _revolve_base(feature: Feature) -> Part.Shape:
    """D3: a lathe part — the (r, z) profile polyline spun 360° about Z.
    The profile is auto-closed onto the axis, so a simple stepped-shaft
    outline (what a front view of a spindle gives you) is enough.

    Optional ``bore_points`` spin a SECOND coaxial profile and cut it out, so a
    hollow lathe part (a spindle, a sleeve, a stepped bore) is one feature
    rather than a stack of holes. Holes are refused on a revolve base — they
    are positioned against an extrude footprint a lathe part does not have —
    so without this a bored part could not be built at all.
    """
    points = _revolve_points(feature.params.get("profile_points"), "revolve profile_points")
    solid = _revolve_solid(points, "revolve profile")

    raw_bore_runs = feature.params.get("bore_runs")
    raw_bore = feature.params.get("bore_points")
    runs_to_cut: list[tuple[str, Any]] = []
    if isinstance(raw_bore_runs, list) and raw_bore_runs:
        for idx, run in enumerate(raw_bore_runs):
            runs_to_cut.append((f"revolve bore_runs[{idx}]", run))
    elif raw_bore is not None:
        runs_to_cut.append(("revolve bore_points", raw_bore))
    if not runs_to_cut:
        return solid
    outer_max = max(p.x for p in points)
    result = solid
    for label, run in runs_to_cut:
        bore_points = _revolve_points(run, label)
        # The bore must stay inside the material at every z it spans, or the "part"
        # is a contradiction the sheet cannot have meant.
        if max(p.x for p in bore_points) >= outer_max - 1e-9:
            raise HTTPException(
                422, "bore radius reaches or exceeds the outer radius — not a hollow part"
            )
        bore = _revolve_solid(bore_points, label)
        try:
            result = result.cut(bore)
        except Exception as exc:
            raise HTTPException(422, f"OpenCascade rejected the bore cut: {exc}") from exc
        if result.isNull() or not result.isValid() or result.Volume <= 0:
            raise HTTPException(422, "OpenCascade produced invalid geometry after the bore cut")
    return result


def _loft_base(feature: Feature) -> Part.Shape:
    """D3/Ф2.4: sections at increasing Z lofted into one solid — the
    adapter/cone/transition class of parts. Each section is EITHER a circle
    (``diameter_mm`` — the original, still the common case: a round spindle
    nose, a conical adapter) OR an arbitrary profile (``sketch_profile``,
    Ф2.2's own line/arc chain, reused here rather than inventing a second
    profile language) — a round-to-square transition duct is exactly this:
    a circle section lofted into a rectangular sketch section.
    """
    raw = feature.params.get("sections")
    if not isinstance(raw, list) or len(raw) < 2 or len(raw) > 50:
        raise HTTPException(
            422, "loft requires sections: 2..50 items of {z, diameter_mm | sketch_profile}"
        )
    wires = []
    last_z = None
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise HTTPException(422, "loft section must be an object {z, diameter_mm|sketch_profile}")
        z = item.get("z")
        if isinstance(z, bool) or not isinstance(z, (int, float)) or not math.isfinite(float(z)) or abs(float(z)) > 100_000:
            raise HTTPException(422, "loft section 'z' must be a finite number")
        if last_z is not None and float(z) <= last_z:
            raise HTTPException(422, "loft sections must have strictly increasing z")
        last_z = float(z)
        if "sketch_profile" in item:
            wire = _sketch_wire(item["sketch_profile"], (0.0, 0.0), f"loft section[{index}].sketch_profile")
            wire.translate(App.Vector(0.0, 0.0, float(z)))
            wires.append(wire)
        else:
            diameter = _number(item, "diameter_mm")
            circle = Part.Circle(App.Vector(0, 0, float(z)), App.Vector(0, 0, 1), diameter / 2)
            wires.append(Part.Wire(circle.toShape()))
    try:
        solid = Part.makeLoft(wires, True)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the loft sections: {exc}") from exc
    if solid.isNull() or not solid.isValid() or solid.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced an invalid loft solid")
    return solid


def _sweep_path(raw: Any) -> Part.Wire:
    if not isinstance(raw, list) or not (2 <= len(raw) <= 200):
        raise HTTPException(422, "sweep requires path: 2..200 points of [x, y, z]")
    points: list[App.Vector] = []
    for index, point in enumerate(raw):
        if not (isinstance(point, list) and len(point) == 3):
            raise HTTPException(422, f"sweep path[{index}] must be [x, y, z]")
        coords: list[float] = []
        for axis, value in zip("xyz", point, strict=True):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise HTTPException(422, f"sweep path[{index}].{axis} must be a finite number")
            if abs(float(value)) > 100_000:
                raise HTTPException(422, f"sweep path[{index}].{axis} is outside supported bounds")
            coords.append(float(value))
        points.append(App.Vector(*coords))
    edges = []
    for a, b in zip(points, points[1:]):
        if a.distanceToPoint(b) <= 1e-9:
            raise HTTPException(422, "sweep path has two consecutive identical points")
        edges.append(Part.LineSegment(a, b).toShape())
    try:
        wire = Part.Wire(edges)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the sweep path: {exc}") from exc
    if wire.isNull() or not wire.isValid():
        raise HTTPException(422, "sweep path is not a valid wire")
    return wire


def _sweep_base(feature: Feature) -> Part.Shape:
    """Ф2.4: a profile (circle or Ф2.2's sketch_profile) swept along a real
    read path — a bent tube/rail/handle, the class of parts neither a
    straight extrude nor an axis-symmetric revolve can express. The profile
    is built in the XY plane at the origin (the SAME local convention every
    other feature in this kernel already uses) and swept starting from the
    path's own first point; OpenCascade orients it to the path itself
    (``isFrenet=False`` keeps the profile's own up-direction stable along
    straight runs rather than twisting it — the honest default absent an
    explicit up-vector the reader does not give).

    ``transition=1`` (mitered corners), not OCC's own default 0
    ("Transformed"): measured directly against a real bent path — a
    straight-then-90°-turn tube — transition=0 silently drops an entire
    leg's material at the corner (volume matched exactly ONE leg's cylinder,
    not both) while both transition=1 and transition=2 (rounded) integrate
    correctly across the bend. A mitered corner is also the physically
    honest default for a machined/bent part with no fillet radius stated.
    """
    path_wire = _sweep_path(feature.params.get("path"))
    if "sketch_profile" in feature.params:
        profile_wire = _sketch_wire(feature.params["sketch_profile"], (0.0, 0.0), "sweep sketch_profile")
    else:
        diameter = _number(feature.params, "diameter_mm")
        circle = Part.Circle(App.Vector(0, 0, 0), App.Vector(0, 0, 1), diameter / 2)
        profile_wire = Part.Wire(circle.toShape())
    start = path_wire.Vertexes[0].Point
    profile_wire.translate(App.Vector(start.x, start.y, start.z))
    try:
        shape = path_wire.makePipeShell([profile_wire], True, False, 1)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the sweep: {exc}") from exc
    if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced an invalid sweep solid")
    return shape


def _sketch_point(raw: Any, label: str) -> tuple[float, float]:
    if not (isinstance(raw, list) and len(raw) == 2):
        raise HTTPException(422, f"{label} must be [x, y]")
    x, y = raw
    for name, value in (("x", x), ("y", y)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise HTTPException(422, f"{label}.{name} must be a finite number")
        if abs(float(value)) > 100_000:
            raise HTTPException(422, f"{label}.{name} is outside supported bounds")
    return float(x), float(y)


def _sketch_wire(segments: Any, start: tuple[float, float], label: str) -> Part.Wire:
    """D2.2/D2.3: a closed chain of lines/arcs from ``start``, as a Wire.

    Every vertex the wire touches is exactly what the segment list states;
    the ONLY value computed here is an arc's own midpoint, needed for
    FreeCAD's 3-point ``Part.Arc`` constructor — never a position the caller
    did not give (start/end/centre/direction fully determine it). Shared by
    a sketch-profile BASE (``start`` is always (0, 0) — the implicit origin
    every hole on that profile is already relative to) and a sketch-profile
    boss/pocket TOOL (``start`` is the tool's own local reference point,
    ``center_x_mm``/``center_y_mm`` translate the whole tool afterward,
    exactly like the circle/rectangle tool cases already do).
    """
    if not isinstance(segments, list) or not (1 <= len(segments) <= 200):
        raise HTTPException(422, f"{label} must be a list of 1..200 segments")
    edges: list[Part.Shape] = []
    x0, y0 = start
    for index, raw in enumerate(segments):
        if not isinstance(raw, dict):
            raise HTTPException(422, f"{label}[{index}] must be an object")
        kind = raw.get("kind")
        x1, y1 = _sketch_point(raw.get("to"), f"{label}[{index}].to")
        p0 = App.Vector(x0, y0, 0.0)
        p1 = App.Vector(x1, y1, 0.0)
        if kind == "line":
            if math.hypot(x1 - x0, y1 - y0) <= 1e-9:
                raise HTTPException(422, f"{label}[{index}] line has zero length")
            edges.append(Part.LineSegment(p0, p1).toShape())
        elif kind == "arc":
            cx, cy = _sketch_point(raw.get("center"), f"{label}[{index}].center")
            clockwise = raw.get("clockwise")
            if not isinstance(clockwise, bool):
                raise HTTPException(422, f"{label}[{index}].clockwise must be a boolean")
            r0 = math.hypot(x0 - cx, y0 - cy)
            r1 = math.hypot(x1 - cx, y1 - cy)
            if r0 <= 1e-6 or abs(r0 - r1) > max(1e-3, 1e-3 * r0):
                raise HTTPException(
                    422, f"{label}[{index}] arc start/end are not equidistant from its centre"
                )
            start_angle = math.atan2(y0 - cy, x0 - cx)
            end_angle = math.atan2(y1 - cy, x1 - cx)
            sweep = end_angle - start_angle
            if clockwise:
                while sweep >= 0:
                    sweep -= 2 * math.pi
            else:
                while sweep <= 0:
                    sweep += 2 * math.pi
            mid_angle = start_angle + sweep / 2.0
            mid = App.Vector(cx + r0 * math.cos(mid_angle), cy + r0 * math.sin(mid_angle), 0.0)
            try:
                edges.append(Part.Arc(p0, mid, p1).toShape())
            except Exception as exc:
                raise HTTPException(422, f"{label}[{index}] arc is degenerate: {exc}") from exc
        else:
            raise HTTPException(422, f"{label}[{index}].kind must be 'line' or 'arc'")
        x0, y0 = x1, y1
    if math.hypot(x0 - start[0], y0 - start[1]) > 1e-2:
        raise HTTPException(422, f"{label} does not close back onto its start vertex")
    try:
        wire = Part.Wire(edges)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the {label} wire: {exc}") from exc
    if wire.isNull() or not wire.isValid() or not wire.isClosed():
        raise HTTPException(422, f"{label} is not a valid closed loop")
    return wire


def _sketch_face(wire: Part.Wire, label: str) -> Part.Face:
    try:
        face = Part.Face(wire)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected the {label} face: {exc}") from exc
    if face.isNull() or not face.isValid():
        raise HTTPException(422, f"{label} face is not valid")
    return face


def _sketch_extrude_base(base: Feature, depth: float) -> Part.Shape:
    """D2.2: a general prismatic profile extruded ``depth`` along +Z, from
    ``sketch_start`` (defaulting to the implicit (0, 0) start vertex)."""
    start_pt = (
        _sketch_point(base.params["sketch_start"], "sketch_start")
        if "sketch_start" in base.params and base.params["sketch_start"] is not None
        else (0.0, 0.0)
    )
    wire = _sketch_wire(base.params.get("sketch_profile"), start_pt, "sketch_profile")
    face = _sketch_face(wire, "sketch_profile")
    shape = face.extrude(App.Vector(0.0, 0.0, depth))
    if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced an invalid sketch extrude base")
    return shape


def _sketch_tool(feature: Feature, x: float, y: float, z: float, height: float) -> Part.Shape:
    """D2.3: a boss/pocket cut with an arbitrary (not circle/rectangle)
    footprint — any rotated slot, any non-circular pocket. The wire is built
    in the tool's OWN local frame (start from ``sketch_start`` or (0, 0))
    and then translated to (x, y, z).
    """
    start_pt = (
        _sketch_point(feature.params["sketch_start"], "sketch_start")
        if "sketch_start" in feature.params and feature.params["sketch_start"] is not None
        else (0.0, 0.0)
    )
    wire = _sketch_wire(feature.params.get("sketch_profile"), start_pt, "sketch_profile")
    face = _sketch_face(wire, "sketch_profile")
    shape = face.extrude(App.Vector(0.0, 0.0, height))
    shape.translate(App.Vector(x, y, z))
    if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced an invalid sketch tool")
    return shape


def _apply_shell(shape: Part.Shape, feature: Feature) -> Part.Shape:
    """D3: hollow the solid leaving walls of the given thickness, opening the
    top face (the face whose centre sits highest)."""
    thickness = _number(feature.params, "thickness_mm", maximum=10_000)
    if not shape.Faces:
        raise HTTPException(422, "shell requires a solid with faces")
    top = max(shape.Faces, key=lambda f: f.CenterOfMass.z)
    try:
        result = shape.makeThickness([top], -thickness, 1e-3)
    except Exception as exc:
        raise HTTPException(422, f"OpenCascade rejected shell: {exc}") from exc
    if result.isNull() or not result.isValid() or result.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced invalid geometry after shell")
    return result


def _shape_bounds(shape: Part.Shape) -> dict[str, float] | None:
    if shape.isNull() or not shape.Vertexes:
        return None
    box = shape.BoundBox
    return {
        "x_min": float(box.XMin), "x_max": float(box.XMax),
        "y_min": float(box.YMin), "y_max": float(box.YMax),
        "z_min": float(box.ZMin), "z_max": float(box.ZMax),
    }


def _intersect_bounds(
    a: dict[str, float] | None, b: dict[str, float] | None
) -> dict[str, float] | None:
    if not a:
        return b
    if not b:
        return a
    out = {
        "x_min": max(a["x_min"], b["x_min"]),
        "x_max": min(a["x_max"], b["x_max"]),
        "y_min": max(a["y_min"], b["y_min"]),
        "y_max": min(a["y_max"], b["y_max"]),
        "z_min": max(a["z_min"], b["z_min"]),
        "z_max": min(a["z_max"], b["z_max"]),
    }
    if out["x_min"] > out["x_max"] or out["y_min"] > out["y_max"] or out["z_min"] > out["z_max"]:
        return a
    return out


def _operation_localization(
    before: Part.Shape,
    after: Part.Shape,
    *,
    mode: Literal["cut", "add"],
    expected_tool: Part.Shape | None = None,
) -> dict[str, Any]:
    """Measure where one feature changed the B-Rep and whether it changed it there."""
    try:
        actual_volume = max(0.0, float(
            before.Volume - after.Volume
            if mode == "cut" else after.Volume - before.Volume
        ))
        # Fast path for complex multi-feature solids (>35 faces): avoid O(F^2)
        # BRepAlgoAPI_Common / BRepAlgoAPI_Cut audit booleans on every CSG step.
        if mode in ("cut", "add") and expected_tool is not None and len(before.Faces) > 35:
            tool_vol = float(expected_tool.Volume)
            if mode == "cut":
                volume_ok = actual_volume > 1e-6 and (
                    tool_vol <= 0 or actual_volume <= tool_vol * 1.02
                )
                clipped_bounds = _intersect_bounds(
                    _shape_bounds(expected_tool), _shape_bounds(before)
                )
            else:
                volume_ok = actual_volume >= 0.0 and (
                    tool_vol <= 0 or actual_volume <= tool_vol * 1.02
                )
                clipped_bounds = _shape_bounds(expected_tool)
            return {
                "localization_kind": "brep_boolean_delta",
                "localization_ok": volume_ok,
                "changed_volume_mm3": actual_volume,
                "changed_bounds_mm": clipped_bounds if volume_ok else None,
                "expected_volume_mm3": actual_volume if volume_ok else None,
                "expected_bounds_mm": clipped_bounds,
            }
        expected = None
        if expected_tool is not None:
            expected = (
                before.copy().common(expected_tool.copy())
                if mode == "cut" else expected_tool.copy().cut(before.copy())
            )
        expected_volume = float(expected.Volume) if expected is not None else None
        volume_ok = actual_volume > 1e-6
        if expected_volume is not None:
            volume_ok = volume_ok and expected_volume > 1e-6 and abs(
                actual_volume - expected_volume
            ) <= max(1e-5, expected_volume * 0.005)
        changed_bounds = None
        if volume_ok and expected is not None:
            # By set algebra B \ (B \ T) == B ∩ T (and (B ∪ T) \ B == T \ B);
            # avoid subtracting two nearly-identical coincident solids.
            changed_bounds = _shape_bounds(expected)
        elif expected is None and (len(before.Faces) + len(after.Faces) <= 120):
            try:
                actual = (
                    before.copy().cut(after.copy())
                    if mode == "cut" else after.copy().cut(before.copy())
                )
                if abs(float(actual.Volume) - actual_volume) <= max(
                    1e-5, actual_volume * 0.005
                ):
                    changed_bounds = _shape_bounds(actual)
            except Exception:  # noqa: BLE001 — volume/tool checks remain authoritative
                pass
        return {
            "localization_kind": "brep_boolean_delta",
            "localization_ok": volume_ok,
            "changed_volume_mm3": actual_volume,
            "changed_bounds_mm": changed_bounds,
            "expected_volume_mm3": expected_volume,
            "expected_bounds_mm": _shape_bounds(expected) if expected is not None else None,
        }
    except Exception as exc:  # noqa: BLE001 — audit failure must fail closed, not the export
        return {
            "localization_kind": "brep_boolean_delta",
            "localization_ok": False,
            "localization_error": str(exc)[:200],
        }


def _clean_boolean_shape(shape: Any) -> Any:
    """Unify coplanar/coaxial splitter edges left by OCCT booleans when safe."""
    try:
        cleaned = shape.removeSplitter()
        if not cleaned.isNull() and cleaned.isValid() and cleaned.Volume > 1e-6:
            if not shape.isValid() and len(cleaned.Solids) >= 1:
                return cleaned
            if (
                len(cleaned.Solids) == len(shape.Solids)
                and abs(cleaned.Volume - shape.Volume) <= max(1e-2, shape.Volume * 1e-3)
            ):
                return cleaned
    except Exception:  # noqa: BLE001
        pass
    return shape


def _build_shape(
    request: CompileRequest,
    *,
    incremental_report: dict[str, Any] | None = None,
    body_shapes_out: list[tuple[int, Part.Shape]] | None = None,
) -> tuple[Part.Shape, list[str], list[dict[str, Any]]]:
    """Compile every independent body the candidate declares.

    A single-body candidate (every feature's default ``body_index == 0``)
    compiles exactly as before this function learned about bodies at all —
    one base, one shape, returned untouched. A sheet that reads more than
    one body (``body_index`` grouping more than one base feature) gets one
    independent shape per body, laid out with a non-overlapping offset and
    combined into one ``Part.Compound`` — never fused, and never positioned
    by a guess: no read spec states two bodies' true mutual placement, so
    none is invented here (Ф2.1 of the geometry-coverage roadmap).
    """
    bases = [
        (index, feature) for index, feature in enumerate(request.candidate.features)
        if feature.kind in ("extrude", "revolve", "loft", "sweep", "brep")
    ]
    if not bases:
        raise HTTPException(422, "Exactly one base feature (extrude, revolve, loft, sweep or brep) is required")
    if request.candidate.missing_data and not request.confirm_assumptions:
        raise HTTPException(409, "Explicit confirmation of feature-tree assumptions is required")

    body_indices = sorted({feature.body_index for _index, feature in bases})
    for body_index in body_indices:
        body_bases = [(i, f) for i, f in bases if f.body_index == body_index]
        if len(body_bases) != 1:
            raise HTTPException(
                422,
                "Exactly one base feature (extrude, revolve or loft) is required "
                f"per body (body_index {body_index} has {len(body_bases)})",
            )

    built: list[tuple[Part.Shape, list[str], list[dict[str, Any]]]] = []
    cache_enabled = len(body_indices) > 1
    cache_hits: list[int] = []
    cache_misses: list[int] = []
    reused_feature_indices: list[int] = []
    rebuilt_feature_indices: list[int] = []
    operation_checkpoint_reports: list[dict[str, Any]] = []
    for body_index in body_indices:
        body_features = [
            (i, f) for i, f in enumerate(request.candidate.features)
            if f.body_index == body_index
        ]
        base_index, base = next(
            (i, f) for i, f in body_features if f.kind in ("extrude", "revolve", "loft", "sweep", "brep")
        )
        feature_indices = [index for index, _feature in body_features]
        if not cache_enabled:
            checkpoint_report: dict[str, Any] = {"body_index": body_index}
            built.append(_build_one_body(
                request, body_features, base_index, base,
                checkpoint_report=checkpoint_report,
            ))
            operation_checkpoint_reports.append(checkpoint_report)
            cache_misses.append(body_index)
            reused_feature_indices.extend(
                checkpoint_report.get("reused_feature_indices") or []
            )
            rebuilt_feature_indices.extend(
                checkpoint_report.get("rebuilt_feature_indices", feature_indices)
            )
            continue
        body_payload = {
            "body_index": body_index,
            # Global indices are part of the audit contract. If an earlier
            # body changes cardinality, this body is conservatively rebuilt
            # rather than replaying stale feature_result addresses.
            "features": [
                {"feature_index": index, "feature": feature.model_dump(mode="json")}
                for index, feature in body_features
            ],
        }
        cache_key = hashlib.sha256(json.dumps(
            body_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        cached = None
        with _body_cache_lock:
            cached = _body_cache.get(cache_key)
            if cached is not None:
                _body_cache.move_to_end(cache_key)
        if cached is not None:
            try:
                shape = Part.Shape()
                shape.importBrepFromString(cached[0])
                if (
                    shape.isNull()
                    or not shape.isValid()
                    or not shape.isClosed()
                    or shape.Volume <= 0
                    or _topology_signature(shape) != cached[3]
                ):
                    raise ValueError("cached BREP is invalid")
                built.append((shape, list(cached[1]), deepcopy(cached[2])))
                cache_hits.append(body_index)
                reused_feature_indices.extend(feature_indices)
                operation_checkpoint_reports.append({
                    "body_index": body_index,
                    "strategy": "complete_body_cache",
                    "reused_feature_indices": feature_indices,
                    "rebuilt_feature_indices": [],
                    "checkpoint_hit_stage": "complete_body",
                })
                continue
            except Exception:  # noqa: BLE001 — corrupt cache always rebuilds
                with _body_cache_lock:
                    _body_cache.pop(cache_key, None)
        checkpoint_report = {"body_index": body_index}
        result = _build_one_body(
            request, body_features, base_index, base,
            checkpoint_report=checkpoint_report,
        )
        operation_checkpoint_reports.append(checkpoint_report)
        built.append(result)
        cache_misses.append(body_index)
        reused_feature_indices.extend(
            checkpoint_report.get("reused_feature_indices") or []
        )
        rebuilt_feature_indices.extend(
            checkpoint_report.get("rebuilt_feature_indices", feature_indices)
        )
        with _body_cache_lock:
            _body_cache[cache_key] = (
                result[0].exportBrepToString(),
                list(result[1]),
                deepcopy(result[2]),
                _topology_signature(result[0]),
            )
            _body_cache.move_to_end(cache_key)
            while len(_body_cache) > _BODY_CACHE_MAX_ENTRIES:
                _body_cache.popitem(last=False)

    if incremental_report is not None:
        incremental_report.update({
            "schema": "cad-kernel-incremental/1.1",
            "strategy": (
                "independent_body_and_operation_checkpoints"
                if cache_enabled else "operation_checkpoints"
            ),
            "cache_enabled": True,
            "body_cache_enabled": cache_enabled,
            "body_count": len(body_indices),
            "cache_hit_body_indices": cache_hits,
            "cache_miss_body_indices": cache_misses,
            "reused_feature_indices": sorted(reused_feature_indices),
            "rebuilt_feature_indices": sorted(rebuilt_feature_indices),
            "full_rebuild": not reused_feature_indices,
            "operation_checkpoints": operation_checkpoint_reports,
        })

    if len(built) == 1:
        single_shape, single_warnings, single_audit = built[0]
        base_placement = bases[0][1].params.get("placement")
        if base_placement is not None:
            single_shape = single_shape.copy().transformShape(
                _placement_matrix(base_placement), True
            )
        if body_shapes_out is not None:
            body_shapes_out.append((body_indices[0], single_shape))
        return single_shape, single_warnings, single_audit

    # More than one independent body: place each so their bounding boxes do
    # not overlap (a plain layout offset, not a read position — flagged as
    # such below) and combine as a Compound, matching compile_assembly's own
    # documented reason for Part.Compound over the Part.makeCompound wrapper
    # on FreeCAD 1.1 headless.
    positioned_by_body: dict[int, Part.Shape] = {}
    warnings: list[str] = []
    operation_audit: list[dict[str, Any]] = []
    offset_y = 0.0
    margin_mm = 20.0
    unplaced = 0
    placements = {
        feature.body_index: feature.params.get("placement")
        for _index, feature in bases
    }
    boolean_bodies: set[int] = set()
    for _feature_index, feature in enumerate(request.candidate.features):
        if feature.kind != "boolean":
            continue
        target_raw = feature.params.get("target_body_index")
        target_idx = int(target_raw) if target_raw is not None else int(feature.body_index)
        boolean_bodies.add(target_idx)
        tool_raw = feature.params.get("tool_body_index")
        if tool_raw is not None:
            boolean_bodies.add(int(tool_raw))
    for body_index, (shape, body_warnings, body_audit) in zip(body_indices, built, strict=True):
        placed = shape.copy()
        placement = placements.get(body_index)
        # Первое тело — опорное: остальные размещены относительно него, и без
        # собственного размещения оно стоит в начале координат, а не
        # «раскладывается». Тела, участвующие в булевых операциях, также не
        # раскладываются искусственным сдвигом по Y.
        reference = body_index == body_indices[0] and any(
            placements.get(other) is not None for other in body_indices[1:]
        )
        if placement is not None:
            # X3: размещение тела прочитано (сварной узел, сборка, составная деталь) —
            # тело ставится туда, где его показывает лист, а не раскладочным сдвигом.
            placed = placed.transformShape(_placement_matrix(placement), True)
        elif reference or body_index in boolean_bodies:
            pass
        else:
            unplaced += 1
            placed.translate(App.Vector(0.0, offset_y, 0.0))
            offset_y += placed.BoundBox.YLength + margin_mm
        positioned_by_body[body_index] = placed
        warnings.extend(body_warnings)
        operation_audit.extend(body_audit)

    # Apply multi-body boolean operations (fuse / cut / common) in feature order.
    modified_boolean_targets: set[int] = set()
    for feature_index, feature in enumerate(request.candidate.features):
        if feature.kind != "boolean":
            continue
        op_name = str(feature.params.get("operation") or "").lower()
        if op_name not in ("fuse", "cut", "common"):
            raise HTTPException(
                422, f"boolean.operation must be 'fuse', 'cut', or 'common', got {op_name!r}"
            )
        target_idx = int(
            feature.params.get("target_body_index")
            if feature.params.get("target_body_index") is not None
            else feature.body_index
        )
        tool_idx_raw = feature.params.get("tool_body_index")
        if tool_idx_raw is None:
            raise HTTPException(422, "boolean requires tool_body_index")
        tool_idx = int(tool_idx_raw)
        if target_idx == tool_idx:
            raise HTTPException(422, "boolean target_body_index and tool_body_index must differ")
        if target_idx not in positioned_by_body or tool_idx not in positioned_by_body:
            raise HTTPException(
                422,
                f"boolean references missing body (target={target_idx}, tool={tool_idx})",
            )
        target_shape = positioned_by_body[target_idx]
        tool_shape = positioned_by_body[tool_idx]
        try:
            if op_name == "fuse":
                combined = target_shape.fuse(tool_shape)
            elif op_name == "cut":
                combined = target_shape.cut(tool_shape)
            else:
                combined = target_shape.common(tool_shape)
        except Exception as exc:
            raise HTTPException(422, f"OpenCascade rejected boolean {op_name}: {exc}") from exc
        if not combined.isNull() and combined.Volume > 1e-6 and not combined.isValid():
            combined = _clean_boolean_shape(combined)
            if not combined.isValid():
                try:
                    healed = combined.copy()
                    healed.fix(1e-4, 1e-4, 1e-4)
                    healed = _clean_boolean_shape(healed)
                    if not healed.isNull() and healed.isValid() and healed.Volume > 1e-6:
                        combined = healed
                except Exception:  # noqa: BLE001
                    pass
        if combined.isNull() or not combined.isValid() or combined.Volume <= 1e-6:
            raise HTTPException(422, f"boolean {op_name} produced empty or invalid solid")
        if op_name == "fuse":
            prev_solids = max(1, len(target_shape.Solids))
            new_solids = len(combined.Solids)
            if new_solids > prev_solids:
                warnings.append(
                    f"boolean fuse (feature {feature_index}, tool_body={tool_idx}) did not "
                    f"intersect target body — produced {new_solids} disconnected solids"
                )
        positioned_by_body[target_idx] = combined
        positioned_by_body.pop(tool_idx, None)
        modified_boolean_targets.add(target_idx)
        operation_audit.append(
            {
                "feature_index": feature_index,
                "kind": "boolean",
                **_operation_localization(
                    target_shape,
                    combined,
                    mode="add" if op_name == "fuse" else "cut",
                    expected_tool=tool_shape,
                ),
            }
        )

    for mod_idx in modified_boolean_targets:
        if mod_idx in positioned_by_body:
            positioned_by_body[mod_idx] = _clean_boolean_shape(positioned_by_body[mod_idx])

    ordered_bodies = [(idx, positioned_by_body[idx]) for idx in sorted(positioned_by_body)]
    if body_shapes_out is not None:
        body_shapes_out.extend(ordered_bodies)
    if len(ordered_bodies) == 1:
        return ordered_bodies[0][1], warnings, operation_audit

    if unplaced:
        warnings.append(
            f"Лист описывает {len(ordered_bodies)} независимых тел; расположение {unplaced} из "
            "них на чертеже не прочитано — построены раздельно, без предположения о позиции"
        )
    compound = Part.Compound([s for _idx, s in ordered_bodies])
    if compound.isNull() or not compound.isValid():
        raise HTTPException(422, "OpenCascade produced an invalid multi-body compound")
    return compound, warnings, operation_audit


def _placement_matrix(placement: Any) -> App.Matrix:
    """Жёсткое размещение тела: сдвиг position_mm и поворот angle_deg вокруг axis,
    либо локальный кадр {origin, axis, ref} (локальная Z -> axis, X -> ref)."""
    if not isinstance(placement, dict):
        raise HTTPException(422, "placement must be an object")
    if "origin" in placement and "position_mm" not in placement:
        return _feature_frame_matrix({"placement": placement})
    if "position_mm" not in placement:
        raise HTTPException(
            422, "placement must specify either 'position_mm' or 'origin'"
        )
    position = placement.get("position_mm")
    axis = placement.get("axis") or [0.0, 0.0, 1.0]
    angle = placement.get("angle_deg") or 0.0
    try:
        vector = App.Vector(*(float(v) for v in position))
        axis_vector = App.Vector(*(float(v) for v in axis))
        angle_value = float(angle)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, f"placement is malformed: {exc}") from exc
    if len(position) != 3 or len(axis) != 3 or axis_vector.Length <= 1e-9:
        raise HTTPException(422, "placement needs position_mm[3] and a non-zero axis[3]")
    return App.Placement(vector, App.Rotation(axis_vector, angle_value)).toMatrix()


_MAX_BREP_B64_CHARS = 16 * 1024 * 1024
_MAX_BREP_RAW_BYTES = 128 * 1024 * 1024


def _brep_base(feature: Feature) -> Part.Shape:
    """Import a pre-built OpenCascade B-Rep solid passed as zlib+base64."""
    b64 = feature.params.get("brep_zlib_b64")
    if not isinstance(b64, str) or not b64.strip():
        raise HTTPException(422, "brep base feature requires non-empty 'brep_zlib_b64'")
    if len(b64) > _MAX_BREP_B64_CHARS:
        raise HTTPException(422, "brep_zlib_b64 exceeds 16 MB limit")
    try:
        compressed = base64.b64decode(b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise HTTPException(422, f"Invalid base64 in brep_zlib_b64: {exc}") from exc
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(compressed, _MAX_BREP_RAW_BYTES + 1)
        if len(raw) > _MAX_BREP_RAW_BYTES or not decomp.eof:
            raise HTTPException(422, "Decompressed BREP exceeds 128 MB limit")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, f"Failed to decompress brep_zlib_b64: {exc}") from exc

    brep_ref = feature.params.get("brep_ref")
    if isinstance(brep_ref, dict) and brep_ref.get("sha256"):
        expected = str(brep_ref["sha256"]).strip().lower()
        actual = hashlib.sha256(raw).hexdigest().lower()
        if actual != expected:
            raise HTTPException(422, f"BREP sha256 mismatch: expected {expected[:12]}, got {actual[:12]}")

    try:
        shape = Part.Shape()
        shape.importBrepFromString(raw.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(422, f"Failed to import BREP solid: {exc}") from exc

    solids = list(shape.Solids)
    if len(solids) != 1:
        raise HTTPException(422, f"BREP base must contain exactly 1 solid (got {len(solids)})")
    solid = solids[0]
    if not solid.isValid() or float(solid.Volume) <= 0.0:
        raise HTTPException(422, "Imported BREP solid is invalid or has non-positive volume")
    return solid


def _build_one_body(
    request: CompileRequest,
    body_features: list[tuple[int, Feature]],
    base_index: int,
    base: Feature,
    *,
    checkpoint_report: dict[str, Any] | None = None,
) -> tuple[Part.Shape, list[str], list[dict[str, Any]]]:
    """Build ONE independent body's shape from its own features.

    ``body_features`` is every feature (base plus its own cuts/holes/edges)
    sharing ``base.body_index`` — already filtered by the caller — paired
    with its ORIGINAL index in the whole candidate's feature list, so
    ``operation_audit``/feature-result reporting stays addressed by the
    global feature index a multi-body candidate's caller already knows,
    exactly as it was before bodies existed at all. ``request`` is threaded
    through only for ``request.confirm_assumptions`` (an unknown-depth hole
    or cross-hole reads it) — never re-reads ``request.candidate.features``.
    """
    warnings: list[str] = []
    operation_audit: list[dict[str, Any]] = []
    # An extrude base is a box anchored at the origin, so cut/add features are
    # addressed from its corner. A turned base is symmetric about the axis, so
    # ITS features are addressed from the axis (x=y=0 is the centre) and bounded
    # by the material radius — the convention a flange drawing already uses when
    # it gives hole coordinates from the centre.
    axis_centred = base.kind in ("revolve", "loft")
    # A sketch-profile extrude behaves like a box for z/top-face purposes
    # (axis_centred stays False — depth runs 0..depth_mm along +Z, not from
    # wherever a turned solid happens to end) but its footprint check needs
    # the SAME radius-from-origin form revolve/loft already use: its
    # vertices are centre-relative (like every hole already is on this
    # profile), not corner-anchored at (0, 0)..(width, height).
    footprint_axis_centred = axis_centred
    # A swept body's material genuinely ends wherever its path ends (which
    # need not be z=0..depth_mm at all, unlike an extrude) — the SAME
    # "wherever the solid actually ends" z-convention revolve/loft already
    # need, kept separate from axis_centred/footprint_axis_centred because
    # a sweep's footprint approximation is corner-based (below), not the
    # simpler symmetric-about-origin one revolve/loft use.
    z_from_material_end = base.kind in ("revolve", "loft", "sweep", "brep")
    outer_radius = 0.0
    if base.kind == "revolve":
        shape = _revolve_base(base)
    elif base.kind == "loft":
        shape = _loft_base(base)
    elif base.kind == "sweep":
        shape = _sweep_base(base)
    elif base.kind == "brep":
        shape = _brep_base(base)
    if axis_centred:
        width = height = depth = max(
            shape.BoundBox.XLength, shape.BoundBox.YLength, shape.BoundBox.ZLength
        )
        outer_radius = max(shape.BoundBox.XLength, shape.BoundBox.YLength) / 2.0
    elif base.kind in ("sweep", "brep"):
        # A swept body has no fixed axis (its path can run anywhere in 3D,
        # not through the origin) — same bounding-circle-around-origin
        # approximation the sketch-profile extrude uses below; loose for a
        # path far from the origin, but still a CORRECT (if generous) upper
        # bound, and sweep params carry no natural "centre" a boss/pocket
        # coordinate could otherwise be read against.
        width = shape.BoundBox.XLength
        height = shape.BoundBox.YLength
        depth = shape.BoundBox.ZLength
        footprint_axis_centred = True
        bounds = shape.BoundBox
        outer_radius = max(
            math.hypot(bounds.XMin, bounds.YMin), math.hypot(bounds.XMin, bounds.YMax),
            math.hypot(bounds.XMax, bounds.YMin), math.hypot(bounds.XMax, bounds.YMax),
        )
    elif "sketch_profile" in base.params:
        depth = _number(base.params, "depth_mm")
        shape = _sketch_extrude_base(base, depth)
        width = shape.BoundBox.XLength
        height = shape.BoundBox.YLength
        footprint_axis_centred = True
        bounds = shape.BoundBox
        # A generous bounding CIRCLE around the profile's own (0, 0) centre
        # — not the tightest possible footprint, but the same conservative
        # approximation revolve/loft already rely on, and correct even when
        # the sketch is not symmetric about its centre (unlike a plain
        # bounding-box-length/2 radius would be).
        outer_radius = max(
            math.hypot(bounds.XMin, bounds.YMin), math.hypot(bounds.XMin, bounds.YMax),
            math.hypot(bounds.XMax, bounds.YMin), math.hypot(bounds.XMax, bounds.YMax),
        )
    else:
        width = _number(base.params, "width_mm")
        height = _number(base.params, "height_mm")
        depth = _number(base.params, "depth_mm")
        shape = Part.makeBox(width, height, depth)
        corner_radius = base.params.get("corner_radius_mm")
        if corner_radius is not None:
            radius = _number(
                base.params,
                "corner_radius_mm",
                maximum=min(width, height) / 2.0,
            )
            vertical_edges = [
                edge for edge in shape.Edges
                if edge.BoundBox.ZLength >= depth - 1e-6
                and edge.BoundBox.XLength <= 1e-6
                and edge.BoundBox.YLength <= 1e-6
            ]
            if len(vertical_edges) != 4:
                raise HTTPException(422, "Rounded extrude base has no four vertical edges")
            try:
                shape = shape.makeFillet(radius, vertical_edges)
            except Exception as exc:
                raise HTTPException(
                    422, f"OpenCascade rejected corner_radius_mm: {exc}"
                ) from exc
            if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
                raise HTTPException(422, "OpenCascade produced invalid rounded extrude base")
    operation_audit.append({
        "feature_index": base_index,
        "kind": base.kind,
        "localization_kind": "base_body",
        "localization_ok": True,
        "changed_volume_mm3": float(shape.Volume),
        "changed_bounds_mm": _shape_bounds(shape),
    })

    checkpoint_plan = _operation_checkpoint_plan(
        request, body_features, base_index
    )
    plan_by_operation = {
        (str(item["stage"]), int(item["feature_indices"][0])): item
        for item in checkpoint_plan
    }
    hit_stage: str | None = None
    hit_checkpoint_id: str | None = None
    hit_sequence = -1
    checkpoint_entries: list[dict[str, Any]] = []
    reused_indices: list[int] = []
    previous_checkpoint_face_keys: set[str] = set()
    previous_checkpoint_edge_keys: set[str] = set()

    # Longest exact prefix wins. A corrupt/unstable BREP is evicted and the
    # search continues with the preceding checkpoint instead of trusting it.
    for item in reversed(checkpoint_plan):
        cache_key = str(item["prefix_sha256"])
        with _operation_checkpoint_cache_lock:
            cached_checkpoint = _operation_checkpoint_cache.get(cache_key)
            if cached_checkpoint is not None:
                _operation_checkpoint_cache.move_to_end(cache_key)
        if cached_checkpoint is None:
            continue
        try:
            cached_shape = Part.Shape()
            cached_shape.importBrepFromString(cached_checkpoint[0])
            if (
                cached_shape.isNull()
                or not cached_shape.isValid()
                or not cached_shape.isClosed()
                or cached_shape.Volume <= 0
                or _topology_signature(cached_shape) != cached_checkpoint[3]
            ):
                raise ValueError("operation checkpoint topology mismatch")
            shape = cached_shape
            warnings = list(cached_checkpoint[1])
            operation_audit = deepcopy(cached_checkpoint[2])
            hit_stage = str(item["stage"])
            hit_checkpoint_id = str(item["checkpoint_id"])
            hit_sequence = int(item["sequence"])
            reused_indices = sorted({
                index
                for planned in checkpoint_plan
                if int(planned["sequence"]) <= hit_sequence
                for index in planned["feature_indices"]
            })
            checkpoint_entries.append({
                **item,
                **_checkpoint_topology(shape),
                "source": "cache_hit",
            })
            previous_checkpoint_face_keys = {
                _face_key(face) for face in shape.Faces
            }
            previous_checkpoint_edge_keys = {
                _edge_key(edge) for edge in shape.Edges
            }
            break
        except Exception:  # noqa: BLE001 — cache corruption must fail closed
            with _operation_checkpoint_cache_lock:
                _operation_checkpoint_cache.pop(cache_key, None)

    reused_index_set = set(reused_indices)
    last_op_per_stage: dict[str, int] = {}
    for item in checkpoint_plan:
        last_op_per_stage[str(item["stage"])] = int(item["feature_indices"][0])
    many_features = len(body_features) > 12

    def save_checkpoint(
        stage: str, feature_index: int, *, already_validated: bool = False
    ) -> None:
        nonlocal previous_checkpoint_face_keys, previous_checkpoint_edge_keys
        item = plan_by_operation.get((stage, feature_index))
        if item is None or feature_index in reused_index_set:
            return
        if (
            many_features
            and stage != "base"
            and last_op_per_stage.get(stage) != feature_index
        ):
            # On large multi-hole parts (>12 features), snapshot only at stage
            # boundaries instead of serializing 20+ full B-Rep strings per compile.
            if shape.isNull() or shape.Volume <= 0:
                raise HTTPException(
                    422, f"Operation checkpoint {stage} failed B-Rep invariants"
                )
            return
        topology = _checkpoint_topology(shape, already_validated=already_validated)
        if (
            not topology["brep_valid"]
            or not topology["manifold"]
            or topology["solid_count"] < 1
            or topology["volume_mm3"] <= 0
        ):
            raise HTTPException(
                422, f"Operation checkpoint {stage} failed B-Rep invariants"
            )
        cache_key = str(item["prefix_sha256"])
        with _operation_checkpoint_cache_lock:
            _operation_checkpoint_cache[cache_key] = (
                shape.exportBrepToString(),
                list(warnings),
                deepcopy(operation_audit),
                str(topology["topology_signature"]),
            )
            _operation_checkpoint_cache.move_to_end(cache_key)
            while (
                len(_operation_checkpoint_cache)
                > _OPERATION_CHECKPOINT_CACHE_MAX_ENTRIES
            ):
                _operation_checkpoint_cache.popitem(last=False)
        face_keys = set(topology.pop("face_keys"))
        edge_keys = set(topology.pop("edge_keys"))
        checkpoint_entries.append({
            **item,
            **topology,
            "added_face_keys": sorted(face_keys - previous_checkpoint_face_keys),
            "removed_face_keys": sorted(previous_checkpoint_face_keys - face_keys),
            "added_edge_keys": sorted(edge_keys - previous_checkpoint_edge_keys),
            "removed_edge_keys": sorted(previous_checkpoint_edge_keys - edge_keys),
            "source": "rebuilt",
        })
        previous_checkpoint_face_keys = face_keys
        previous_checkpoint_edge_keys = edge_keys

    save_checkpoint("base", base_index)

    for feature_index, feature in body_features:
        # Ф2.5: a rib is a thin reinforcing wall — fused onto the base
        # exactly like a boss (same primitives, no new geometry vocabulary,
        # per the plan's own "через уже существующие примитивы Part"), kept
        # as its own kind purely so a downstream DFM/technology-process
        # reader can tell "structural rib" from "bolt boss" without
        # re-deriving it from shape heuristics.
        if feature.kind in ("intersect", "cut_prism"):
            if feature_index in reused_index_set:
                continue
            tool = _view_prism(shape, feature)
            previous = shape
            shape = shape.common(tool) if feature.kind == "intersect" else shape.cut(tool)
            if not shape.isNull() and shape.Volume > 1e-6 and (not shape.isValid() or not shape.isClosed()):
                healed = _heal_and_check_solid(shape)
                if healed is not None:
                    shape = healed
            if shape.isNull() or shape.Volume <= 1e-6:
                raise HTTPException(422, f"{feature.kind} removed the whole body")
            if feature.kind == "cut_prism" and previous.Volume - shape.Volume <= 1e-6:
                raise HTTPException(422, "cut_prism does not reach any material")
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                **_operation_localization(previous, shape, mode="cut", expected_tool=None),
            })
            save_checkpoint("profile_operations", feature_index)
            continue
        if feature.kind not in ("boss", "pocket", "rib"):
            continue
        if feature_index in reused_index_set:
            continue
        adds_material = feature.kind in ("boss", "rib")
        if feature.params.get("placement") is not None:
            tool = _placed_tool(shape, feature, adds_material=adds_material)
            previous = shape
            shape = shape.fuse(tool) if adds_material else shape.cut(tool)
            if not shape.isNull() and shape.Volume > 1e-6 and (not shape.isValid() or not shape.isClosed()):
                healed = _heal_and_check_solid(shape)
                if healed is not None:
                    shape = healed
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                **_operation_localization(
                    previous, shape,
                    mode="add" if adds_material else "cut",
                    expected_tool=tool,
                ),
            })
            save_checkpoint("profile_operations", feature_index)
            continue
        profile = feature.params.get("profile")
        x = _coordinate(feature.params, "center_x_mm")
        y = _coordinate(feature.params, "center_y_mm")
        operation_depth = _number(feature.params, "depth_mm")
        # For an extrude box the top face is at z == depth; for a turned base it
        # is wherever the solid actually ends, and using the box convention
        # there would cut in mid-air above the part.
        top_z = shape.BoundBox.ZMax if z_from_material_end else depth
        material_depth = (
            shape.BoundBox.ZMax - shape.BoundBox.ZMin if z_from_material_end else depth
        )
        if feature.kind == "pocket" and operation_depth > material_depth + 1e-6:
            raise HTTPException(422, "Pocket depth exceeds base depth")
        z = top_z if adds_material else top_z - operation_depth
        solid_height = operation_depth if adds_material else operation_depth + 1.0
        # A flange on a turned part (a sleeve with a three-lug flange midway
        # along its axis): the boss starts at an axial STATION rather than on
        # the end face, and it is meant to reach past the turned radius. A
        # pocket at the same station is a hole through that flange.
        on_station = feature.params.get("axial_start_mm") is not None
        if on_station:
            if base.kind != "revolve":
                raise HTTPException(
                    422, f"{feature.kind} axial_start_mm needs a turned (revolve) base"
                )
            station = _coordinate(feature.params, "axial_start_mm")
            if station < -1e-6 or station + operation_depth > material_depth + 1e-6:
                raise HTTPException(
                    422, f"{feature.kind} at axial station {station:g} lies outside the part length"
                )
            z = shape.BoundBox.ZMin + station
            solid_height = operation_depth
            if not adds_material:
                # Выточка от торца: инструмент выходит за торец, иначе грань
                # инструмента совпадает с гранью тела и вырез не открывается.
                if station <= 1e-6:
                    z -= 1.0
                    solid_height += 1.0
                if station + operation_depth >= material_depth - 1e-6:
                    solid_height += 1.0
        # Рабочая плоскость (X2): элемент строится в системе грани основания.
        face_width, face_height = width, height
        plane_matrix = None
        on_plane = feature.params.get("on_plane")
        if on_plane is not None:
            if on_station:
                raise HTTPException(422, "on_plane and axial_start_mm exclude each other")
            if base.kind != "extrude":
                raise HTTPException(
                    422, f"{feature.kind} on_plane needs a prismatic (extrude) base"
                )
            if on_plane not in _WORK_PLANES:
                raise HTTPException(
                    422, f"unknown work plane {on_plane}: one of {', '.join(_WORK_PLANES)}"
                )
            face_width, face_height, plane_depth, plane_matrix = _work_plane_frame(
                str(on_plane), width, height, depth
            )
            if feature.kind == "pocket" and operation_depth > plane_depth + 1e-6:
                raise HTTPException(
                    422, f"Pocket depth exceeds the material under the {on_plane} face"
                )
            top_z = plane_depth
            z = top_z if adds_material else top_z - operation_depth
            solid_height = operation_depth if adds_material else operation_depth + 1.0
        draft_deg = feature.params.get("draft_deg")
        if draft_deg is not None:
            if (
                isinstance(draft_deg, bool) or not isinstance(draft_deg, (int, float))
                or not 0 < float(draft_deg) < 45
            ):
                raise HTTPException(422, "draft_deg must be a finite number in (0, 45)")
        if profile == "circle":
            diameter = _number(feature.params, "diameter_mm", maximum=min(width, height) * 2)
            radius = diameter / 2
            if not on_station:
                _check_footprint(
                    feature.kind, x, y, radius,
                    axis_centred=footprint_axis_centred and plane_matrix is None,
                    outer_radius=outer_radius,
                    width=face_width, height=face_height,
                )
            if draft_deg is None:
                tool = Part.makeCylinder(radius, solid_height, App.Vector(x, y, z))
                inner = feature.params.get("inner_diameter_mm")
                if inner is not None:
                    # Кольцевая выточка на торце (колесо part_06: между Ø16 и Ø38
                    # на 2 мм) — кольцо на станции, только у тела вращения.
                    if not on_station or adds_material:
                        raise HTTPException(
                            422, "inner_diameter_mm is only for a pocket at an axial station"
                        )
                    inner_radius = _number(feature.params, "inner_diameter_mm") / 2
                    if inner_radius >= radius:
                        raise HTTPException(422, "inner_diameter_mm must be below diameter_mm")
                    tool = tool.cut(
                        Part.makeCylinder(
                            inner_radius, solid_height + 2.0, App.Vector(x, y, z - 1.0)
                        )
                    )
            else:
                # A mold-release taper: a boss narrows toward its tip (the
                # wide base is at z, the local-frame bottom); a pocket's
                # cutting tool narrows toward the true bottom of the hole
                # (radius is read at the entrance face, the local top) —
                # both are "wider at the open/base end, narrower going
                # into/away from the material", the standard draft
                # convention, built as a single cone rather than a
                # cylinder + OCC's own (fussier) DraftAngle API.
                tan_draft = math.tan(math.radians(float(draft_deg)))
                if adds_material:
                    base_radius, tip_radius = radius, radius - solid_height * tan_draft
                else:
                    base_radius = radius - operation_depth * tan_draft
                    tip_radius = radius + (solid_height - operation_depth) * tan_draft
                if min(base_radius, tip_radius) <= 0.1:
                    raise HTTPException(
                        422,
                        f"draft_deg {draft_deg:g}° over this depth closes the "
                        f"{feature.kind} off",
                    )
                tool = Part.makeCone(base_radius, tip_radius, solid_height, App.Vector(x, y, z))
        elif profile == "rectangle":
            profile_width = _number(feature.params, "width_mm", maximum=face_width)
            profile_height = _number(feature.params, "height_mm", maximum=face_height)
            x0 = x - profile_width / 2
            y0 = y - profile_height / 2
            if not on_station and (x0 < -1e-6 or y0 < -1e-6 or x0 + profile_width > face_width + 1e-6 or y0 + profile_height > face_height + 1e-6):
                raise HTTPException(422, f"{feature.kind} lies outside the base footprint")
            tool = Part.makeBox(profile_width, profile_height, solid_height, App.Vector(x0, y0, z))
        elif profile == "sketch":
            # Ф2.3: any footprint a circle/rectangle cannot express — a
            # rotated slot chief among them. Built first (its own local
            # frame, then translated to x, y, z — same as the cylinder/box
            # cases above), footprint checked on the RESULT, since an
            # arbitrary polygon has no single (x, y, radius) to pre-check.
            tool = _sketch_tool(feature, x, y, z, solid_height)
            bounds = tool.BoundBox
            if footprint_axis_centred:
                within = all(
                    math.hypot(px, py) <= outer_radius + 1e-6
                    for px, py in (
                        (bounds.XMin, bounds.YMin), (bounds.XMin, bounds.YMax),
                        (bounds.XMax, bounds.YMin), (bounds.XMax, bounds.YMax),
                    )
                )
            else:
                within = (
                    bounds.XMin >= -1e-6 and bounds.YMin >= -1e-6
                    and bounds.XMax <= face_width + 1e-6 and bounds.YMax <= face_height + 1e-6
                )
            if not within and not on_station:
                raise HTTPException(422, f"{feature.kind} lies outside the base footprint")
        else:
            raise HTTPException(422, f"Unsupported {feature.kind} profile")
        if on_station and adds_material:
            # Only the ring outside the turned body is added: a solid flange
            # footprint would fill the bore it sits over (probe 2026-09-16:
            # 157 mm³ of material inside a Ø11 bore).
            filled = _revolve_solid(
                _revolve_points(base.params.get("profile_points"), "revolve profile_points"),
                "revolve profile",
            )
            tool = tool.cut(filled)
            if tool.isNull() or tool.Volume <= 1e-6:
                raise HTTPException(
                    422, f"{feature.kind} at axial station lies entirely inside the turned body"
                )
        if plane_matrix is not None:
            tool = tool.transformShape(plane_matrix, True)
        previous = shape
        shape = shape.fuse(tool) if adds_material else shape.cut(tool)
        operation_audit.append({
            "feature_index": feature_index,
            "kind": feature.kind,
            **_operation_localization(
                previous, shape,
                mode="add" if adds_material else "cut",
                expected_tool=tool,
            ),
        })
        save_checkpoint("profile_operations", feature_index)

    for feature_index, feature in body_features:
        if feature.kind not in ("groove", "keyway"):
            continue
        if feature_index in reused_index_set:
            continue
        tool = (
            _groove_tool(shape, feature)
            if feature.kind == "groove"
            else _keyway_tool(shape, feature)
        )
        position = feature.params.get("axial_position_mm", feature.params.get("axial_start_mm"))
        previous = shape
        shape = _cut_feature(shape, tool, f"{feature.kind} @ {position}", warnings)
        operation_audit.append({
            "feature_index": feature_index,
            "kind": feature.kind,
            **_operation_localization(previous, shape, mode="cut", expected_tool=tool),
        })
        save_checkpoint("turned_cuts", feature_index, already_validated=True)

    if axis_centred:
        bounds = shape.BoundBox
        width = height = depth = max(
            width, bounds.XLength, bounds.YLength, bounds.ZLength
        )
        outer_radius = max(
            outer_radius, max(bounds.XLength, bounds.YLength) / 2.0
        )
    elif footprint_axis_centred:
        bounds = shape.BoundBox
        width = max(width, bounds.XLength)
        height = max(height, bounds.YLength)
        depth = max(depth, bounds.ZLength)
        outer_radius = max(
            outer_radius,
            math.hypot(bounds.XMin, bounds.YMin), math.hypot(bounds.XMin, bounds.YMax),
            math.hypot(bounds.XMax, bounds.YMin), math.hypot(bounds.XMax, bounds.YMax),
        )

    hole_features = [
        (feature_index, feature)
        for feature_index, feature in body_features
        if feature.kind == "hole"
    ]
    # Boolean cuts are set operations, so independent holes have no semantic
    # order. OpenCascade is nevertheless order-sensitive on the reference
    # spindle; applying narrow radial cuts first produces the valid common
    # result where the reader's large-to-small order does not.
    hole_features.sort(key=lambda item: (
        0 if item[1].params.get("axis") == "radial" else 1,
        float(item[1].params.get("diameter_mm") or 0.0),
        item[0],
    ))
    for feature_index, feature in hole_features:
        if feature_index in reused_index_set:
            continue
        if feature.params.get("placement") is not None:
            tool = _placed_tool(shape, feature, adds_material=False)
            previous = shape
            shape = _cut_feature(shape, tool, f"placed hole #{feature_index}", warnings)
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                **_operation_localization(previous, shape, mode="cut", expected_tool=tool),
            })
            save_checkpoint("holes", feature_index, already_validated=True)
            continue
        diameter = _number(feature.params, "diameter_mm", maximum=min(width, height) * 2)
        x = _coordinate(feature.params, "center_x_mm")
        y = _coordinate(feature.params, "center_y_mm")
        radius = diameter / 2
        _check_footprint(
            "Hole", x, y, radius,
            axis_centred=footprint_axis_centred, outer_radius=outer_radius,
            width=width, height=height,
        )
        through = feature.params.get("through")
        # A cross-drilling runs ACROSS the axis, not along it — the oil ways and
        # dowel holes on every shaft drawing. Same feature, different direction,
        # so it is a parameter rather than a second kind.
        if (feature.params.get("axis") or "z") == "radial":
            cutter = _radial_hole_tool(shape, feature, radius, through, warnings, request)
            previous = shape
            warning_count = len(warnings)
            shape = _cut_feature(
                shape,
                cutter,
                f"cross hole Ø{diameter:g} @ {feature.params.get('axial_position_mm')}",
                warnings,
            )
            audit = {
                "feature_index": feature_index,
                "kind": feature.kind,
                **_operation_localization(previous, shape, mode="cut", expected_tool=cutter),
            }
            if len(warnings) > warning_count:
                audit["operation_warning"] = warnings[-1]
            operation_audit.append(audit)
            save_checkpoint("holes", feature_index, already_validated=True)
            continue
        if feature.params.get("axis") == "inclined":
            raw_inclination = feature.params.get("inclination_deg")
            if (
                isinstance(raw_inclination, bool)
                or not isinstance(raw_inclination, (int, float))
                or not 0 < float(raw_inclination) < 90
            ):
                raise HTTPException(422, "Inclined hole requires inclination_deg in (0, 90)")
            direction_mode = feature.params.get("radial_direction")
            if direction_mode not in {"outward", "inward"}:
                raise HTTPException(422, "Inclined hole requires radial_direction")
            radial_length = math.hypot(x, y)
            if radial_length <= 1e-9:
                raise HTTPException(422, "Inclined hole entry cannot lie on the axis")
            radial_sign = 1.0 if direction_mode == "outward" else -1.0
            inclination_rad = math.radians(float(raw_inclination))
            axial_sign = 1.0 if feature.params.get("from_face") == "zmin" else -1.0
            direction = App.Vector(
                radial_sign * x / radial_length * math.sin(inclination_rad),
                radial_sign * y / radial_length * math.sin(inclination_rad),
                axial_sign * math.cos(inclination_rad),
            )
            face_z = (
                _bottom_z_at(shape, x, y)
                if axial_sign > 0
                else _top_z_at(shape, x, y)
            )
            raw_entry_offset = feature.params.get("entry_offset_mm", 0.0)
            if (
                isinstance(raw_entry_offset, bool)
                or not isinstance(raw_entry_offset, (int, float))
                or float(raw_entry_offset) < 0
            ):
                raise HTTPException(422, "Hole entry_offset_mm must be non-negative")
            origin = App.Vector(
                x, y, face_z + axial_sign * float(raw_entry_offset)
            )
            if through is True:
                tool_length = max(
                    shape.BoundBox.XLength,
                    shape.BoundBox.YLength,
                    shape.BoundBox.ZLength,
                ) * 3.0
            elif through is False:
                tool_length = _number(feature.params, "depth_mm")
            else:
                raise HTTPException(409, "Unknown inclined-hole depth requires explicit confirmation")
            cutter = Part.makeCylinder(
                radius,
                tool_length + 1.0,
                App.Vector(
                    origin.x - direction.x,
                    origin.y - direction.y,
                    origin.z - direction.z,
                ),
                direction,
            )
            previous = shape
            shape = _cut_feature(shape, cutter, f"inclined hole Ø{diameter:g}", warnings)
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                **_operation_localization(previous, shape, mode="cut", expected_tool=cutter),
            })
            save_checkpoint("holes", feature_index, already_validated=True)
            continue
        if through is True:
            cutter = Part.makeCylinder(
                radius,
                shape.BoundBox.ZMax - shape.BoundBox.ZMin + 2.0,
                App.Vector(x, y, shape.BoundBox.ZMin - 1.0),
            )
        elif through is False:
            # Which face the hole is drilled from. A bore that starts at the
            # right-hand face was previously impossible to state, so it came out
            # of the wrong end of the part with every dimension still correct.
            from_face = feature.params.get("from_face") or "zmax"
            raw_entry_offset = feature.params.get("entry_offset_mm", 0.0)
            if (
                isinstance(raw_entry_offset, bool)
                or not isinstance(raw_entry_offset, (int, float))
                or not math.isfinite(float(raw_entry_offset))
                or float(raw_entry_offset) < 0
            ):
                raise HTTPException(422, "Hole entry_offset_mm must be non-negative")
            entry_offset = float(raw_entry_offset)
            if from_face == "zmin":
                bottom_z = _bottom_z_at(shape, x, y)
                available_depth = shape.BoundBox.ZMax - bottom_z
                hole_depth = _number(feature.params, "depth_mm", maximum=available_depth)
                total_cut_depth = entry_offset + hole_depth
                if total_cut_depth >= available_depth - 1e-6:
                    raise HTTPException(
                        422, "Blind hole depth must be smaller than local material depth"
                    )
                cutter = Part.makeCylinder(
                    radius, total_cut_depth + 1.0, App.Vector(x, y, bottom_z - 1.0)
                )
            else:
                top_z = _top_z_at(shape, x, y)
                available_depth = top_z - shape.BoundBox.ZMin
                hole_depth = _number(feature.params, "depth_mm", maximum=available_depth)
                total_cut_depth = entry_offset + hole_depth
                if total_cut_depth >= available_depth - 1e-6:
                    raise HTTPException(422, "Blind hole depth must be smaller than local material depth")
                cutter = Part.makeCylinder(
                    radius,
                    total_cut_depth + 1.0,
                    App.Vector(x, y, top_z - total_cut_depth),
                )
        else:
            if not request.confirm_assumptions:
                raise HTTPException(409, "Unknown hole depth requires explicit confirmation")
            warnings.append(f"Hole {diameter:g}mm compiled as through because depth is unknown")
            cutter = Part.makeCylinder(
                radius,
                shape.BoundBox.ZMax - shape.BoundBox.ZMin + 2.0,
                App.Vector(x, y, shape.BoundBox.ZMin - 1.0),
            )
        previous = shape
        warning_count = len(warnings)
        shape = _cut_feature(shape, cutter, f"hole Ø{diameter:g}", warnings)
        audit = {
            "feature_index": feature_index,
            "kind": feature.kind,
            **_operation_localization(previous, shape, mode="cut", expected_tool=cutter),
        }
        if len(warnings) > warning_count:
            audit["operation_warning"] = warnings[-1]
        operation_audit.append(audit)
        save_checkpoint("holes", feature_index, already_validated=True)

    # Edge operations come AFTER every cut: a chamfer belongs to the edge that
    # exists once the part is fully cut, and asking for one before the hole is
    # drilled means the mouth of that hole can never be chamfered. It also fails
    # loudly rather than silently landing on some other edge.
    for feature_index, feature in body_features:
        if feature.kind not in ("fillet", "chamfer"):
            continue
        if feature_index in reused_index_set:
            continue
        # An edge the selector cannot find is the same class of problem as one
        # OpenCascade refuses to cut, and it gets the same answer: the feature
        # is not built and says so. Raising here cost the WHOLE part for a 1 mm
        # chamfer whose diameter the reader got wrong — measured on a real
        # sheet, where the rest of the reading was fine.
        try:
            raw_edge_key = feature.params.get("edge_key")
            if isinstance(raw_edge_key, str) and raw_edge_key:
                if not any(_edge_key(edge) == raw_edge_key for edge in shape.Edges):
                    shape = _clean_boolean_shape(shape)
            edges = _resolve_edges(shape, feature.params)
        except HTTPException as exc:
            warnings.append(f"{feature.kind} not built: {exc.detail}")
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                "localization_kind": "edge_delta",
                "localization_ok": False,
                "localization_error": str(exc.detail)[:200],
                "operation_warning": warnings[-1],
            })
            save_checkpoint("edge_operations", feature_index, already_validated=True)
            continue
        size = _number(feature.params, "size_mm", maximum=max(width, height, depth))
        previous = shape
        candidate = None
        last_edge_exc: Exception | None = None
        try:
            candidate = (
                shape.makeFillet(size, edges)
                if feature.kind == "fillet"
                else shape.makeChamfer(size, edges)
            )
        except Exception as exc:
            last_edge_exc = exc
            if len(edges) > 1:
                # Fallback: apply sequentially by re-resolving remaining edges on `cur`.
                cur = shape
                applied_any = False
                for _step in range(len(edges)):
                    try:
                        rem_edges = _resolve_edges(cur, feature.params)
                    except HTTPException:
                        break
                    step_ok = False
                    for single_edge in rem_edges:
                        try:
                            nxt = (
                                cur.makeFillet(size, [single_edge])
                                if feature.kind == "fillet"
                                else cur.makeChamfer(size, [single_edge])
                            )
                            healed_nxt = _heal_and_check_solid(nxt)
                            if healed_nxt is not None:
                                cur = healed_nxt
                                applied_any = True
                                step_ok = True
                                break
                        except Exception:  # noqa: BLE001
                            continue
                    if not step_ok:
                        break
                if applied_any:
                    candidate = cur
                    last_edge_exc = None
        if candidate is None:
            warnings.append(
                f"{feature.kind} not built: OpenCascade rejected it ({str(last_edge_exc)[:120]})"
            )
            operation_audit.append({
                "feature_index": feature_index, "kind": feature.kind,
                "localization_kind": "edge_delta", "localization_ok": False,
                "localization_error": str(last_edge_exc)[:200],
                "operation_warning": warnings[-1],
            })
            save_checkpoint("edge_operations", feature_index, already_validated=True)
            continue
        healed_candidate = _heal_and_check_solid(candidate)
        if healed_candidate is None:
            shape = previous
            warnings.append(
                f"{feature.kind} not built: OpenCascade returned invalid geometry "
                f"for size {size:g} mm"
            )
            operation_audit.append({
                "feature_index": feature_index, "kind": feature.kind,
                "localization_kind": "edge_delta", "localization_ok": False,
                "localization_error": "OpenCascade returned invalid geometry",
                "operation_warning": warnings[-1],
            })
            save_checkpoint("edge_operations", feature_index, already_validated=True)
            continue
        shape = healed_candidate
        operation_audit.append({
            "feature_index": feature_index,
            "kind": feature.kind,
            **{
                **_operation_localization(previous, shape, mode="cut"),
                "localization_kind": "edge_delta",
            },
        })
        save_checkpoint("edge_operations", feature_index, already_validated=True)

    # D3: shell hollows the finished solid (after all add/cut operations).
    shells = [(i, f) for i, f in body_features if f.kind == "shell"]
    if len(shells) > 1:
        raise HTTPException(422, "At most one shell feature is supported")
    for feature_index, feature in shells:
        if feature_index in reused_index_set:
            continue
        previous = shape
        shape = _apply_shell(shape, feature)
        operation_audit.append({
            "feature_index": feature_index,
            "kind": feature.kind,
            **_operation_localization(previous, shape, mode="cut"),
        })
        save_checkpoint("shell", feature_index)

    # Clean and heal before cosmetic thread annotations so B-Rep checkpoints
    # never fail spuriously on non-geometric annotation steps.
    healed_pre_ann = _heal_and_check_solid(shape)
    if healed_pre_ann is not None:
        shape = healed_pre_ann

    for feature_index, feature in body_features:
        if feature.kind == "thread":
            if feature_index in reused_index_set:
                continue
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                "localization_kind": "cosmetic_annotation",
                "localization_ok": True,
                "changed_volume_mm3": 0.0,
                "changed_bounds_mm": None,
            })
            save_checkpoint("annotations", feature_index, already_validated=True)
        elif feature.kind == "brep_step":
            if feature_index in reused_index_set:
                continue
            raw_delta = feature.params.get("volume_delta_mm3")
            delta_vol = float(raw_delta) if isinstance(raw_delta, (int, float)) else 0.0
            operation_audit.append({
                "feature_index": feature_index,
                "kind": feature.kind,
                "localization_kind": "brep_step_trace",
                "localization_ok": True,
                "changed_volume_mm3": delta_vol,
                "changed_bounds_mm": None,
            })
            save_checkpoint("annotations", feature_index, already_validated=True)

    shape = _clean_boolean_shape(shape)
    if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
        healed_final = _heal_and_check_solid(shape)
        if healed_final is not None:
            shape = healed_final
    if shape.isNull() or not shape.isValid() or shape.Volume <= 0:
        raise HTTPException(422, "OpenCascade produced an invalid or empty solid")
    if checkpoint_report is not None:
        all_indices = sorted(index for index, _feature in body_features)
        checkpoint_report.update({
            "schema": "cad-kernel-operation-checkpoints/1.0",
            "strategy": "longest_exact_operation_prefix",
            "execution_stage_order": list(_EXECUTION_STAGE_ORDER),
            "checkpoint_hit_stage": hit_stage,
            "checkpoint_hit_id": hit_checkpoint_id,
            "reused_feature_indices": reused_indices,
            "rebuilt_feature_indices": sorted(
                index for index in all_indices if index not in set(reused_indices)
            ),
            "checkpoints": checkpoint_entries,
        })
    return shape, warnings, operation_audit


def _cosmetic_threads(request: CompileRequest) -> list[dict[str, Any]]:
    """D3: threads are cosmetic per ЕСКД (ГОСТ 2.311 draws them conventionally;
    modeling helical geometry adds nothing downstream). Validated and carried
    into the report so the drawing/technology layers can consume them."""
    threads: list[dict[str, Any]] = []
    for feature in request.candidate.features:
        if feature.kind != "thread":
            continue
        spec = feature.params.get("spec")
        if not isinstance(spec, str) or not (2 <= len(spec) <= 40):
            raise HTTPException(422, "thread requires a 'spec' designation (e.g. М12x1.75)")
        diameter = _number(feature.params, "diameter_mm", maximum=10_000)
        entry: dict[str, Any] = {"spec": spec, "diameter_mm": diameter}
        pitch = feature.params.get("pitch_mm")
        if pitch is not None:
            entry["pitch_mm"] = _number(feature.params, "pitch_mm", maximum=100)
        axial_start = feature.params.get("axial_start_mm")
        if axial_start is not None:
            start = _coordinate(feature.params, "axial_start_mm")
            if start < 0:
                raise HTTPException(
                    422, "Feature parameter 'axial_start_mm' is outside supported bounds"
                )
            entry["axial_start_mm"] = start
        length = feature.params.get("length_mm")
        if length is not None:
            entry["length_mm"] = _number(
                feature.params, "length_mm", maximum=100_000
            )
        for coordinate in ("center_x_mm", "center_y_mm"):
            if coordinate in feature.params:
                entry[coordinate] = _coordinate(feature.params, coordinate)
        if feature.params.get("from_face") in {"zmin", "zmax"}:
            entry["from_face"] = feature.params["from_face"]
        if feature.params.get("entry_offset_mm") is not None:
            raw_offset = feature.params["entry_offset_mm"]
            if (
                isinstance(raw_offset, bool)
                or not isinstance(raw_offset, (int, float))
                or not math.isfinite(float(raw_offset))
                or float(raw_offset) < 0
                or float(raw_offset) > 100_000
            ):
                raise HTTPException(422, "thread entry_offset_mm is outside supported bounds")
            entry["entry_offset_mm"] = float(raw_offset)
        entry["internal"] = bool(feature.params.get("internal"))
        threads.append(entry)
    return threads


class InterferenceComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=160)
    # Primitive occupancy solid in the component's local frame (origin at its
    # own corner/base): box(width/height/depth) or cylinder(diameter/height,
    # axis +Z from the origin).
    shape: dict[str, Any]
    # translate [x, y, z] mm + rotation about Z (deg) into assembly space.
    transform: dict[str, Any] = Field(default_factory=dict)


class InterferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    components: list[InterferenceComponent] = Field(min_length=2, max_length=50)
    # Below this common volume a touch is contact, not interference.
    tolerance_mm3: float = Field(default=1e-3, gt=0)


class AssemblyCompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=300)
    components: list[InterferenceComponent] = Field(min_length=1, max_length=50)
    metadata: dict[str, str | int | float | bool | None] = Field(default_factory=dict)


def _reopen_step_report(step_path: Path, expected_solids: int) -> dict[str, Any]:
    """Reopen STEP in an isolated FreeCAD process so importer crashes fail closed."""
    script = """
import json
import sys
import FreeCAD as App
import Import
import Part

Import.open(sys.argv[1])
document = App.ActiveDocument
# FreeCAD exposes both the imported leaf features and an App::Part aggregate
# whose Shape repeats those same solids.  Count the leaf B-Reps only; including
# the aggregate would double every topology and invalidate a sound STEP.
shapes = [
    obj.Shape for obj in document.Objects
    if obj.TypeId == "Part::Feature" and hasattr(obj, "Shape") and not obj.Shape.isNull()
]
compound = Part.Compound(shapes)
print(json.dumps({
    "brep_valid": bool(not compound.isNull() and compound.isValid()),
    "solid_count": len(compound.Solids),
    "shell_count": len(compound.Shells),
    "face_count": len(compound.Faces),
    "edge_count": len(compound.Edges),
    "vertex_count": len(compound.Vertexes),
    "volume_mm3": float(compound.Volume),
    "surface_area_mm2": float(compound.Area),
}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(step_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        return {
            "valid": False,
            "expected_solid_count": expected_solids,
            "error": (completed.stderr or "STEP importer crashed")[-500:],
        }
    try:
        report = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return {
            "valid": False,
            "expected_solid_count": expected_solids,
            "error": "STEP importer returned no structured report",
        }
    report["expected_solid_count"] = expected_solids
    report["valid"] = bool(
        report.get("brep_valid")
        and report.get("solid_count") == expected_solids
    )
    return report


def _canonicalize_step_file(step_path: Path, artifact_name: str) -> bytes:
    """Remove process metadata and equivalent signed-zero serialization drift."""
    if not step_path.exists() or step_path.stat().st_size == 0:
        raise HTTPException(500, f"{artifact_name} STEP export is empty")
    try:
        step_bytes = canonicalize_step_bytes(step_path.read_bytes())
    except ValueError as exc:
        raise HTTPException(500, f"{artifact_name} {exc}") from exc
    step_path.write_bytes(step_bytes)
    return step_bytes


def _component_solid(component: InterferenceComponent) -> Part.Shape:
    shape = component.shape if isinstance(component.shape, dict) else {}
    kind = shape.get("kind")
    if kind == "box":
        solid = Part.makeBox(
            _number(shape, "width_mm"), _number(shape, "height_mm"), _number(shape, "depth_mm")
        )
    elif kind == "cylinder":
        solid = Part.makeCylinder(_number(shape, "diameter_mm") / 2, _number(shape, "height_mm"))
    else:
        raise HTTPException(422, f"Component {component.key!r}: shape.kind must be box or cylinder")
    transform = component.transform or {}
    rotate = transform.get("rotate_z_deg", 0)
    if isinstance(rotate, bool) or not isinstance(rotate, (int, float)) or not math.isfinite(float(rotate)):
        raise HTTPException(422, f"Component {component.key!r}: rotate_z_deg must be a finite number")
    if abs(float(rotate)) > 1e-9:
        solid.rotate(App.Vector(0, 0, 0), App.Vector(0, 0, 1), float(rotate))
    translate = transform.get("translate", [0, 0, 0])
    if (
        not isinstance(translate, list) or len(translate) != 3
        or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in translate)
    ):
        raise HTTPException(422, f"Component {component.key!r}: translate must be [x, y, z]")
    solid.translate(App.Vector(*(float(v) for v in translate)))
    return solid


@app.post("/interference")
def check_interference(request: InterferenceRequest) -> dict[str, Any]:
    """E5: EXACT B-Rep interference — pairwise boolean common() volume between
    positioned component solids, not an axis-aligned bounding-box guess. A
    rotated part that clears its neighbour no longer reads as a collision, and
    a genuine overlap reports how much material intersects."""
    solids = [(component.key, _component_solid(component)) for component in request.components]
    if len({key for key, _ in solids}) != len(solids):
        raise HTTPException(422, "Component keys must be unique")
    collisions: list[dict[str, Any]] = []
    for index, (first_key, first) in enumerate(solids):
        for second_key, second in solids[index + 1:]:
            # cheap reject before the boolean op
            if not first.BoundBox.intersect(second.BoundBox):
                continue
            try:
                common = first.common(second)
                volume = float(common.Volume)
            except Exception as exc:
                raise HTTPException(422, f"OpenCascade rejected {first_key}∩{second_key}: {exc}") from exc
            if volume > request.tolerance_mm3:
                collisions.append(
                    {"first": first_key, "second": second_key, "volume_mm3": volume}
                )
    return {"collisions": collisions, "checked_pairs": len(solids) * (len(solids) - 1) // 2}


@app.post("/assembly/compile")
def compile_assembly(request: AssemblyCompileRequest) -> Response:
    """Export positioned component solids as one multi-solid STEP and reopen it.

    Components remain distinct solids: an assembly is not fused into a part.
    The report maps every instance to its pre-export topology and records the
    independently reopened STEP topology used by the release gate.
    """
    positioned = [
        (component.key, _component_solid(component))
        for component in request.components
    ]
    if len({key for key, _shape in positioned}) != len(positioned):
        raise HTTPException(422, "Component keys must be unique")
    invalid = [
        key for key, shape in positioned
        if shape.isNull() or not shape.isValid() or len(shape.Solids) != 1
    ]
    if invalid:
        raise HTTPException(422, "Invalid component solids: " + ", ".join(invalid))
    # FreeCAD 1.1's Part.makeCompound wrapper exits the interpreter for a
    # multi-shape input in the headless build used here.  The Compound
    # constructor reaches the same OpenCascade topology without that wrapper
    # crash and preserves the component solids as separate assembly members.
    compound = Part.Compound([shape for _key, shape in positioned])
    if compound.isNull() or not compound.isValid():
        raise HTTPException(422, "OpenCascade produced an invalid assembly compound")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        step_path = root / "assembly.step"
        report_path = root / "assembly-report.json"
        compound.exportStep(str(step_path))
        _canonicalize_step_file(step_path, "Assembly")
        reopen_report = _reopen_step_report(step_path, len(positioned))
        report = {
            "kernel": "FreeCAD/OpenCascade",
            "name": request.name,
            "metadata": request.metadata,
            "assembly": _brep_report(compound, request.metadata, []),
            "components": [
                {
                    "instance_key": key,
                    **_brep_report(shape, {}, []),
                    "edges": _edge_descriptors(shape),
                }
                for key, shape in positioned
            ],
            "reopen": {
                **reopen_report,
                "step_sha256": hashlib.sha256(step_path.read_bytes()).hexdigest(),
            },
        }
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(step_path, step_path.name)
            archive.write(report_path, report_path.name)
        return Response(payload.getvalue(), media_type="application/zip")


# --- Assembly constraint solving (Ф4.2 Level B) ------------------------------
#
# FreeCAD 1.1 ships a native Assembly workbench (AssemblyApp.so, OndselSolver)
# -- a real geometric constraint solver, not the rank-counting DOF estimate
# analyze_assembly_dof already does. Confirmed usable headless: import Assembly
# raises no Gui error once /usr/share/freecad/Ext (FreeCAD's own PySide shim,
# needed transitively by JointObject.py) and .../Mod/Assembly are on sys.path.
#
# Joints are set up "detached" from geometry (Reference*=[obj, ["",""]] +
# Detach*=True + an explicit Placement*) rather than by referencing a real
# face/edge -- this project's components are simplified primitive placeholders
# at the assembly level already (see InterferenceComponent above), and a
# detached joint coordinate system needs no face-topology matching across
# components to work correctly.

_ASSEMBLY_MODULE_PATHS = ("/usr/share/freecad/Ext", "/usr/share/freecad/Mod/Assembly")

# Index into JointObject.JointTypes. RackPinion/Screw/Gears/Belt (indices
# 9-12) need extra mechanism parameters (ratio, pitch) not modeled here --
# unsupported by construction (not in this Literal), never silently ignored.
_JOINT_TYPE_INDEX = {
    "fixed": 0,
    "revolute": 1,
    "cylindrical": 2,
    "slider": 3,
    "ball": 4,
    "distance": 5,
    "parallel": 6,
    "perpendicular": 7,
    "angle": 8,
}

# asm.solve(...)'s own documented return codes.
_SOLVE_STATUS_REASONS = {
    0: "solved",
    -1: "solver_error",
    -2: "redundant_constraints",
    -3: "conflicting_constraints",
    -4: "over_constrained",
    -5: "malformed_constraints",
    -6: "no_fixed_parts",
}


def _ensure_assembly_module_importable() -> None:
    for path in _ASSEMBLY_MODULE_PATHS:
        if path not in sys.path:
            sys.path.insert(0, path)


class AssemblyJointFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=160)
    position_mm: list[float] = Field(min_length=3, max_length=3)
    axis: list[float] = Field(default=[0.0, 0.0, 1.0], min_length=3, max_length=3)
    angle_deg: float = 0.0


class AssemblyJoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "fixed", "revolute", "cylindrical", "slider", "ball",
        "distance", "parallel", "perpendicular", "angle",
    ]
    first: AssemblyJointFrame
    second: AssemblyJointFrame


class AssemblySolveComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=160)
    position_mm: list[float] = Field(default=[0.0, 0.0, 0.0], min_length=3, max_length=3)
    axis: list[float] = Field(default=[0.0, 0.0, 1.0], min_length=3, max_length=3)
    angle_deg: float = 0.0
    grounded: bool = False


class AssemblySolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    components: list[AssemblySolveComponent] = Field(min_length=1, max_length=50)
    joints: list[AssemblyJoint] = Field(default_factory=list, max_length=200)


def _solve_frame_placement(frame: AssemblyJointFrame | AssemblySolveComponent) -> Any:
    for value in (*frame.position_mm, *frame.axis, frame.angle_deg):
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise HTTPException(422, f"Component {frame.key!r}: position/axis/angle must be finite numbers")
    if all(abs(component) < 1e-12 for component in frame.axis):
        raise HTTPException(422, f"Component {frame.key!r}: axis must be non-zero")
    return App.Placement(
        App.Vector(*frame.position_mm),
        App.Rotation(App.Vector(*frame.axis), frame.angle_deg),
    )


@app.post("/assembly/solve")
def solve_assembly(request: AssemblySolveRequest) -> dict[str, Any]:
    """Solve component placements from declared joints via the real solver.

    Components carry an initial-guess placement (position_mm/axis/angle_deg);
    at least one must be grounded=True or the solver reports no_fixed_parts.
    Joint frames are independent explicit placements per side (Detach mode),
    not references to component geometry -- see module note above.
    """
    keys = [component.key for component in request.components]
    if len(set(keys)) != len(keys):
        raise HTTPException(422, "Component keys must be unique")
    key_set = set(keys)
    for joint in request.joints:
        for side in (joint.first, joint.second):
            if side.key not in key_set:
                raise HTTPException(422, f"Joint references unknown component key {side.key!r}")

    _ensure_assembly_module_importable()
    import JointObject
    import UtilsAssembly

    doc = App.newDocument("assembly_solve")
    try:
        asm = doc.addObject("Assembly::AssemblyObject", "Assembly")
        objects: dict[str, Any] = {}
        for index, component in enumerate(request.components):
            obj = doc.addObject("Part::Feature", f"Component{index}")
            obj.Shape = Part.makeBox(1, 1, 1)  # geometry is irrelevant in Detach mode
            obj.Placement = _solve_frame_placement(component)
            asm.addObject(obj)
            objects[component.key] = obj

        joint_group = UtilsAssembly.getJointGroup(asm)
        for component in request.components:
            if component.grounded:
                ground = joint_group.newObject("App::FeaturePython", "GroundedJoint")
                JointObject.GroundedJoint(ground, objects[component.key])

        for index, joint in enumerate(request.joints):
            joint_obj = joint_group.newObject("App::FeaturePython", f"Joint{index}")
            JointObject.Joint(joint_obj, _JOINT_TYPE_INDEX[joint.type])
            joint_obj.Reference1 = [objects[joint.first.key], ["", ""]]
            joint_obj.Detach1 = True
            joint_obj.Placement1 = _solve_frame_placement(joint.first)
            joint_obj.Reference2 = [objects[joint.second.key], ["", ""]]
            joint_obj.Detach2 = True
            joint_obj.Placement2 = _solve_frame_placement(joint.second)

        doc.recompute()
        status_code = asm.solve(False)
        doc.recompute()

        placements = {}
        for key, obj in objects.items():
            placement = obj.Placement
            placements[key] = {
                "position_mm": [placement.Base.x, placement.Base.y, placement.Base.z],
                "axis": [placement.Rotation.Axis.x, placement.Rotation.Axis.y, placement.Rotation.Axis.z],
                "angle_deg": math.degrees(placement.Rotation.Angle),
            }
        return {
            "solved": status_code == 0,
            "status_code": status_code,
            "reason": _SOLVE_STATUS_REASONS.get(status_code, "unknown"),
            "placements": placements,
        }
    finally:
        App.closeDocument(doc.Name)


# --- Orthographic projection (ГОСТ 2.305) -----------------------------------
#
# Views are DERIVED from the solid, never drawn independently: once the model
# is right, projection alignment is arithmetic rather than something a drafter
# (human or model) has to keep consistent by hand.
#
# Sheet mapping. The solid is built with its axis of revolution along +Z, but a
# shaft lies horizontally on a drawing, so each view names which model axes
# become sheet (u, v):
#   front — look along -Y: u = +Z (axis runs left→right), v = +X
#   side  — look along -Z (down the axis): u = +X, v = +Y  → concentric circles
#   top   — look along -X: u = +Z, v = +Y
#   bottom — look along +X: u = +Z, v = +Y. The face a keyway at angle 0 sits on:
#            from `front` the keyway is a sliver along the top edge and from
#            `top` it is hidden behind the shaft, so a keyed shaft's main view
#            — keyway face-on, cross holes as circles — needs this direction.
# ``Drawing.project`` returns geometry ALREADY FLATTENED into the XY plane
# (z == 0), not in model coordinates, so each view only needs a 2D mapping from
# that plane to sheet (u, v). Verified against a stepped shaft: projecting a
# Z-axis part along -Y puts the length on -x and the radius on y.
_VIEW_FRAMES: dict[str, tuple[tuple[float, float, float], float, float]] = {
    # name: (direction, u = u_sign * x, v = v_sign * y)
    "front": ((0.0, -1.0, 0.0), -1.0, 1.0),
    "side": ((0.0, 0.0, -1.0), 1.0, 1.0),
    "top": ((-1.0, 0.0, 0.0), -1.0, 1.0),
    # Signs fixed by probing a keyed shaft: the keyway must land at the same u as
    # on `front` (no mirrored part) — see the backend test of the probe numbers.
    "bottom": ((1.0, 0.0, 0.0), -1.0, 1.0),
    # Вид сверху на деталь (X3, сварной узел; план корпуса): наблюдатель на +Z.
    # `side` смотрит с −Z, то есть снизу — рёбра на основании в нём скрыты.
    "plan": ((0.0, 0.0, 1.0), 1.0, 1.0),
    # World-axis orthographic views for X×Y×Z housings/plates/brackets (all 6 cube faces):
    # Each has right-handed screen basis (u_hat, d_hat, n_hat) with d_hat = u_hat x n_hat
    # when projected with v_sign = -1.0 (+u right, +v down).
    "ortho_xz": ((0.0, -1.0, 0.0), 1.0, 1.0),       # u=+X, d=-Z, n=-Y
    "ortho_neg_xz": ((0.0, 1.0, 0.0), 1.0, 1.0),    # u=-X, d=-Z, n=+Y
    "ortho_xy": ((0.0, 0.0, 1.0), 1.0, 1.0),        # u=+X, d=-Y, n=+Z
    "ortho_neg_xy": ((0.0, 0.0, -1.0), 1.0, 1.0),   # u=+X, d=+Y, n=-Z
    "ortho_yz": ((1.0, 0.0, 0.0), 1.0, 1.0),        # u=+Y, d=-Z, n=+X
    "ortho_neg_yz": ((-1.0, 0.0, 0.0), 1.0, 1.0),   # u=-Y, d=-Z, n=-X
    # Central planar section cuts along the same 6 cube normals (R1.1)
    "sec_xz": ((0.0, -1.0, 0.0), 1.0, 1.0),
    "sec_neg_xz": ((0.0, 1.0, 0.0), 1.0, 1.0),
    "sec_xy": ((0.0, 0.0, 1.0), 1.0, 1.0),
    "sec_neg_xy": ((0.0, 0.0, -1.0), 1.0, 1.0),
    "sec_yz": ((1.0, 0.0, 0.0), 1.0, 1.0),
    "sec_neg_yz": ((-1.0, 0.0, 0.0), 1.0, 1.0),
}

_WORLD_X_DIRECTIONS: dict[str, tuple[float, float, float]] = {
    "ortho_xz": (1.0, 0.0, 0.0),
    "ortho_neg_xz": (-1.0, 0.0, 0.0),
    "ortho_xy": (1.0, 0.0, 0.0),
    "ortho_neg_xy": (1.0, 0.0, 0.0),
    "ortho_yz": (0.0, 1.0, 0.0),
    "ortho_neg_yz": (0.0, -1.0, 0.0),
    "sec_xz": (1.0, 0.0, 0.0),
    "sec_neg_xz": (-1.0, 0.0, 0.0),
    "sec_xy": (1.0, 0.0, 0.0),
    "sec_neg_xy": (1.0, 0.0, 0.0),
    "sec_yz": (0.0, 1.0, 0.0),
    "sec_neg_yz": (0.0, -1.0, 0.0),
}


def _central_section_half_shape(
    shape: Part.Shape, direction: tuple[float, float, float]
) -> Part.Shape:
    """Cut away the front half ``(P - center) · direction > 0`` for a central section view."""
    bb = shape.BoundBox
    pad = max(float(bb.XLength), float(bb.YLength), float(bb.ZLength), 10.0) * 2.0 + 20.0
    cx, cy, cz = float(bb.Center.x), float(bb.Center.y), float(bb.Center.z)
    nx, ny, nz = direction
    if abs(nx) > 0.5:
        x0 = cx - pad if nx > 0 else cx
        box = Part.makeBox(pad, 2.0 * pad, 2.0 * pad, App.Vector(x0, cy - pad, cz - pad))
    elif abs(ny) > 0.5:
        y0 = cy - pad if ny > 0 else cy
        box = Part.makeBox(2.0 * pad, pad, 2.0 * pad, App.Vector(cx - pad, y0, cz - pad))
    else:
        z0 = cz - pad if nz > 0 else cz
        box = Part.makeBox(2.0 * pad, 2.0 * pad, pad, App.Vector(cx - pad, cy - pad, z0))
    try:
        cut = shape.common(box)
        if not cut.isNull() and float(cut.Volume) > 1e-6:
            return cut
    except Exception:  # noqa: BLE001
        pass
    return shape


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: Candidate
    views: list[
        Literal[
            "front",
            "side",
            "top",
            "bottom",
            "plan",
            "ortho_xz",
            "ortho_neg_xz",
            "ortho_xy",
            "ortho_neg_xy",
            "ortho_yz",
            "ortho_neg_yz",
            "sec_xz",
            "sec_neg_xz",
            "sec_xy",
            "sec_neg_xy",
            "sec_yz",
            "sec_neg_yz",
        ]
    ] = Field(min_length=1, max_length=16)
    confirm_assumptions: bool = False
    # Curves the projector cannot express exactly (a projected ellipse, a spline
    # silhouette) are sampled; straight and circular edges stay exact.
    curve_samples: int = Field(default=24, ge=4, le=200)


def _collinear(points: list[tuple[float, float]], tolerance: float = 1e-6) -> bool:
    """Do these sampled points all lie on one straight line?

    A revolved end face projects edge-on as a BSpline that is geometrically a
    straight segment. Exporting it as a 25-point polyline would put a fake
    curve on a technical drawing, so collinear samples collapse back to a line.
    """
    if len(points) < 3:
        return True
    (x0, y0), (x1, y1) = points[0], points[-1]
    dx, dy = x1 - x0, y1 - y0
    span = math.hypot(dx, dy)
    if span < tolerance:
        return False
    return all(
        abs(dx * (y - y0) - dy * (x - x0)) / span <= max(tolerance, span * 1e-6)
        for x, y in points[1:-1]
    )


def _project_edge(
    edge: Part.Edge, u_sign: float, v_sign: float, samples: int
) -> dict[str, Any] | None:
    """One projected edge as an EXACT primitive where the geometry allows it."""

    def uv(point: App.Vector) -> tuple[float, float]:
        return (round(u_sign * point.x, 6), round(v_sign * point.y, 6))

    curve = edge.Curve.__class__.__name__
    points = [uv(vertex.Point) for vertex in edge.Vertexes]
    if curve == "Line" and len(points) == 2:
        if points[0] == points[1]:
            return None
        return {"type": "line", "points": points}
    if curve == "Circle":
        circle = edge.Curve
        centre = uv(circle.Center)
        closed = len(edge.Vertexes) <= 1 or points[0] == points[-1]
        if closed:
            return {"type": "circle", "center": centre, "radius": round(circle.Radius, 6)}
        # Середина дуги: без неё по центру и двум концам нельзя понять, какую из
        # двух дуг имели в виду — меньшую или большую. Конвертер листа
        # сортировал углы и на дуге через 0° рисовал три четверти окружности
        # вместо четверти (правый конец каждой прорези пластины).
        mid = edge.valueAt((edge.FirstParameter + edge.LastParameter) / 2.0)
        return {
            "type": "arc",
            "center": centre,
            "radius": round(circle.Radius, 6),
            "points": points,
            "mid": uv(mid),
        }
    # Anything else (spline silhouette, edge-on circle) is sampled along the edge.
    try:
        first, last = edge.FirstParameter, edge.LastParameter
        sampled = [
            uv(edge.valueAt(first + (last - first) * index / samples))
            for index in range(samples + 1)
        ]
    except Exception:  # noqa: BLE001 — an unsamplable edge is simply skipped
        return None
    deduped = [sampled[0]]
    for point in sampled[1:]:
        if point != deduped[-1]:
            deduped.append(point)
    if len(deduped) < 2:
        return None
    if _collinear(deduped):
        return {"type": "line", "points": [deduped[0], deduped[-1]]}
    return {"type": "polyline", "points": deduped}


@app.post("/project")
def project_views(request: ProjectRequest) -> dict[str, Any]:
    """Orthographic views of the compiled solid, as exact 2D primitives.

    Returns visible and hidden geometry separately so the caller can honour
    ГОСТ 2.303 line types, and the bounding box of each view so it can place
    them in projection alignment without re-measuring the model.

    Built on TechDraw views rather than the legacy ``Drawing`` module, which
    FreeCAD 1.x removed outright — and whose replacement, ``TechDraw.projectEx``,
    segfaults when called directly on a shape. The view objects are the path
    that actually works headless, and they are what ``/drawing`` already uses,
    so both endpoints now share one projector instead of two.

    Coordinates are the view's own, centred on the shape. Callers place views
    from ``bounds_mm`` and compare extents, both of which are unchanged by that.
    """
    shape, warnings, _operation_audit = _build_shape(
        CompileRequest(
            candidate=request.candidate,
            confirm_assumptions=request.confirm_assumptions,
            metadata={},
        )
    )
    document = App.newDocument("project")
    try:
        body = document.addObject("Part::Feature", "Body")
        body.Shape = shape
        page = document.addObject("TechDraw::DrawPage", "Page")
        page.Template = document.addObject("TechDraw::DrawSVGTemplate", "Template")

        views: dict[str, Any] = {}
        for name in request.views:
            direction = _VIEW_FRAMES[name][0]
            if name.startswith("sec_"):
                sec_obj = document.addObject("Part::Feature", f"SecBody_{name}")
                sec_obj.Shape = _central_section_half_shape(shape, direction)
                src_obj = sec_obj
            else:
                src_obj = body
            view = document.addObject("TechDraw::DrawViewPart", f"View_{name}")
            page.addView(view)
            view.Source = [src_obj]
            view.Direction = App.Vector(*direction)
            if name in _WORLD_X_DIRECTIONS:
                view.XDirection = App.Vector(*_WORLD_X_DIRECTIONS[name])
            elif name in ("front", "bottom"):
                view.XDirection = App.Vector(0.0, 0.0, 1.0)
            elif name == "plan":
                view.XDirection = App.Vector(1.0, 0.0, 0.0)
            if "ScaleType" in view.PropertiesList:
                view.ScaleType = "Custom"
            view.Scale = 1.0
            if hasattr(view, "HardHidden"):
                view.HardHidden = True
            document.recompute()
            v_sign = -1.0 if name in _WORLD_X_DIRECTIONS else 1.0
            entities = _techdraw_edges(view, request.curve_samples, v_sign=v_sign)
            points: list[tuple[float, float]] = []
            for group in entities.values():
                for item in group:
                    if item.get("points"):
                        points.extend(item["points"])
                    elif item.get("type") == "circle":
                        cu, cv = item["center"]
                        radius = item["radius"]
                        points.extend([
                            (cu - radius, cv - radius), (cu + radius, cv + radius),
                        ])
            bounds = None
            if points:
                bounds = {
                    "u_min": min(p[0] for p in points), "u_max": max(p[0] for p in points),
                    "v_min": min(p[1] for p in points), "v_max": max(p[1] for p in points),
                }
            views[name] = {
                "bounds_mm": bounds,
                "visible": entities["visible"],
                "hidden": entities["hidden"],
            }
        return {"views": views, "warnings": warnings, "kernel": "FreeCAD/TechDraw"}
    finally:
        App.closeDocument(document.Name)


class SheetViewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["front", "side", "top", "bottom", "plan", "section", "detail"] = "front"
    # Куда смотрит горизонтальная ось вида (X2, корпуса). По умолчанию у
    # `front`/`bottom` это ось детали (0, 0, 1) — так у вала длина ложится
    # горизонтально. У призматической детали от этого ширина встаёт
    # ВЕРТИКАЛЬНО, и вид спереди на лист выводить нельзя; (1, 0, 0) кладёт
    # ширину по горизонтали, как рисует конструктор.
    x_direction: tuple[float, float, float] | None = None
    # Geometry may be a regular section while the sheet presents it away from
    # the parent view as a removed section. Keeping construction and
    # presentation separate avoids teaching OpenCascade a fake fifth camera.
    presentation_kind: Literal["section", "removed_section"] | None = None
    label: str | None = None
    # Where the cutting plane sits along the view's own depth axis, in model mm.
    # Only meaningful for a section; None puts it through the model centre.
    section_origin_mm: float | None = None
    # A STEPPED or BROKEN section (ГОСТ 2.305): the polyline the cut follows,
    # in model millimetres. A real sheet is full of these — a straight plane
    # cannot pass through a keyway and a cross-hole that sit at different
    # angles, which is exactly why Г-Г, Б-Б and В-В exist on the spindle. Empty
    # means an ordinary single-plane section.
    section_path_mm: list[tuple[float, float, float]] = Field(
        default_factory=list, max_length=64
    )
    # Offset only — ступенчатый разрез, parallel planes joined by steps.
    #
    # TechDraw also offers "Aligned" (ломаный) and "NoParallel", and both
    # SEGFAULT this build: a stepped path through a flange's bolt circle killed
    # the kernel process outright, twice, and a segfault cannot be caught in
    # process — with a single uvicorn worker it takes the service down and
    # drops whatever else was in flight. Offset is measured working on the same
    # input (18 edges against the plain section's 16, so the stepped cut really
    # does catch more), so that is what the API exposes. Do not widen this
    # enum without re-testing the others against a real part.
    section_strategy: Literal["Offset"] = "Offset"
    # The letter pair a section is labelled with (Г-Г → "Г").
    section_symbol: str | None = Field(default=None, max_length=8)
    # X1b: a REMOVED cross-section of a turned part (Б-Б through a keyway or a
    # cross-hole) cuts ACROSS the axis, not along the base view's direction.
    # "axis" — the plane z = ZMin + section_station_mm, seen along the axis
    # (the `side` frame: u = x, v = y); built from the solid's own cut, so the
    # outline is exactly the material and the keyway notch is in it.
    section_normal: Literal["view", "axis"] = "view"
    section_station_mm: float | None = None
    # Parent-view model coordinates and model radius. A detail with no exact
    # crop is rejected by the API instead of silently enlarging the whole part.
    detail_center_mm: tuple[float, float] | None = None
    detail_radius_mm: float | None = Field(default=None, gt=0)
    detail_scale_factor: float = Field(default=2.0, ge=1.0, le=10.0)

    @model_validator(mode="after")
    def _require_detail_crop(self) -> "SheetViewRequest":
        if self.kind == "detail" and (
            self.detail_center_mm is None or self.detail_radius_mm is None
        ):
            raise ValueError("detail needs detail_center_mm and detail_radius_mm")
        return self


class SheetDimensionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_index: int = Field(ge=0, le=5)
    edge_index: int = Field(ge=0, le=5000)
    # A diameter on a longitudinal section is measured BETWEEN the two
    # generatrices (ГОСТ 2.307 draws it straight through the axis), and one
    # edge cannot express that: the upper contour line on its own is a length,
    # not a diameter. A second reference makes the pair one dimension.
    second_edge_index: int | None = Field(default=None, ge=0, le=5000)
    kind: Literal["DistanceX", "DistanceY", "Distance", "Diameter", "Radius"] = "Distance"
    label: str | None = None


class DrawingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: Candidate
    views: list[SheetViewRequest] = Field(min_length=1, max_length=8)
    scale: float = Field(default=1.0, gt=0.0, le=100.0)
    confirm_assumptions: bool = False
    hidden_lines: bool = True
    curve_samples: int = Field(default=32, ge=4, le=200)
    dimensions: list[SheetDimensionRequest] = Field(default_factory=list, max_length=200)
    # TechDraw отдаёт геометрию вида с перевёрнутой осью Y (так её рисует
    # Qt-сцена), и без поправки каждый вид — зеркало: у корпуса на плане
    # приливы стоят как сверху, а полость на верхней грани — штриховыми, как
    # снизу; вид слева — зеркальный вид справа. True — вид как его видит
    # наблюдатель по ГОСТ 2.305 (v вверх). По умолчанию — прежнее поведение:
    # на нём построены лист продукта и проверяльщики, переход — отдельно.
    true_orientation: bool = False


def _flip_v(entities: dict[str, list[dict[str, Any]]]) -> None:
    """Отражение геометрии вида по вертикали на месте (v → −v)."""
    for group in entities.values():
        for item in group:
            if item.get("points"):
                item["points"] = [(p[0], -p[1]) for p in item["points"]]
            if item.get("center"):
                item["center"] = (item["center"][0], -item["center"][1])
            if item.get("mid"):
                item["mid"] = (item["mid"][0], -item["mid"][1])


def _cut_face_outlines(
    shape: Part.Shape, depth_mm: float, scale: float, samples: int,
    path: list[tuple[float, float, float]] | None = None,
    x_direction: tuple[float, float, float] | None = None,
) -> list[list[tuple[float, float]]]:
    """Closed outlines of the material a section plane cuts through.

    ГОСТ 2.306 hatches the cut material, and only the material — the bore of a
    hollow shaft must stay white. Taking the section view's outer boundary
    would fill the bore in, so the region is computed from the solid itself:
    intersect it with the cutting plane and take the resulting faces, which by
    construction are exactly the material and exactly not the holes.

    Coordinates come back in the same view frame TechDraw uses for its edges
    (u along the model's Z, v along X, both scaled), so the hatch lands on the
    geometry rather than beside it. The caller verifies that against the view's
    own bounds and drops the hatch instead of misplacing it.
    """
    box = shape.BoundBox
    # TechDraw centres a view on the shape, so the hatch must be centred the
    # same way — in raw model coordinates the outline lands beside the view and
    # the alignment check throws it away.
    centre = box.Center
    if not path:
        # Разрез показывает половину за плоскостью (y ≥ depth), и TechDraw
        # центрует вид по ЕЁ рамке: у корпуса передний прилив уходит со
        # снятой половиной, центр смещается, и контур по центру всего тела
        # выпадал из рамки вида — разрез без штриховки.
        try:
            size = max(box.XLength, box.YLength, box.ZLength) * 4.0 + 10.0
            beyond = Part.makeBox(
                size, size, size,
                App.Vector(box.Center.x - size / 2.0, depth_mm, box.Center.z - size / 2.0),
            )
            remaining = shape.common(beyond)
            if remaining.Volume > 1e-6:
                centre = remaining.BoundBox.Center
        except Exception:  # noqa: BLE001 — центр всего тела как был
            pass
    # Оси вида: u — вдоль XDirection разреза, v = XDirection × направление
    # взгляда (0, −1, 0). Для вала (XDirection = +Z) это прежние u = z, v = x;
    # у разреза корпуса (XDirection = +X) жёсткие «u = z, v = x» клали
    # штриховку мимо вида, и проверка рамки выбрасывала её — разрез без
    # штриховки (ГОСТ 2.306).
    ux, uy, uz = x_direction or (0.0, 0.0, 1.0)
    norm = math.sqrt(ux * ux + uy * uy + uz * uz) or 1.0
    ux, uy, uz = ux / norm, uy / norm, uz / norm
    dx, dy, dz = 0.0, -1.0, 0.0
    vx, vy, vz = uy * dz - uz * dy, uz * dx - ux * dz, ux * dy - uy * dx

    def to_view(point) -> tuple[float, float]:
        px, py, pz = point.x - centre.x, point.y - centre.y, point.z - centre.z
        return (
            round((px * ux + py * uy + pz * uz) * scale, 6),
            round((px * vx + py * vy + pz * vz) * scale, 6),
        )
    reach = max(box.XLength, box.YLength, box.ZLength) * 2.0 + 10.0
    if path:
        # A stepped or broken section does not cut along a PLANE, so the cut
        # surface is the sheet swept by the section path along the viewing
        # direction. Intersecting the solid with that shell gives the same
        # thing a plane gives for a straight cut: the material, and not the
        # holes.
        try:
            tool = Part.makePolygon([App.Vector(*point) for point in path])
            tool = tool.extrude(App.Vector(0.0, reach * 2.0, 0.0))
            tool.translate(App.Vector(0.0, -reach, 0.0))
        except Exception:  # noqa: BLE001
            return []
    else:
        tool = Part.makePlane(
            reach * 2, reach * 2,
            App.Vector(-reach, depth_mm, -reach),
            App.Vector(0.0, 1.0, 0.0),
        )
    try:
        cut = shape.common(tool)
    except Exception:  # noqa: BLE001 — an unsectionable shape simply has no hatch
        return []

    outlines: list[list[tuple[float, float]]] = []
    for face in cut.Faces:
        wire = face.OuterWire
        # OrderedEdges walks the wire in connection order; Edges does not, and
        # sampling them as they come produced a boundary that jumped between
        # opposite ends of the part — a bow-tie polygon whose "hatch" was a
        # diagonal line straight across the drawing.
        ordered = getattr(wire, "OrderedEdges", None) or wire.Edges
        edge_samples: list[list[tuple[float, float]]] = []
        for edge in ordered:
            try:
                first, last = edge.FirstParameter, edge.LastParameter
                sampled = []
                for index in range(samples + 1):
                    point = edge.valueAt(first + (last - first) * index / samples)
                    sampled.append(to_view(point))
            except Exception:  # noqa: BLE001
                continue
            if sampled:
                edge_samples.append(sampled)
        # Orient edge 0 against edge 1 before chaining: when edge 0 itself is
        # reversed in parameterization, leaving it unflipped creates a diagonal
        # bow-tie chord straight across the hatched section.
        if len(edge_samples) >= 2:
            s0, s1 = edge_samples[0], edge_samples[1]
            d_from_end = min(math.dist(s0[-1], s1[0]), math.dist(s0[-1], s1[-1]))
            d_from_start = min(math.dist(s0[0], s1[0]), math.dist(s0[0], s1[-1]))
            if d_from_start + 1e-6 < d_from_end:
                s0.reverse()
        points: list[tuple[float, float]] = []
        for sampled in edge_samples:
            if points:
                if math.dist(points[-1], sampled[-1]) < math.dist(points[-1], sampled[0]):
                    sampled.reverse()
            points.extend(sampled)
        deduped: list[tuple[float, float]] = []
        for point in points:
            if not deduped or point != deduped[-1]:
                deduped.append(point)
        if len(deduped) >= 3:
            outlines.append(deduped)
    return outlines


def _techdraw_edges(
    view, samples: int, *, u_sign: float = 1.0, v_sign: float = 1.0
) -> dict[str, list[dict[str, Any]]]:
    """Edges of a computed TechDraw view, in the view's own millimetres.

    Each visible edge carries its ``edge_index`` — the number a dimension
    addresses it by (``References2D = [(view, "EdgeN")]``). Without it the
    caller can SEE every edge of the view and still not name one, which is why
    dimensioning a derived sheet was impossible: the geometry came back, the
    handles did not.
    """
    out: dict[str, list[dict[str, Any]]] = {"visible": [], "hidden": []}
    for key, getter in (("visible", "getVisibleEdges"), ("hidden", "getHiddenEdges")):
        if not hasattr(view, getter):
            continue
        try:
            edges = getattr(view, getter)()
        except Exception:  # noqa: BLE001 — a view with no hidden set is normal
            continue
        for index, edge in enumerate(edges or []):
            item = _project_edge(edge, u_sign, v_sign, samples)
            if item is not None:
                # Visible edges are TechDraw's Edge0..N in this order; hidden
                # ones are not addressable as dimension references, so they are
                # left unnumbered rather than given a number that means nothing.
                if key == "visible":
                    item["edge_index"] = index
                out[key].append(item)
    return out


def _axial_cut_outlines(
    shape: Part.Shape, station_mm: float, scale: float, samples: int
) -> list[list[tuple[float, float]]]:
    """Outlines of the material in the plane z = ZMin + station, in the `side`
    frame (u = x, v = y), centred on the axis and scaled — the removed section
    of a turned part. Outer boundary first; holes (a bore) follow as their own
    outlines."""
    box = shape.BoundBox
    z = box.ZMin + station_mm
    if not box.ZMin - 1e-6 <= z <= box.ZMax + 1e-6:
        return []
    reach = max(box.XLength, box.YLength) * 2.0 + 10.0
    plane = Part.makePlane(
        reach * 2, reach * 2, App.Vector(-reach, -reach, z), App.Vector(0.0, 0.0, 1.0)
    )
    try:
        cut = shape.common(plane)
    except Exception:  # noqa: BLE001
        return []
    outlines: list[list[tuple[float, float]]] = []
    for face in cut.Faces:
        for wire in [face.OuterWire, *[w for w in face.Wires if not w.isSame(face.OuterWire)]]:
            ordered = getattr(wire, "OrderedEdges", None) or wire.Edges
            edge_samples: list[list[tuple[float, float]]] = []
            for edge in ordered:
                try:
                    first, last = edge.FirstParameter, edge.LastParameter
                    count = samples if edge.Curve.__class__.__name__ != "Line" else 1
                    sampled = []
                    for index in range(count + 1):
                        point = edge.valueAt(first + (last - first) * index / count)
                        sampled.append((round(point.x * scale, 6), round(point.y * scale, 6)))
                except Exception:  # noqa: BLE001
                    continue
                if sampled:
                    edge_samples.append(sampled)
            if len(edge_samples) >= 2:
                s0, s1 = edge_samples[0], edge_samples[1]
                d_from_end = min(math.dist(s0[-1], s1[0]), math.dist(s0[-1], s1[-1]))
                d_from_start = min(math.dist(s0[0], s1[0]), math.dist(s0[0], s1[-1]))
                if d_from_start + 1e-6 < d_from_end:
                    s0.reverse()
            points: list[tuple[float, float]] = []
            for sampled in edge_samples:
                if points:
                    if math.dist(points[-1], sampled[-1]) < math.dist(points[-1], sampled[0]):
                        sampled.reverse()
                points.extend(sampled)
            deduped: list[tuple[float, float]] = []
            for point in points:
                if not deduped or point != deduped[-1]:
                    deduped.append(point)
            if len(deduped) > 3 and deduped[0] == deduped[-1]:
                deduped.pop()
            if len(deduped) >= 3:
                outlines.append(deduped)
    return outlines


@app.post("/drawing")
def build_drawing(request: DrawingRequest) -> dict[str, Any]:
    """A sheet's views built by TechDraw, sections included.

    ``/project`` returns raw orthographic projections; this returns what a
    DRAWING needs and that endpoint cannot express — above all a section view,
    which for a hollow turned part IS the main view. TechDraw does the cut, the
    hidden-line removal and the silhouette work that would otherwise have to be
    reimplemented against OpenCascade by hand.

    Geometry comes back in each view's own millimetres, already scaled, so the
    caller places views without re-measuring the model.
    """
    shape, warnings, _operation_audit = _build_shape(
        CompileRequest(
            candidate=request.candidate,
            confirm_assumptions=request.confirm_assumptions,
            metadata={},
        )
    )

    document = App.newDocument("sheet")
    try:
        body = document.addObject("Part::Feature", "Body")
        body.Shape = shape
        page = document.addObject("TechDraw::DrawPage", "Page")
        page.Template = document.addObject("TechDraw::DrawSVGTemplate", "Template")

        base_view = None
        views: list[dict[str, Any]] = []
        view_objects: list[Any] = []
        for index, wanted in enumerate(request.views):
            if wanted.kind == "detail":
                if base_view is None:
                    raise HTTPException(
                        422, "a detail needs a base view: list a front/side/top view first"
                    )
                detail_scale = request.scale * wanted.detail_scale_factor
                if detail_scale > 100.0:
                    raise HTTPException(422, "detail scale exceeds 100:1")
                view = document.addObject("TechDraw::DrawViewDetail", f"View{index}")
                page.addView(view)
                view.BaseView = base_view
                view.Source = [body]
                centre_u, centre_v = wanted.detail_center_mm or (0.0, 0.0)
                if request.true_orientation:
                    centre_v = -centre_v  # центр дан в координатах листа
                view.AnchorPoint = App.Vector(centre_u, centre_v, 0.0)
                view.Radius = float(wanted.detail_radius_mm or 0.0)
            elif wanted.kind == "section" and wanted.section_normal == "axis":
                if wanted.section_station_mm is None:
                    raise HTTPException(422, "an axial section needs section_station_mm")
                outlines = _axial_cut_outlines(
                    shape, float(wanted.section_station_mm), request.scale,
                    max(8, request.curve_samples),
                )
                # Вынесенное сечение строится из самого тела (u = x, v = y,
                # наблюдатель на +Z) — оно и так вид наблюдателя, TechDraw
                # его не переворачивал.
                if not outlines:
                    raise HTTPException(
                        422,
                        f"no material at axial station {wanted.section_station_mm:g} mm",
                    )
                visible = []
                for outline in outlines:
                    for start, end in zip(outline, outline[1:] + outline[:1]):
                        if start != end:
                            visible.append({
                                "type": "line",
                                "points": [list(start), list(end)],
                                "edge_index": len(visible),
                            })
                us = [p[0] for outline in outlines for p in outline]
                vs = [p[1] for outline in outlines for p in outline]
                view_objects.append(None)
                views.append({
                    "kind": wanted.presentation_kind or "removed_section",
                    "label": wanted.label,
                    "detail_center_mm": None,
                    "detail_radius_mm": None,
                    "detail_scale_factor": None,
                    "bounds_mm": {
                        "u_min": min(us), "u_max": max(us), "v_min": min(vs), "v_max": max(vs),
                    },
                    "visible": visible,
                    "hidden": [],
                    "hatch": outlines,
                    "section_station_mm": wanted.section_station_mm,
                })
                continue
            elif wanted.kind == "section":
                if base_view is None:
                    raise HTTPException(
                        422, "a section needs a base view: list a front/side/top view first"
                    )
                stepped = len(wanted.section_path_mm) >= 2
                view = document.addObject(
                    "TechDraw::DrawComplexSection" if stepped else "TechDraw::DrawViewSection",
                    f"View{index}",
                )
                page.addView(view)
                if stepped:
                    try:
                        wire = Part.makePolygon(
                            [App.Vector(*point) for point in wanted.section_path_mm]
                        )
                    except Exception as exc:  # noqa: BLE001
                        raise HTTPException(
                            422, f"section path is not a valid polyline: {exc}"
                        ) from exc
                    tool = document.addObject("Part::Feature", f"Tool{index}")
                    tool.Shape = wire
                    document.recompute()
                    view.CuttingToolWireObject = tool
                    view.ProjectionStrategy = wanted.section_strategy
                if wanted.section_symbol:
                    view.SectionSymbol = wanted.section_symbol
                view.BaseView = base_view
                view.Source = [body]
                view.SectionNormal = App.Vector(*_VIEW_FRAMES["front"][0])
                # Without an explicit X the section picks its own, and it comes
                # out mirrored against the base view: the shaft was drawn with
                # its flange on the wrong end while every dimension still said
                # otherwise. A caller may name the axis itself — у корпуса
                # ширина должна лежать горизонтально, как и на его виде.
                view.XDirection = App.Vector(*(wanted.x_direction or (0.0, 0.0, 1.0)))
                centre = shape.BoundBox.Center
                depth = (
                    wanted.section_origin_mm
                    if wanted.section_origin_mm is not None
                    else centre.z
                )
                view.SectionOrigin = App.Vector(centre.x, centre.y, depth)
            else:
                view = document.addObject("TechDraw::DrawViewPart", f"View{index}")
                page.addView(view)
                view.Source = [body]
                direction = _VIEW_FRAMES[wanted.kind][0]
                view.Direction = App.Vector(*direction)
                if wanted.x_direction is not None:
                    view.XDirection = App.Vector(*wanted.x_direction)
                elif wanted.kind in ("front", "bottom"):
                    view.XDirection = App.Vector(0.0, 0.0, 1.0)
                if base_view is None:
                    base_view = view
            # ScaleType governs whether Scale is honoured at all: it defaults to
            # "Page", and a view left on that setting silently ignores Scale and
            # projects at the page's 1:1 — the shaft came back 470 mm wide on a
            # 1:2 sheet after the FreeCAD 1.1 upgrade, with no error anywhere.
            if "ScaleType" in view.PropertiesList:
                view.ScaleType = "Custom"
            view.Scale = (
                request.scale * wanted.detail_scale_factor
                if wanted.kind == "detail" else request.scale
            )
            if hasattr(view, "HardHidden"):
                view.HardHidden = bool(request.hidden_lines)
            document.recompute()
            entities = _techdraw_edges(view, request.curve_samples)
            if request.true_orientation:
                _flip_v(entities)
            # Circles carry a centre and a radius, not a point list; measuring
            # only "points" left every round view — a shaft seen end-on, a
            # flange — reporting no bounds at all, which the caller reads as
            # "nothing to place".
            points: list[tuple[float, float]] = []
            for group in entities.values():
                for item in group:
                    if item.get("points"):
                        points.extend(item["points"])
                    elif item.get("type") == "circle":
                        cu, cv = item["center"]
                        radius = item["radius"]
                        points.extend([(cu - radius, cv - radius), (cu + radius, cv + radius)])
            bounds = None
            if points:
                bounds = {
                    "u_min": min(p[0] for p in points), "u_max": max(p[0] for p in points),
                    "v_min": min(p[1] for p in points), "v_max": max(p[1] for p in points),
                }
            hatch: list[list[tuple[float, float]]] = []
            if wanted.kind == "section" and bounds is not None:
                # The cutting plane's own coordinate is the one along its
                # NORMAL — Y here — not the section origin's depth along the
                # part. Passing the latter put the plane past the end of the
                # shaft, where it intersects nothing, and the hatch came back
                # empty with no error to explain it.
                candidate_hatch = _cut_face_outlines(
                    shape, shape.BoundBox.Center.y, request.scale,
                    max(4, request.curve_samples // 4),
                    path=list(wanted.section_path_mm) or None,
                    x_direction=wanted.x_direction,
                )
                if request.true_orientation:
                    candidate_hatch = [[(p[0], -p[1]) for p in o] for o in candidate_hatch]
                # Fail closed on misalignment: a hatch drawn next to the view
                # instead of inside it is worse than none, and the only honest
                # check is whether it lands within the view's own bounds.
                margin = 1.0
                for outline in candidate_hatch:
                    us = [p[0] for p in outline]
                    vs = [p[1] for p in outline]
                    if (
                        min(us) >= bounds["u_min"] - margin
                        and max(us) <= bounds["u_max"] + margin
                        and min(vs) >= bounds["v_min"] - margin
                        and max(vs) <= bounds["v_max"] + margin
                    ):
                        hatch.append(outline)

            view_objects.append(view)
            views.append({
                "kind": wanted.presentation_kind or wanted.kind,
                "label": wanted.label,
                "detail_center_mm": wanted.detail_center_mm,
                "detail_radius_mm": wanted.detail_radius_mm,
                "detail_scale_factor": (
                    wanted.detail_scale_factor if wanted.kind == "detail" else None
                ),
                "bounds_mm": bounds,
                "visible": entities["visible"],
                "hidden": entities["hidden"],
                # Closed outlines of the cut MATERIAL (ГОСТ 2.306) — the bore
                # is excluded by construction, so it stays white.
                "hatch": hatch,
            })
        dimensions: list[dict[str, Any]] = []
        for wanted_dim in request.dimensions:
            if wanted_dim.view_index >= len(view_objects):
                continue
            owner = view_objects[wanted_dim.view_index]
            if owner is None:
                # An axial cross-section is built from the solid, not by
                # TechDraw: its dimensions are the caller's, off the outline.
                continue
            dim = document.addObject("TechDraw::DrawViewDimension", f"Dim{len(dimensions)}")
            page.addView(dim)
            dim.Type = wanted_dim.kind
            references = [(owner, f"Edge{wanted_dim.edge_index}")]
            if wanted_dim.second_edge_index is not None:
                references.append((owner, f"Edge{wanted_dim.second_edge_index}"))
            dim.References2D = references
            try:
                document.recompute()
                flip = -1.0 if request.true_orientation else 1.0
                anchors = [
                    (round(point.x, 6), round(flip * point.y, 6))
                    for point in dim.getLinearPoints()
                ]
            except Exception as exc:  # noqa: BLE001 — one dimension, not the sheet
                warnings.append(f"dimension on edge {wanted_dim.edge_index}: {exc}")
                continue
            if len(anchors) < 2:
                continue
            dimensions.append({
                "view_index": wanted_dim.view_index,
                "kind": wanted_dim.kind,
                "label": wanted_dim.label,
                # MEASURED off the model, in the view's own millimetres. The
                # arrows and the dimension line are the caller's to draw:
                # TechDraw computes those in its GUI renderer, and headless
                # getArrowPositions returns zeros.
                "anchors_mm": anchors,
                "value_mm": round(
                    (
                        abs(anchors[0][0] - anchors[1][0])
                        if wanted_dim.kind == "DistanceX"
                        else abs(anchors[0][1] - anchors[1][1])
                        if wanted_dim.kind == "DistanceY"
                        else math.dist(anchors[0], anchors[1])
                    )
                    / request.scale,
                    6,
                ),
            })

        return {
            "views": views, "dimensions": dimensions,
            "scale": request.scale, "warnings": warnings,
            "kernel": "FreeCAD/TechDraw",
        }
    finally:
        App.closeDocument(document.Name)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "kernel": "FreeCAD/OpenCascade",
        "freecad_version": ".".join(part for part in App.Version()[:3] if part),
    }


def _brep_report(shape: "Part.Shape", metadata: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    """D4: honest B-Rep validity + mass properties, not a hardcoded 'valid'.

    - ``valid``: OCC topology/geometry check (BRepCheck via Shape.isValid()).
    - ``manifold``: the solid is closed/watertight (a non-manifold or open
      shell cannot be a real part).
    - mass properties: surface area, centre of mass, and mass when the
      material density is known (metadata.density_kg_m3).
    """
    problems = list(warnings)
    try:
        valid = bool(shape.isValid())
    except Exception as exc:  # noqa: BLE001
        valid, problems = False, [*problems, f"проверка B-Rep не выполнена: {exc}"]
    try:
        manifold = bool(shape.isClosed())
    except Exception:  # noqa: BLE001
        manifold = False
    if not valid:
        problems.append("B-Rep невалиден (OpenCascade BRepCheck)")
    if not manifold:
        problems.append("модель не замкнута (не manifold/не watertight)")

    volume_mm3 = float(shape.Volume)
    report: dict[str, Any] = {
        "valid": valid and manifold,
        "brep_valid": valid,
        "manifold": manifold,
        "solid_count": len(shape.Solids),
        "shell_count": len(shape.Shells),
        "face_count": len(shape.Faces),
        "edge_count": len(shape.Edges),
        "vertex_count": len(shape.Vertexes),
        "volume_mm3": volume_mm3,
        "surface_area_mm2": float(shape.Area),
        "warnings": problems,
    }
    try:
        com = shape.CenterOfMass
        report["center_of_mass_mm"] = {"x": com.x, "y": com.y, "z": com.z}
    except Exception:  # noqa: BLE001
        pass
    density = metadata.get("density_kg_m3") if isinstance(metadata, dict) else None
    if isinstance(density, (int, float)) and density > 0:
        # volume mm³ → m³ (1e-9), × kg/m³
        report["mass_kg"] = round(volume_mm3 * 1e-9 * float(density), 6)
        report["density_kg_m3"] = float(density)
    return report


def _feature_results(
    request: CompileRequest,
    warnings: list[str],
    operation_audit: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Structured requested/built/failed result for every feature operation.

    Older reports exposed only free-text warnings, so a rolled-back hole or
    chamfer looked like a successful solid.  Warning matching is consumed once
    and includes the requested feature index; it is intentionally conservative
    when OpenCascade did not provide a richer operation identifier.
    """
    failures = [item for item in warnings if "not built" in item.lower()]
    consumed: set[int] = set()
    audit_by_index = {
        int(item["feature_index"]): item
        for item in operation_audit
        if isinstance(item.get("feature_index"), int)
    }
    results: list[dict[str, Any]] = []
    for index, feature in enumerate(request.candidate.features):
        audit = audit_by_index.get(index) or {}
        aliases = {
            "hole": ("hole",),
            "keyway": ("keyway",),
            "groove": ("groove",),
            "chamfer": ("chamfer",),
            "fillet": ("fillet",),
        }.get(feature.kind, ())
        failed_index = next(
            (
                position
                for position, warning in enumerate(failures)
                if position not in consumed and not audit
                and any(alias in warning.lower() for alias in aliases)
            ),
            None,
        )
        operation_warning = audit.get("operation_warning")
        localization_failed = audit.get("localization_ok") is False
        entry: dict[str, Any] = {
            "feature_index": index,
            "kind": feature.kind,
            "status": "failed" if failed_index is not None or localization_failed or operation_warning else "built",
            "requested_params": {
                k: v for k, v in (feature.params or {}).items() if k != "brep_zlib_b64"
            },
            **{key: value for key, value in audit.items() if key not in {"feature_index", "kind"}},
        }
        if operation_warning:
            entry["reason"] = str(operation_warning)
        elif failed_index is not None:
            consumed.add(failed_index)
            entry["reason"] = failures[failed_index]
        elif localization_failed:
            entry["reason"] = str(
                audit.get("localization_error")
                or "feature did not produce the expected local B-Rep change"
            )
        results.append(entry)
    return results


@app.post("/compile")
def compile_candidate(request: CompileRequest) -> Response:
    cosmetic_threads = _cosmetic_threads(request)
    incremental_build: dict[str, Any] = {}
    body_shapes: list[tuple[int, Part.Shape]] = []
    shape, warnings, operation_audit = _build_shape(
        request, incremental_report=incremental_build, body_shapes_out=body_shapes
    )
    document = App.newDocument("EngineeringModel")
    try:
        model = document.addObject("Part::Feature", "Model")
        model.Label = request.candidate.label
        model.Shape = shape
        model.addProperty("App::PropertyString", "EngineeringMetadata", "Traceability")
        model.addProperty("App::PropertyString", "FeatureTree", "Traceability")
        model.EngineeringMetadata = json.dumps(request.metadata, ensure_ascii=False, sort_keys=True)
        model.FeatureTree = request.candidate.model_dump_json()
        document.recompute()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            step_path = root / "model.step"
            iges_path = root / "model.iges"
            fcstd_path = root / "model.FCStd"
            stl_path = root / "model.stl"
            report_path = root / "report.json"

            shape = _clean_boolean_shape(shape)
            model.Shape = shape
            document.recompute()
            shape.exportStep(str(step_path))
            step_bytes = _canonicalize_step_file(step_path, "Mechanical")
            # Ф2.1: a multi-body candidate compiles to a Compound of N
            # independent solids (never fused) — expect exactly that many on
            # reopen, matching compile_assembly's own len(positioned).
            reopen_report = _reopen_step_report(step_path, len(shape.Solids))
            if not reopen_report.get("valid"):
                try:
                    healed = shape.copy()
                    healed.fix(1e-4, 1e-4, 1e-4)
                    healed = _clean_boolean_shape(healed)
                    if (
                        not healed.isNull()
                        and len(healed.Solids) == len(shape.Solids)
                        and abs(healed.Volume - shape.Volume) <= max(1e-2, shape.Volume * 1e-3)
                    ):
                        shape = healed
                        model.Shape = shape
                        document.recompute()
                        shape.exportStep(str(step_path))
                        step_bytes = _canonicalize_step_file(step_path, "Mechanical")
                        reopen_report = _reopen_step_report(step_path, len(shape.Solids))
                except Exception:  # noqa: BLE001
                    pass
            if not reopen_report.get("valid"):
                raise HTTPException(
                    422,
                    "Mechanical STEP reopen failed: "
                    + str(reopen_report.get("error") or reopen_report),
                )
            # D4: exact-geometry IGES export alongside STEP.
            try:
                shape.exportIges(str(iges_path))
            except Exception:  # noqa: BLE001 — IGES is a bonus format, never fatal
                iges_path = None
            document.saveAs(str(fcstd_path))
            Mesh.export([model], str(stl_path))
            # Ф3.1: per-face topology mesh, content-stable-keyed — the
            # sidecar an interactive 3D viewer raycasts against (see
            # _topology_mesh's own docstring for why not glTF).
            topology_mesh = _topology_mesh(shape, body_shapes=body_shapes)
            face_body_map = {
                str(f["key"]): int(f.get("body_index", 0))
                for f in topology_mesh.get("faces", [])
            }
            edge_body_map = {
                str(e["key"]): int(e.get("body_index", 0))
                for e in topology_mesh.get("edges", [])
            }
            topology_path = root / "topology.json"
            topology_path.write_text(
                json.dumps(topology_mesh, ensure_ascii=False),
                encoding="utf-8",
            )
            bounds = shape.BoundBox
            report_path.write_text(
                json.dumps(
                    {
                        **_brep_report(shape, request.metadata, warnings),
                        "bounds_mm": {
                            "x": bounds.XLength,
                            "y": bounds.YLength,
                            "z": bounds.ZLength,
                        },
                        "bodies": topology_mesh.get("bodies", []),
                        "edges": _edge_descriptors(shape, edge_body_map=edge_body_map),
                        "faces": _face_descriptors(shape, face_body_map=face_body_map),
                        "cosmetic_threads": cosmetic_threads,
                        "feature_results": _feature_results(
                            request, warnings, operation_audit
                        ),
                        "incremental_build": incremental_build,
                        "kernel": "FreeCAD/OpenCascade",
                        "reopen": {
                            **reopen_report,
                            "step_sha256": hashlib.sha256(step_bytes).hexdigest(),
                        },
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )

            payload = io.BytesIO()
            exports = [step_path, fcstd_path, stl_path, report_path, topology_path]
            if iges_path is not None:
                exports.append(iges_path)
            with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in exports:
                    if not path.exists() or path.stat().st_size == 0:
                        raise HTTPException(500, f"CAD export {path.name} is empty")
                    archive.write(path, path.name)
            return Response(payload.getvalue(), media_type="application/zip")
    finally:
        App.closeDocument(document.Name)


_MAX_STEP_COMPARE_BYTES = 24 * 1024 * 1024


def _proper_90deg_rotation_matrices() -> list[App.Matrix]:
    """Generate all 24 proper 3D 90-degree rotation matrices in SO(3)."""
    matrices: list[App.Matrix] = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((-1.0, 1.0), repeat=3):
            rows = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
            for r_idx, (c_idx, sign) in enumerate(zip(perm, signs)):
                rows[r_idx][c_idx] = sign
            (r00, r01, r02), (r10, r11, r12), (r20, r21, r22) = rows
            det = (
                r00 * (r11 * r22 - r12 * r21)
                - r01 * (r10 * r22 - r12 * r20)
                + r02 * (r10 * r21 - r11 * r20)
            )
            if abs(det - 1.0) < 1e-6:
                matrices.append(
                    App.Matrix(
                        r00, r01, r02, 0.0,
                        r10, r11, r12, 0.0,
                        r20, r21, r22, 0.0,
                        0.0, 0.0, 0.0, 1.0,
                    )
                )
    return matrices


def _decode_step_payload(encoded: str, label: str) -> bytes:
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, f"{label} STEP payload is not valid base64") from exc
    if not raw or len(raw) > _MAX_STEP_COMPARE_BYTES:
        raise HTTPException(
            422, f"{label} STEP payload exceeds decoded size limit of 24 MB"
        )
    return raw


@app.post("/compare-step-iou")
def compare_step_iou(request: CompareStepIouRequest) -> dict[str, Any]:
    truth_bytes = _decode_step_payload(request.truth_step_b64, "truth")
    pred_bytes = _decode_step_payload(request.pred_step_b64, "pred")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        truth_path = root / "truth.step"
        pred_path = root / "pred.step"
        truth_path.write_bytes(truth_bytes)
        pred_path.write_bytes(pred_bytes)

        truth = Part.Shape()
        pred = Part.Shape()
        try:
            truth.read(str(truth_path))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, f"Failed to read truth STEP: {exc}") from exc
        try:
            pred.read(str(pred_path))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, f"Failed to read pred STEP: {exc}") from exc

    if truth.isNull() or float(truth.Volume) <= 1e-6:
        raise HTTPException(422, "truth STEP has no valid positive-volume solid")
    if pred.isNull() or float(pred.Volume) <= 1e-6:
        raise HTTPException(422, "pred STEP has no valid positive-volume solid")

    truth_vol = float(truth.Volume)
    pred_vol = float(pred.Volume)
    min_vol = min(truth_vol, pred_vol)
    t_bb = truth.BoundBox
    t_center = t_bb.Center
    try:
        t_com = truth.CenterOfMass
    except Exception:  # noqa: BLE001
        t_com = t_center

    def _robust_common_volume(a: Part.Shape, b: Part.Shape) -> float:
        """Compute intersection volume, guarding against OCC coplanar/coaxial seam 0.0 degeneracy."""
        vol = 0.0
        try:
            vol = float(a.common(b).Volume)
        except Exception:  # noqa: BLE001
            vol = 0.0
        if vol <= 0.05 * min_vol:
            try:
                b_jit = b.copy()
                b_jit.translate(App.Vector(1.1e-3, 1.3e-3, -1.7e-3))
                vol = max(vol, float(a.common(b_jit).Volume))
            except Exception:  # noqa: BLE001, S110
                pass
        return max(0.0, min(min_vol, vol))

    best_iou = -1.0
    best_bbox_err = float("inf")
    best_rot: Part.Shape | None = None
    min_bbox_err = float("inf")
    min_bbox_rot: Part.Shape | None = None

    for mat in _proper_90deg_rotation_matrices():
        rot = pred.transformed(mat)
        r_bb = rot.BoundBox
        bbox_err = (
            abs(r_bb.XLength - t_bb.XLength)
            + abs(r_bb.YLength - t_bb.YLength)
            + abs(r_bb.ZLength - t_bb.ZLength)
        )
        if bbox_err < min_bbox_err:
            min_bbox_err = bbox_err
            min_bbox_rot = rot

        aligned = rot.copy()
        aligned.translate(t_center - r_bb.Center)
        inter = _robust_common_volume(truth, aligned)
        union = truth_vol + pred_vol - inter
        iou = max(0.0, min(1.0, inter / union)) if union > 1e-6 else 0.0
        if (iou, -bbox_err) > (best_iou, -best_bbox_err):
            best_iou = iou
            best_bbox_err = bbox_err
            best_rot = rot

    if best_rot is None:
        best_iou = 0.0
        best_bbox_err = min_bbox_err if math.isfinite(min_bbox_err) else 0.0

    com_candidates: list[tuple[float, Part.Shape]] = []
    if best_rot is not None:
        com_candidates.append((best_bbox_err, best_rot))
    if min_bbox_rot is not None and min_bbox_rot is not best_rot:
        com_candidates.append((min_bbox_err, min_bbox_rot))

    for cand_bbox_err, cand_rot in com_candidates:
        try:
            r_com = cand_rot.CenterOfMass
            aligned = cand_rot.copy()
            aligned.translate(t_com - r_com)
        except Exception:  # noqa: BLE001
            continue
        inter = _robust_common_volume(truth, aligned)
        union = truth_vol + pred_vol - inter
        com_iou = max(0.0, min(1.0, inter / union)) if union > 1e-6 else 0.0
        if (com_iou, -cand_bbox_err) > (best_iou, -best_bbox_err):
            best_iou = com_iou
            best_bbox_err = cand_bbox_err

    return {
        "ok": True,
        "iou": round(best_iou, 4),
        "bbox_l1_error_mm": round(best_bbox_err, 3),
        "volume_ratio": round(pred_vol / truth_vol, 4),
        "truth_volume_mm3": round(truth_vol, 2),
        "pred_volume_mm3": round(pred_vol, 2),
    }


class StepToBrepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_b64: str = Field(min_length=8)
    scale_xyz: tuple[float, float, float] = (1.0, 1.0, 1.0)


@app.post("/step-to-brep")
def step_to_brep(request: StepToBrepRequest) -> dict[str, Any]:
    """Read a STEP solid, optionally apply anisotropic scale, and return B-Rep + face descriptors."""
    step_bytes = _decode_step_payload(request.step_b64, "step")
    with tempfile.TemporaryDirectory() as tmp:
        step_path = Path(tmp) / "input.step"
        step_path.write_bytes(step_bytes)
        shape = Part.Shape()
        try:
            shape.read(str(step_path))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, f"Failed to read STEP: {exc}") from exc

    if shape.isNull() or float(shape.Volume) <= 1e-6:
        raise HTTPException(422, "STEP has no valid positive-volume solid")

    sx, sy, sz = (float(v) for v in request.scale_xyz)
    if sx <= 0 or sy <= 0 or sz <= 0:
        raise HTTPException(422, "scale_xyz must be strictly positive")
    if abs(sx - 1.0) > 1e-6 or abs(sy - 1.0) > 1e-6 or abs(sz - 1.0) > 1e-6:
        mat = App.Matrix()
        mat.scale(sx, sy, sz)
        shape = shape.transformGeometry(mat)

    brep_raw = shape.exportBrepToString().encode("utf-8")
    brep_zlib_b64 = base64.b64encode(zlib.compress(brep_raw)).decode("ascii")
    bb = shape.BoundBox
    return {
        "ok": True,
        "brep_zlib_b64": brep_zlib_b64,
        "brep_sha256": hashlib.sha256(brep_raw).hexdigest(),
        "bounds_mm": {
            "x": round(float(bb.XLength), 4),
            "y": round(float(bb.YLength), 4),
            "z": round(float(bb.ZLength), 4),
            "xmin": round(float(bb.XMin), 4),
            "xmax": round(float(bb.XMax), 4),
            "ymin": round(float(bb.YMin), 4),
            "ymax": round(float(bb.YMax), 4),
            "zmin": round(float(bb.ZMin), 4),
            "zmax": round(float(bb.ZMax), 4),
        },
        "volume_mm3": round(float(shape.Volume), 3),
        "solid_count": len(shape.Solids) or 1,
        "faces": _face_descriptors(shape),
    }
