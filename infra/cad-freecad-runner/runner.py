"""HTTP service for sandboxed execution of FreeCAD Part Python scripts.

No FreeCAD modules are imported at top level so unit tests can import
`_ast_gate` and the FastAPI app on a host without FreeCAD installed.
"""

from __future__ import annotations

import ast
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

MAX_CODE_LEN = 60_000
DEFAULT_TIMEOUT_S = 90.0
MIN_TIMEOUT_S = 5.0
MAX_TIMEOUT_S = 120.0
MAX_CONCURRENT_EXECUTIONS = max(1, int(os.environ.get("CAD_RUNNER_MAX_CONCURRENCY", "2")))
RESULT_PREFIX = "__RESULT__"
HARNESS_PATH = Path(__file__).resolve().parent / "harness.py"

ALLOWED_IMPORTS: frozenset[str] = frozenset({"FreeCAD", "Part", "math"})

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

FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "format",
        "__import__",
        "input",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
        "exit",
        "quit",
        "help",
        "memoryview",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "open",
        "openDocument",
        "newDocument",
        "getDocument",
        "listDocuments",
        "activeDocument",
        "ActiveDocument",
        "closeDocument",
        "loadFile",
        "load",
        "insert",
        "save",
        "saveAs",
        "restore",
        "dumpToString",
        "saveParameter",
        "export",
        "exportStep",
        "exportIges",
        "exportStl",
        "exportBrep",
        "exportBrepToString",
        "exportBrp",
        "exportBinary",
        "read",
        "write",
        "importStep",
        "importIges",
        "importBrep",
        "importBrepFromString",
        "makeWireString",
        "show",
        "setStaticValue",
        "ParamGet",
        "ConfigSet",
        "ConfigGet",
        "ConfigDump",
        "addImportType",
        "addExportType",
        "setActiveDocument",
        "getUserAppDataDir",
        "getUserCachePath",
        "getUserConfigDir",
        "getUserMacroDir",
        "getTempPath",
        "getResourceDir",
        "getLibraryDir",
        "getHelpDir",
        "getHomePath",
        "Console",
        "Qt",
        "Logger",
        "format",
        "format_map",
        "mro",
        "subclasses",
        "runFile",
        "system",
        "popen",
        "remove",
        "unlink",
        "chdir",
        "listdir",
    }
)

_EXEC_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_EXECUTIONS)

app = FastAPI(title="CAD FreeCAD Runner", version="1.0.0")


class ExecuteRequest(BaseModel):
    code: str
    timeout_s: float = Field(default=DEFAULT_TIMEOUT_S)


class ExecuteResponse(BaseModel):
    ok: bool
    error: str | None = None
    result: dict[str, Any] | None = None
    duration_s: float = 0.0
    stdout_tail: str = ""


def _ast_gate(code: str) -> list[str]:
    """Static AST allowlist/denylist check for untrusted FreeCAD Python code."""
    errors: list[str] = []
    try:
        tree = ast.parse(code, filename="<model_script>")
    except SyntaxError as exc:
        line = exc.lineno or 1
        errors.append(f"Синтаксическая ошибка в строке {line}: {exc.msg}")
        return errors

    app_aliases: set[str] = {"App", "FreeCAD"}
    part_aliases: set[str] = {"Part"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                bound = alias.asname or alias.name
                if root == "FreeCAD":
                    app_aliases.add(bound)
                elif root == "Part":
                    part_aliases.add(bound)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in ALLOWED_IMPORTS:
                    errors.append(
                        f"Строка {lineno}: импорт модуля '{alias.name}' запрещён "
                        f"(разрешены только FreeCAD, Part, math)"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                errors.append(f"Строка {lineno}: относительный импорт запрещён")
                continue
            mod = node.module or ""
            root = mod.split(".", 1)[0]
            if root not in ALLOWED_IMPORTS:
                errors.append(
                    f"Строка {lineno}: импорт из модуля '{mod}' запрещён "
                    f"(разрешены только FreeCAD, Part, math)"
                )
            elif root == "FreeCAD":
                if mod not in ("FreeCAD", "FreeCAD.Base"):
                    errors.append(f"Строка {lineno}: импорт из модуля '{mod}' запрещён в песочнице")
                    continue
                for alias in node.names:
                    if alias.name == "*" or alias.name not in ALLOWED_APP_ATTRS:
                        errors.append(
                            f"Строка {lineno}: импорт '{alias.name}' из '{mod}' запрещён в песочнице"
                        )
            elif root == "Part":
                for alias in node.names:
                    if alias.name == "*" or alias.name not in ALLOWED_PART_ATTRS:
                        errors.append(
                            f"Строка {lineno}: импорт '{alias.name}' из '{mod}' запрещён в песочнице"
                        )
            elif root == "math":
                for alias in node.names:
                    if alias.name == "*" or alias.name.startswith("_"):
                        errors.append(
                            f"Строка {lineno}: импорт '{alias.name}' из 'math' запрещён в песочнице"
                        )
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                errors.append(
                    f"Строка {lineno}: обращение к скрытому атрибуту '{node.attr}' запрещено"
                )
            elif node.attr in FORBIDDEN_ATTRS:
                errors.append(f"Строка {lineno}: вызов/атрибут '{node.attr}' запрещён в песочнице")
            elif isinstance(node.value, ast.Name) and (
                (node.value.id in app_aliases and node.attr not in ALLOWED_APP_ATTRS)
                or (node.value.id in part_aliases and node.attr not in ALLOWED_PART_ATTRS)
            ):
                errors.append(
                    f"Строка {lineno}: атрибут '{node.attr}' модуля '{node.value.id}' не разрешён в песочнице"
                )
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                errors.append(
                    f"Строка {lineno}: обращение к служебному имени '{node.id}' запрещено"
                )
            elif node.id in FORBIDDEN_NAMES:
                errors.append(f"Строка {lineno}: имя/функция '{node.id}' запрещены в песочнице")

    return errors


def _make_limits(timeout_s: float):
    """Build a preexec_fn that caps CPU, file size, and open files.

    RLIMIT_AS is intentionally omitted because OpenCascade reserves large
    virtual address space mappings that do not reflect RSS usage; memory
    is bounded by the container cgroup (`mem_limit: 2g`).
    """
    cpu_lim = max(10, int(timeout_s) + 5)

    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_lim, cpu_lim))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))

    return _apply


