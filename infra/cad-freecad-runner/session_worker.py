"""Persistent stateful FreeCAD Part session worker inside `cad-freecad-runner`.

Speaks line-delimited JSON on stdin/stdout using the exact same sandboxed builtins
and read-only module proxies as `harness.py`. Supports incremental `exec`,
atomic rollback on failure, `objects` inspection, `undo`, and `snapshot`.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import gc
import hashlib
import io
import json
import math
import os
import resource
import sys
import zlib
from dataclasses import dataclass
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
MAX_UNDO_BYTES = int(os.environ.get("CAD_RUNNER_MAX_UNDO_BYTES", str(256 * 1024 * 1024)))
MAX_SESSION_RSS_KB = int(os.environ.get("CAD_RUNNER_MAX_SESSION_RSS_KB", "1400000"))
_PAGE_SIZE_KB = max(1, int(os.sysconf("SC_PAGE_SIZE")) // 1024)


@dataclass
class _UndoDelta:
    """Incremental undo entry storing ONLY variables modified or deleted by a step (R3.4)."""

    prev_steps: list[dict[str, Any]]
    added_keys: set[str]
    previous_values: dict[str, Any]
    est_bytes: int


def _current_rss_kb() -> int:
    """Read live resident set size (RSS) in KiB from /proc/self/statm (R3.2)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            parts = fh.read().split()
        if len(parts) >= 2:
            return int(parts[1]) * _PAGE_SIZE_KB
    except OSError:
        pass
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _shape_signature(val: Any) -> tuple[Any, ...]:
    """Lightweight fingerprint to detect whether a Part.Shape was rebound or mutated in-place."""
    if isinstance(val, Part.Shape):
        try:
            bb = val.BoundBox
            mat = tuple(round(float(x), 5) for x in val.Placement.Matrix.A)
            return (
                "shape",
                id(val),
                str(getattr(val, "ShapeType", "")),
                len(getattr(val, "Solids", [])),
                len(getattr(val, "Faces", [])),
                len(getattr(val, "Edges", [])),
                mat,
                round(float(bb.XMin), 4),
                round(float(bb.YMin), 4),
                round(float(bb.ZMin), 4),
                round(float(bb.XMax), 4),
                round(float(bb.YMax), 4),
                round(float(bb.ZMax), 4),
            )
        except Exception:  # noqa: BLE001
            return ("shape", id(val), "degenerate")
    return ("val", type(val).__name__, id(val))


