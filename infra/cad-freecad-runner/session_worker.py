"""Persistent stateful FreeCAD Part session worker inside `cad-freecad-runner`.

Speaks line-delimited JSON on stdin/stdout using the exact same sandboxed builtins
and read-only module proxies as `harness.py`. Supports incremental `exec`,
atomic rollback on failure, `objects` inspection, `undo`, and `snapshot`.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import io
import json
import math
import os
import resource
import sys
import zlib
from typing import Any

import FreeCAD  # noqa: F401 — MUST precede `import Part` (FreeCAD 1.x segfaults otherwise)

import Part  # isort: skip
from FreeCAD import Matrix, Placement, Rotation, Vector  # isort: skip
from harness import (
    _SAFE_APP,
    _SAFE_BASE,
    _SAFE_PART,
    MAX_COMPRESSED_BREP_BYTES,
    _extract_meta,
    _format_user_traceback,
    _measure_shape,
    _normalize_solid,
    _safe_builtins,
)

READY_LINE = "__SESSION_READY__"
RESP_PREFIX = "__RESP__"
MAX_UNDO_DEPTH = 25
MAX_SESSION_RSS_KB = int(os.environ.get("CAD_RUNNER_MAX_SESSION_RSS_KB", "1400000"))

_BASE_KEYS = frozenset(
    {
        "__builtins__",
        "App",
        "FreeCAD",
        "Base",
        "Part",
        "math",
        "Vector",
        "Placement",
        "Rotation",
        "Matrix",
        "STEP",
    }
)


def _step_marker(name: str = "") -> None:
    return None


def _fresh_ns() -> dict[str, Any]:
    return {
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


def _clone_user_vars(ns: dict[str, Any]) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for k, v in ns.items():
        if k in _BASE_KEYS or k.startswith("_"):
            continue
        if isinstance(v, Part.Shape):
            try:
                snap[k] = v.copy()
            except Exception:  # noqa: BLE001
                snap[k] = v
        elif isinstance(v, (int, float, str, bool, type(None))):
            snap[k] = v
        elif isinstance(v, (dict, list, tuple)):
            try:
                snap[k] = copy.deepcopy(v)
            except Exception:  # noqa: BLE001
                snap[k] = v
        else:
            snap[k] = v
    return snap


def _restore_user_vars(ns: dict[str, Any], snap: dict[str, Any]) -> None:
    for k in list(ns.keys()):
        if k not in _BASE_KEYS:
            del ns[k]
    for k, v in snap.items():
        ns[k] = v.copy() if isinstance(v, Part.Shape) else v


def _list_objects(ns: dict[str, Any]) -> list[dict[str, Any]]:
    objs: list[dict[str, Any]] = []
    for k in sorted(ns.keys()):
        if k in _BASE_KEYS or k.startswith("_"):
            continue
        v = ns[k]
        if not isinstance(v, Part.Shape):
            continue
        try:
            bb = v.BoundBox
            bbox = {
                "xmin": round(float(bb.XMin), 3),
                "xmax": round(float(bb.XMax), 3),
                "ymin": round(float(bb.YMin), 3),
                "ymax": round(float(bb.YMax), 3),
                "zmin": round(float(bb.ZMin), 3),
                "zmax": round(float(bb.ZMax), 3),
                "x": round(float(bb.XLength), 3),
                "y": round(float(bb.YLength), 3),
                "z": round(float(bb.ZLength), 3),
            }
        except Exception:  # noqa: BLE001
            bbox = {}
        try:
            vol = round(float(v.Volume), 3)
        except Exception:  # noqa: BLE001
            vol = 0.0
        objs.append(
            {
                "name": k,
                "shape_type": str(getattr(v, "ShapeType", "Shape")),
                "solids": len(getattr(v, "Solids", [])),
                "faces": len(getattr(v, "Faces", [])),
                "edges": len(getattr(v, "Edges", [])),
                "is_valid": bool(v.isValid()),
                "volume_mm3": vol,
                "bbox": bbox,
            }
        )
    return objs


def _assemble_script(steps: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for idx, st in enumerate(steps, start=1):
        sname = st.get("step_name") or f"step_{idx}"
        code = str(st.get("code") or "").rstrip()
        parts.append(f'# STEP("{sname}")\n{code}')
    return "\n\n".join(parts)


def main() -> int:
    ns = _fresh_ns()
    accepted_steps: list[dict[str, Any]] = []
    undo_stack: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []

    sys.stdout.write(READY_LINE + "\n")
    sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"ok": False, "error": f"Invalid JSON request: {exc}"}
            sys.stdout.write(RESP_PREFIX + json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        cmd = str(req.get("cmd") or "")
        if cmd == "quit":
            break

        rss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if rss_kb > MAX_SESSION_RSS_KB and cmd in ("exec", "snapshot"):
            resp = {
                "ok": False,
                "error": f"Превышен лимит памяти сессии FreeCAD ({rss_kb} > {MAX_SESSION_RSS_KB} КБ)",
            }
            sys.stdout.write(RESP_PREFIX + json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if cmd == "objects":
            resp = {
                "ok": True,
                "objects": _list_objects(ns),
                "step_count": len(accepted_steps),
                "assembled_script": _assemble_script(accepted_steps),
            }
        elif cmd == "undo":
            n = max(1, int(req.get("steps") or 1))
            if not undo_stack:
                resp = {
                    "ok": False,
                    "error": "Нет шагов для отката (undo stack пуст)",
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                }
            else:
                pop_n = min(n, len(undo_stack))
                prev_steps, prev_snap = undo_stack[-pop_n]
                del undo_stack[-pop_n:]
                accepted_steps = list(prev_steps)
                _restore_user_vars(ns, prev_snap)
                resp = {
                    "ok": True,
                    "undone": pop_n,
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                    "assembled_script": _assemble_script(accepted_steps),
                }
        elif cmd == "exec":
            code = str(req.get("code") or "")
            step_name = req.get("step_name")
            pre_snap = _clone_user_vars(ns)
            pre_steps = list(accepted_steps)
            buf = io.StringIO()
            try:
                compiled = compile(code, "<model_script>", "exec")
                with contextlib.redirect_stdout(buf):
                    exec(compiled, ns)  # noqa: S102 — AST-validated sandboxed code
            except BaseException as exc:  # noqa: BLE001
                _restore_user_vars(ns, pre_snap)
                resp = {
                    "ok": False,
                    "error": _format_user_traceback(exc),
                    "stdout_tail": buf.getvalue()[-2000:],
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                }
            else:
                undo_stack.append((pre_steps, pre_snap))
                if len(undo_stack) > MAX_UNDO_DEPTH:
                    del undo_stack[0]
                accepted_steps.append({"step_name": step_name, "code": code})
                result_meas: dict[str, Any] | None = None
                if "result" in ns and isinstance(ns["result"], Part.Shape):
                    try:
                        norm = _normalize_solid(ns["result"])
                        result_meas = _measure_shape(norm)
                    except Exception:  # noqa: BLE001
                        result_meas = None
                resp = {
                    "ok": True,
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                    "result_measurements": result_meas,
                    "assembled_script": _assemble_script(accepted_steps),
                    "stdout_tail": buf.getvalue()[-2000:],
                }
        elif cmd == "snapshot":
            target = str(req.get("target") or "result")
            if target not in ns:
                resp = {"ok": False, "error": f"Переменная `{target}` не задана в сессии"}
            else:
                try:
                    shape = _normalize_solid(ns[target])
                    measurements = _measure_shape(shape)
                    brep_raw = shape.exportBrepToString()
                    brep_bytes = (
                        brep_raw.encode("utf-8") if isinstance(brep_raw, str) else bytes(brep_raw)
                    )
                    brep_sha256 = hashlib.sha256(brep_bytes).hexdigest()
                    compressed = zlib.compress(brep_bytes, level=6)
                    if len(compressed) > MAX_COMPRESSED_BREP_BYTES:
                        raise ValueError(
                            f"Сжатый BREP превышает лимит ({len(compressed)} > {MAX_COMPRESSED_BREP_BYTES} байт)"
                        )
                    brep_zlib_b64 = base64.b64encode(compressed).decode("ascii")
                    part_meta, pmi_meta = _extract_meta(ns)
                    resp = {
                        "ok": True,
                        "result": {
                            "brep_zlib_b64": brep_zlib_b64,
                            "brep_sha256": brep_sha256,
                            "brep_size_bytes": len(brep_bytes),
                            "measurements": measurements,
                            "part_meta": part_meta,
                            "pmi_meta": pmi_meta,
                        },
                        "assembled_script": _assemble_script(accepted_steps),
                        "step_count": len(accepted_steps),
                    }
                except BaseException as exc:  # noqa: BLE001
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            resp = {"ok": False, "error": f"Unknown session command: {cmd!r}"}

        sys.stdout.write(RESP_PREFIX + json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
