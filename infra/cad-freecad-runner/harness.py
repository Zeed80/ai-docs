"""Subprocess execution harness for untrusted FreeCAD Part scripts.

Runs inside the isolated `cad-freecad-runner` container, executes a single
script with restricted builtins, validates that `result` is one valid solid,
extracts geometric measurements, compresses BREP with zlib+base64, and emits
a single `__RESULT__<json>` line on stdout.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sys
import traceback
import zlib
from pathlib import Path
from typing import Any

import FreeCAD as App
import Part
import PartEnums
from FreeCAD import Matrix, Placement, Rotation, Vector

RESULT_PREFIX = "__RESULT__"
MAX_COMPRESSED_BREP_BYTES = 12 * 1024 * 1024
MAX_META_JSON_BYTES = 64 * 1024
ALLOWED_IMPORT_ROOTS = frozenset({"FreeCAD", "Part", "PartEnums", "math"})

ALLOWED_PART_ENUMS_ATTRS: frozenset[str] = frozenset(
    {
        "FillingStyle",
        "HLRBRep_TypeOfResultingEdge",
        "JoinType",
        "Orientation",
        "Shape",
        "ShapeEnum",
        "SingleShapeCompoundCreationPolicy",
    }
)

ALLOWED_BASE_ATTRS: frozenset[str] = frozenset(
    {"Axis", "BoundBox", "Matrix", "Placement", "Rotation", "Vector"}
)

ALLOWED_APP_ATTRS: frozenset[str] = frozenset(
    {"Axis", "Base", "BoundBox", "Matrix", "Placement", "Rotation", "Vector"}
)

ALLOWED_PART_ATTRS: frozenset[str] = frozenset(
    {
        "Arc",
        "ArcOfCircle",
        "ArcOfConic",
        "ArcOfEllipse",
        "ArcOfHyperbola",
        "ArcOfParabola",
        "BRepFeat",
        "BRepOffsetAPI",
        "BSplineCurve",
        "BSplineSurface",
        "BezierCurve",
        "BezierSurface",
        "ChFi2d",
        "Circle",
        "CompSolid",
        "Compound",
        "Cone",
        "Conic",
        "Cylinder",
        "Edge",
        "Ellipse",
        "Face",
        "Geom2d",
        "GeomPlate",
        "Hyperbola",
        "Line",
        "LineSegment",
        "OCCConstructionError",
        "OCCDimensionError",
        "OCCDomainError",
        "OCCError",
        "OCCRangeError",
        "OCC_VERSION",
        "OffsetCurve",
        "OffsetSurface",
        "Parabola",
        "Plane",
        "PlateSurface",
        "Point",
        "Precision",
        "RectangularTrimmedSurface",
        "Shape",
        "ShapeFix",
        "ShapeUpgrade",
        "Shell",
        "Solid",
        "Sphere",
        "SurfaceOfExtrusion",
        "SurfaceOfRevolution",
        "Toroid",
        "Vertex",
        "Wire",
        "cast_to_shape",
        "getFacets",
        "getSortedClusters",
        "makeBox",
        "makeCircle",
        "makeCompound",
        "makeCone",
        "makeCylinder",
        "makeFace",
        "makeFilledFace",
        "makeFilledSurface",
        "makeHelix",
        "makeLine",
        "makeLoft",
        "makeLongHelix",
        "makePlane",
        "makePolygon",
        "makeRevolution",
        "makeRuledSurface",
        "makeShell",
        "makeShellFromWires",
        "makeSolid",
        "makeSphere",
        "makeSplitShape",
        "makeSweepSurface",
        "makeThread",
        "makeTorus",
        "makeTube",
        "makeWedge",
        "sortEdges",
    }
)


class _ReadOnlyModuleProxy:
    """Read-only proxy exposing only allowlisted module attributes."""

    __slots__ = ("_allowed", "_name", "_overrides", "_target")

    def __init__(
        self,
        name: str,
        target: Any,
        allowed: frozenset[str],
        overrides: dict[str, Any] | None = None,
    ) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_allowed", allowed)
        object.__setattr__(self, "_overrides", dict(overrides or {}))

    def __getattr__(self, name: str) -> Any:
        allowed = object.__getattribute__(self, "_allowed")
        mod_name = object.__getattribute__(self, "_name")
        if name not in allowed:
            raise AttributeError(
                f"Attribute '{name}' is not allowed on '{mod_name}' in CAD sandbox"
            )
        overrides = object.__getattribute__(self, "_overrides")
        if name in overrides:
            return overrides[name]
        return getattr(object.__getattribute__(self, "_target"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        mod_name = object.__getattribute__(self, "_name")
        raise AttributeError(f"Cannot modify attribute '{name}' on read-only module '{mod_name}'")

    def __delattr__(self, name: str) -> None:
        mod_name = object.__getattribute__(self, "_name")
        raise AttributeError(f"Cannot delete attribute '{name}' on read-only module '{mod_name}'")

    def __dir__(self) -> list[str]:
        return sorted(object.__getattribute__(self, "_allowed"))


_SAFE_BASE = _ReadOnlyModuleProxy("FreeCAD.Base", App.Base, ALLOWED_BASE_ATTRS)
_SAFE_APP = _ReadOnlyModuleProxy("FreeCAD", App, ALLOWED_APP_ATTRS, {"Base": _SAFE_BASE})
_SAFE_PART = _ReadOnlyModuleProxy("Part", Part, ALLOWED_PART_ATTRS)
_SAFE_PART_ENUMS = _ReadOnlyModuleProxy("PartEnums", PartEnums, ALLOWED_PART_ENUMS_ATTRS)


def _safe_import(
    name: str,
    globals_: dict[str, Any] | None = None,
    locals_: dict[str, Any] | None = None,
    fromlist: tuple[str, ...] = (),
    level: int = 0,
):
    if level != 0:
        raise ImportError("Relative imports are not allowed")
    root = name.split(".", 1)[0]
    if root not in ALLOWED_IMPORT_ROOTS:
        raise ImportError(f"Import of '{name}' is not allowed in CAD sandbox")
    if name == "FreeCAD.Base":
        return _SAFE_BASE if fromlist else _SAFE_APP
    if root == "FreeCAD":
        return _SAFE_APP
    if root == "Part":
        return _SAFE_PART
    if root == "PartEnums":
        return _SAFE_PART_ENUMS
    if root == "math":
        return math
    raise ImportError(f"Import of '{name}' is not allowed")


def _safe_builtins() -> dict[str, Any]:
    return {
        "__import__": _safe_import,
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "bytearray": bytearray,
        "bytes": bytes,
        "complex": complex,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "frozenset": frozenset,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "iter": iter,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "object": object,
        "pow": pow,
        "print": print,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "type": type,
        "zip": zip,
        "AssertionError": AssertionError,
        "Exception": Exception,
        "IndexError": IndexError,
        "KeyError": KeyError,
        "RuntimeError": RuntimeError,
        "StopIteration": StopIteration,
        "TypeError": TypeError,
        "ValueError": ValueError,
        "ZeroDivisionError": ZeroDivisionError,
    }


def _sanitize_json(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item, depth + 1) for item in value[:200]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 200:
                break
            out[str(k)] = _sanitize_json(v, depth + 1)
        return out
    return str(value)


def _extract_meta(ns: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    part_raw = ns.get("PART")
    pmi_raw = ns.get("PMI")
    part_meta = _sanitize_json(part_raw) if isinstance(part_raw, dict) else None
    pmi_meta = _sanitize_json(pmi_raw) if isinstance(pmi_raw, dict) else None
    combined = json.dumps({"part": part_meta, "pmi": pmi_meta}, ensure_ascii=False)
    if len(combined.encode("utf-8")) > MAX_META_JSON_BYTES:
        return None, None
    return part_meta, pmi_meta


def _normalize_solid(result: Any) -> Part.Shape:
    if not isinstance(result, Part.Shape):
        raise TypeError(
            "Переменная `result` должна быть экземпляром Part.Shape "
            f"(получено: {type(result).__name__})"
        )

    solids = list(result.Solids)
    if len(solids) == 0:
        raise ValueError("Результат `result` не содержит твёрдых тел (result.Solids пуст)")

    if len(solids) > 1:
        try:
            fused = solids[0].fuse(solids[1:])
            try:
                fused = fused.removeSplitter()
            except Exception:  # noqa: BLE001, S110
                pass
            fused_solids = list(fused.Solids)
        except Exception as exc:
            raise ValueError(
                f"Результат содержит {len(solids)} тел и не объединяется fuse(): {exc}"
            ) from exc
        if len(fused_solids) != 1:
            raise ValueError(
                f"Результат содержит {len(fused_solids)} несвязных тел; "
                "деталь должна быть одним связным твёрдым телом"
            )
        shape = fused_solids[0]
    else:
        shape = solids[0]

    if not shape.isValid():
        try:
            shape.fix(1e-4, 1e-4, 1e-4)
        except Exception:  # noqa: BLE001, S110
            pass

    if not shape.isValid():
        raise ValueError("Итоговое твёрдое тело невалидно (isValid() == False после fix)")

    vol = float(shape.Volume)
    if not math.isfinite(vol) or vol <= 0.0:
        raise ValueError(f"Итоговое твёрдое тело имеет некорректный объём ({vol})")

    return shape


def _measure_shape(shape: Part.Shape) -> dict[str, Any]:
    bb = shape.BoundBox
    cyl_diams: set[float] = set()
    inner_cyl_diams: set[float] = set()
    planes_x: set[float] = set()
    planes_y: set[float] = set()
    planes_z: set[float] = set()
    faces_detail: list[dict[str, Any]] = []

    for f_idx, face in enumerate(shape.Faces):
        surf = face.Surface
        sname = type(surf).__name__
        f_bb = face.BoundBox
        f_center = face.CenterOfMass
        f_info: dict[str, Any] = {
            "index": f_idx,
            "type": sname,
            "center": [
                round(float(f_center.x), 2),
                round(float(f_center.y), 2),
                round(float(f_center.z), 2),
            ],
            "bbox": [
                round(float(f_bb.XMin), 2),
                round(float(f_bb.YMin), 2),
                round(float(f_bb.ZMin), 2),
                round(float(f_bb.XMax), 2),
                round(float(f_bb.YMax), 2),
                round(float(f_bb.ZMax), 2),
            ],
        }
        if sname == "Cylinder":
            diam = round(2.0 * float(surf.Radius), 2)
            cyl_diams.add(diam)
            f_info["diameter_mm"] = diam
            is_inner = False
            try:
                u0, u1, v0, v1 = face.ParameterRange
                um = 0.5 * (u0 + u1)
                vm = 0.5 * (v0 + v1)
                p = face.valueAt(um, vm)
                n = face.normalAt(um, vm)
                center = surf.Center
                axis = surf.Axis
                f_info["axis"] = [
                    round(float(axis.x), 3),
                    round(float(axis.y), 3),
                    round(float(axis.z), 3),
                ]
                proj = center + axis * ((p - center).dot(axis))
                rad = p - proj
                if n.dot(rad) < 0.0:
                    inner_cyl_diams.add(diam)
                    is_inner = True
            except Exception:  # noqa: BLE001, S110
                pass
            f_info["internal"] = is_inner
        elif sname == "Plane":
            try:
                n = surf.Axis
                c = face.CenterOfMass
                f_info["axis"] = [round(float(n.x), 3), round(float(n.y), 3), round(float(n.z), 3)]
                if abs(n.x) > 0.999:
                    planes_x.add(round(float(c.x), 2))
                elif abs(n.y) > 0.999:
                    planes_y.add(round(float(c.y), 2))
                elif abs(n.z) > 0.999:
                    planes_z.add(round(float(c.z), 2))
            except Exception:  # noqa: BLE001, S110
                pass
        if len(faces_detail) < 80:
            faces_detail.append(f_info)

    return {
        "bbox": {
            "xmin": round(float(bb.XMin), 3),
            "xmax": round(float(bb.XMax), 3),
            "ymin": round(float(bb.YMin), 3),
            "ymax": round(float(bb.YMax), 3),
            "zmin": round(float(bb.ZMin), 3),
            "zmax": round(float(bb.ZMax), 3),
            "x": round(float(bb.XLength), 3),
            "y": round(float(bb.YLength), 3),
            "z": round(float(bb.ZLength), 3),
        },
        "volume_mm3": round(float(shape.Volume), 3),
        "area_mm2": round(float(shape.Area), 3),
        "faces": len(shape.Faces),
        "edges": len(shape.Edges),
        "cylinder_diameters_mm": sorted(cyl_diams)[:60],
        "inner_cylinder_diameters_mm": sorted(inner_cyl_diams)[:60],
        "planar_levels_mm": {
            "x": sorted(planes_x)[:40],
            "y": sorted(planes_y)[:40],
            "z": sorted(planes_z)[:40],
        },
        "faces_detail": faces_detail,
    }


def _format_user_traceback(exc: BaseException) -> str:
    tb = traceback.extract_tb(exc.__traceback__)
    user_frames = [frame for frame in tb if frame.filename == "<model_script>"]
    lines: list[str] = []
    if user_frames:
        lines.append("Traceback (<model_script>):")
        for frame in user_frames:
            lines.append(f'  File "<model_script>", line {frame.lineno}, in {frame.name}')
            if frame.line:
                lines.append(f"    {frame.line}")
    lines.append(f"{type(exc).__name__}: {exc}")
    return "\n".join(lines)


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: harness.py <script_path>\n")
        sys.stderr.flush()
        return 1

    script_path = Path(sys.argv[1])
    code = script_path.read_text(encoding="utf-8")

    def _step_marker(name: str = "") -> None:
        return None

    ns: dict[str, Any] = {
        "__builtins__": _safe_builtins(),
        "App": _SAFE_APP,
        "FreeCAD": _SAFE_APP,
        "Base": _SAFE_BASE,
        "Part": _SAFE_PART,
        "math": math,
        "Vector": Vector,
        "Placement": Placement,
        "Rotation": Rotation,
        "Matrix": Matrix,
        "STEP": _step_marker,
    }

    try:
        compiled = compile(code, "<model_script>", "exec")
        exec(compiled, ns)  # noqa: S102 — sandboxed harness intentionally runs validated code
    except BaseException as exc:  # noqa: BLE001
        sys.stderr.write(_format_user_traceback(exc) + "\n")
        sys.stderr.flush()
        return 1

    if "result" not in ns:
        sys.stderr.write("Скрипт не задал переменную `result` (Part.Shape)\n")
        sys.stderr.flush()
        return 1

    try:
        shape = _normalize_solid(ns["result"])
        measurements = _measure_shape(shape)
        brep_raw = shape.exportBrepToString()
        brep_bytes = brep_raw.encode("utf-8") if isinstance(brep_raw, str) else bytes(brep_raw)
        brep_sha256 = hashlib.sha256(brep_bytes).hexdigest()
        compressed = zlib.compress(brep_bytes, level=6)
        if len(compressed) > MAX_COMPRESSED_BREP_BYTES:
            raise ValueError(
                f"Сжатый BREP превышает лимит ({len(compressed)} > {MAX_COMPRESSED_BREP_BYTES} байт)"
            )
        brep_zlib_b64 = base64.b64encode(compressed).decode("ascii")
        part_meta, pmi_meta = _extract_meta(ns)
    except BaseException as exc:  # noqa: BLE001
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        sys.stderr.flush()
        return 1

    payload = {
        "ok": True,
        "result": {
            "brep_zlib_b64": brep_zlib_b64,
            "brep_sha256": brep_sha256,
            "brep_size_bytes": len(brep_bytes),
            "measurements": measurements,
            "part_meta": part_meta,
            "pmi_meta": pmi_meta,
        },
    }
    sys.stdout.write(RESULT_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