def _clean_env(scratch: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONUNBUFFERED": "1",
        "HOME": scratch,
        "TMPDIR": scratch,
        "LANG": "C.UTF-8",
    }
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    return env


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "max_concurrency": MAX_CONCURRENT_EXECUTIONS}


@app.post("/execute", response_model=ExecuteResponse)
def execute(req: ExecuteRequest) -> ExecuteResponse:
    t0 = time.monotonic()

    if not req.code or not req.code.strip():
        return ExecuteResponse(
            ok=False,
            error="Пустой код скрипта",
            duration_s=round(time.monotonic() - t0, 3),
        )

    if len(req.code) > MAX_CODE_LEN:
        return ExecuteResponse(
            ok=False,
            error=f"Код слишком длинный ({len(req.code)} > {MAX_CODE_LEN} символов)",
            duration_s=round(time.monotonic() - t0, 3),
        )

    gate_errors = _ast_gate(req.code)
    if gate_errors:
        return ExecuteResponse(
            ok=False,
            error="Проверка безопасности отклонила скрипт:\n" + "\n".join(gate_errors[:12]),
            duration_s=round(time.monotonic() - t0, 3),
        )

    timeout_s = max(MIN_TIMEOUT_S, min(float(req.timeout_s), MAX_TIMEOUT_S))

    if not _EXEC_SEMAPHORE.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="cad-freecad-runner занят: превышен лимит одновременных запусков FreeCAD",
            headers={"Retry-After": "2"},
        )

    try:
        with tempfile.TemporaryDirectory(prefix="fc_run_", dir="/tmp") as scratch:
            script_path = Path(scratch) / "model_script.py"
            script_path.write_text(req.code, encoding="utf-8")

            proc = subprocess.Popen(
                [sys.executable, str(HARNESS_PATH), str(script_path)],
                cwd=scratch,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                preexec_fn=_make_limits(timeout_s),  # noqa: PLW1509 — single-worker uvicorn sandbox
                env=_clean_env(scratch),
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    stdout, stderr = "", ""
                return ExecuteResponse(
                    ok=False,
                    error=f"Превышен лимит времени выполнения ({timeout_s:.0f} с)",
                    duration_s=round(time.monotonic() - t0, 3),
                    stdout_tail=(stdout or "")[-2000:],
                )
    finally:
        _EXEC_SEMAPHORE.release()

    duration_s = round(time.monotonic() - t0, 3)
    result_line: str | None = None
    non_result_lines: list[str] = []
    for line in (stdout or "").splitlines():
        if line.startswith(RESULT_PREFIX):
            result_line = line[len(RESULT_PREFIX) :]
        else:
            non_result_lines.append(line)

    stdout_tail = "\n".join(non_result_lines)[-2000:]

    if proc.returncode != 0 or result_line is None:
        err_text = (stderr or "").strip()
        if not err_text and stdout_tail:
            err_text = stdout_tail
        if not err_text:
            err_text = f"Процесс завершился с кодом {proc.returncode} без результата"
        return ExecuteResponse(
            ok=False,
            error=err_text[:4000],
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    try:
        parsed = json.loads(result_line)
    except json.JSONDecodeError as exc:
        return ExecuteResponse(
            ok=False,
            error=f"Некорректный JSON от harness: {exc}",
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return ExecuteResponse(
            ok=False,
            error=str(parsed.get("error") if isinstance(parsed, dict) else "Ошибка harness")[:4000],
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    return ExecuteResponse(
        ok=True,
        result=parsed.get("result"),
        duration_s=duration_s,
        stdout_tail=stdout_tail,
    )