def _estimate_var_bytes(val: Any) -> int:
    """Fast O(1) memory estimate for undo stack byte budget (R3.4)."""
    if isinstance(val, Part.Shape):
        try:
            return (
                4096
                + len(getattr(val, "Faces", [])) * 2048
                + len(getattr(val, "Edges", [])) * 512
                + len(getattr(val, "Vertices", [])) * 128
            )
        except Exception:  # noqa: BLE001
            return 8192
    try:
        return min(16 * 1024 * 1024, max(64, len(repr(val))))
    except Exception:  # noqa: BLE001
        return 256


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
    # R3.1: Duplicate stdout fd for JSON protocol framing and redirect fd 1 to /dev/null
    # so C-level FreeCAD/OpenCascade stdout prints NEVER corrupt the RPC channel.
    proto_fd = os.dup(1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)

    def _emit(line_text: str) -> None:
        proto_out.write(line_text + "\n")
        proto_out.flush()

    ns = _fresh_ns()
    accepted_steps: list[dict[str, Any]] = []
    undo_stack: list[_UndoDelta] = []

    _emit(READY_LINE)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"ok": False, "error": f"Invalid JSON request: {exc}"}
            _emit(RESP_PREFIX + json.dumps(resp, ensure_ascii=False))
            continue

        cmd = str(req.get("cmd") or "")
        if cmd == "quit":
            break

        rss_kb = _current_rss_kb()
        if rss_kb > MAX_SESSION_RSS_KB and cmd in ("exec", "snapshot"):
            # Trim undo history and collect garbage before rejecting (R3.2 + R3.4)
            while len(undo_stack) > 1 and rss_kb > MAX_SESSION_RSS_KB:
                del undo_stack[0]
                gc.collect()
                rss_kb = _current_rss_kb()
            if rss_kb > MAX_SESSION_RSS_KB:
                gc.collect()
                rss_kb = _current_rss_kb()
            if rss_kb > MAX_SESSION_RSS_KB:
                resp = {
                    "ok": False,
                    "error": f"Превышен лимит памяти сессии FreeCAD ({rss_kb} > {MAX_SESSION_RSS_KB} КБ)",
                    "rss_kb": rss_kb,
                }
                _emit(RESP_PREFIX + json.dumps(resp, ensure_ascii=False))
                continue

        if cmd == "objects":
            resp = {
                "ok": True,
                "objects": _list_objects(ns),
                "step_count": len(accepted_steps),
                "assembled_script": _assemble_script(accepted_steps),
                "rss_kb": rss_kb,
                "undo_depth": len(undo_stack),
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
                for _ in range(pop_n):
                    delta = undo_stack.pop()
                    for k in delta.added_keys:
                        ns.pop(k, None)
                    for k, old_v in delta.previous_values.items():
                        ns[k] = (
                            old_v.copy() if isinstance(old_v, Part.Shape) else copy.deepcopy(old_v)
                        )
                    accepted_steps = list(delta.prev_steps)
                gc.collect()
                result_meas_undo: dict[str, Any] | None = None
                if "result" in ns and isinstance(ns["result"], Part.Shape):
                    try:
                        norm_u = _normalize_solid(ns["result"])
                        result_meas_undo = _measure_shape(norm_u)
                    except Exception:  # noqa: BLE001
                        result_meas_undo = None
                resp = {
                    "ok": True,
                    "undone": pop_n,
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                    "result_measurements": result_meas_undo,
                    "assembled_script": _assemble_script(accepted_steps),
                    "undo_depth": len(undo_stack),
                    "undo_est_bytes": sum(d.est_bytes for d in undo_stack),
                }
        elif cmd == "exec":
            code = str(req.get("code") or "")
            step_name = req.get("step_name")
            pre_snap = _clone_user_vars(ns)
            pre_sigs = {k: _shape_signature(ns[k]) for k in pre_snap}
            pre_steps = list(accepted_steps)
            buf = io.StringIO()
            result_meas: dict[str, Any] | None = None
            try:
                compiled = compile(code, "<model_script>", "exec")
                with contextlib.redirect_stdout(buf):
                    exec(compiled, ns)  # noqa: S102 — AST-validated sandboxed code
                # R3.3: Validate `result` solid immediately when assigned so disconnected/invalid
                # shapes roll back atomically instead of polluting accepted_steps.
                if "result" in ns and ns["result"] is not None:
                    norm = _normalize_solid(ns["result"])
                    result_meas = _measure_shape(norm)
            except BaseException as exc:  # noqa: BLE001
                _restore_user_vars(ns, pre_snap)
                del pre_snap
                resp = {
                    "ok": False,
                    "error": _format_user_traceback(exc),
                    "stdout_tail": buf.getvalue()[-2000:],
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                }
            else:
                # R3.4: Store ONLY modified/deleted variables in undo delta; drop untouched copies.
                post_user_keys = {k for k in ns if k not in _BASE_KEYS and not k.startswith("_")}
                added_keys = post_user_keys - set(pre_snap.keys())
                previous_values: dict[str, Any] = {}
                for k, old_copy in pre_snap.items():
                    if k not in post_user_keys:
                        previous_values[k] = old_copy
                    elif isinstance(ns[k], Part.Shape):
                        if _shape_signature(ns[k]) != pre_sigs[k]:
                            previous_values[k] = old_copy
                    else:
                        if ns[k] != old_copy:
                            previous_values[k] = old_copy
                del pre_snap

                est_bytes = max(
                    512,
                    sum(_estimate_var_bytes(v) for v in previous_values.values())
                    + len(added_keys) * 64,
                )
                undo_stack.append(
                    _UndoDelta(
                        prev_steps=pre_steps,
                        added_keys=added_keys,
                        previous_values=previous_values,
                        est_bytes=est_bytes,
                    )
                )
                while len(undo_stack) > MAX_UNDO_DEPTH:
                    del undo_stack[0]
                while len(undo_stack) > 1 and sum(d.est_bytes for d in undo_stack) > MAX_UNDO_BYTES:
                    del undo_stack[0]
                post_rss_kb = _current_rss_kb()
                if post_rss_kb > int(0.80 * MAX_SESSION_RSS_KB) and len(undo_stack) > 1:
                    while len(undo_stack) > 1 and post_rss_kb > int(0.80 * MAX_SESSION_RSS_KB):
                        del undo_stack[0]
                        gc.collect()
                        post_rss_kb = _current_rss_kb()

                accepted_steps.append({"step_name": step_name, "code": code})
                resp = {
                    "ok": True,
                    "objects": _list_objects(ns),
                    "step_count": len(accepted_steps),
                    "result_measurements": result_meas,
                    "assembled_script": _assemble_script(accepted_steps),
                    "stdout_tail": buf.getvalue()[-2000:],
                    "rss_kb": post_rss_kb,
                    "undo_depth": len(undo_stack),
                    "undo_saved_vars": len(previous_values),
                    "undo_est_bytes": sum(d.est_bytes for d in undo_stack),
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

        _emit(RESP_PREFIX + json.dumps(resp, ensure_ascii=False))

    proto_out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
