"""HTTP service for sandboxed execution of FreeCAD Part Python scripts.

No FreeCAD modules are imported at top level so unit tests can import
`_ast_gate` and the FastAPI app on a host without FreeCAD installed.
"""

from __future__ import annotations

import ast
import collections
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


# ---------------------------------------------------------------------------
# Stateful FreeCAD Session Mode (P4.1)
# ---------------------------------------------------------------------------

import contextlib
import select
import shutil
import uuid

SESSION_WORKER_PATH = Path(__file__).resolve().parent / "session_worker.py"
SESSION_TTL_S = int(os.environ.get("CAD_RUNNER_SESSION_TTL_S", "1800"))
SESSION_CPU_LIMIT_S = max(300, int(os.environ.get("CAD_RUNNER_SESSION_CPU_LIMIT_S", "900")))
_SESSION_READY_LINE = "__SESSION_READY__"
_SESSION_RESP_PREFIX = "__RESP__"
_MAX_STDERR_RING_CHUNKS = 64
_MAX_UNEXPECTED_STDOUT_LINES = 64


def _make_session_limits():
    """Build a preexec_fn applying RLIMIT_CPU/FSIZE/NOFILE to stateful session workers (R3.2)."""

    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (SESSION_CPU_LIMIT_S, SESSION_CPU_LIMIT_S))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))

    return _apply


class _LiveSession:
    def __init__(self, session_id: str, proc: subprocess.Popen[str], scratch_dir: str) -> None:
        self.session_id = session_id
        self.proc = proc
        self.scratch_dir = scratch_dir
        self.last_used = time.monotonic()
        self.lock = threading.Lock()
        # R3.1: Drain stderr continuously into a bounded ring buffer so >=64 KB of
        # OpenCascade/FreeCAD warnings never deadlock the session subprocess.
        self._stderr_lock = threading.Lock()
        self._stderr_ring: collections.deque[str] = collections.deque(
            maxlen=_MAX_STDERR_RING_CHUNKS
        )
        self._stderr_thread: threading.Thread | None = None
        self._stdout_buf = bytearray()
        if getattr(proc, "stderr", None) is not None:
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                name=f"fc-stderr-{session_id[:8]}",
                daemon=True,
            )
            self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        stream = getattr(self.proc, "stderr", None)
        if stream is None:
            return
        try:
            while True:
                chunk = stream.readline(4096)
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr_ring.append(chunk[:1024])
        except Exception:  # noqa: BLE001 — reader exits cleanly when pipe closes
            return

    def stderr_tail(self, max_chars: int = 2000) -> str:
        with self._stderr_lock:
            joined = "".join(self._stderr_ring)
        return joined[-max_chars:]

    def read_line_with_timeout(self, timeout_s: float) -> str | None:
        """Read one UTF-8 line from proc.stdout using unbuffered os.read + internal bytearray.

        Avoids the classic select() + TextIOWrapper deadlock where multiple lines arrive
        in one read and subsequent lines sit buffered in user space invisible to select().
        """
        stream = getattr(self.proc, "stdout", None)
        if stream is None:
            return None
        nl_idx = self._stdout_buf.find(b"\n")
        if nl_idx != -1:
            raw_line = bytes(self._stdout_buf[: nl_idx + 1])
            del self._stdout_buf[: nl_idx + 1]
            return raw_line.decode("utf-8", errors="replace")

        fd = stream.fileno()
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], min(0.5, remaining))
            if not ready:
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                if self._stdout_buf:
                    raw_line = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return raw_line.decode("utf-8", errors="replace")
                return None
            self._stdout_buf.extend(chunk)
            nl_idx = self._stdout_buf.find(b"\n")
            if nl_idx != -1:
                raw_line = bytes(self._stdout_buf[: nl_idx + 1])
                del self._stdout_buf[: nl_idx + 1]
                return raw_line.decode("utf-8", errors="replace")

    def read_prefixed_line(
        self,
        prefix: str,
        timeout_s: float,
        *,
        exact: bool = False,
        max_noise_lines: int = _MAX_UNEXPECTED_STDOUT_LINES,
    ) -> tuple[str | None, list[str], str]:
        """Drain stray stdout lines until a protocol-framed line arrives (R3.1)."""
        deadline = time.monotonic() + timeout_s
        noise: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, noise, "timeout"
            raw = self.read_line_with_timeout(remaining)
            if raw is None:
                return None, noise, "timeout_or_eof"
            s = raw.strip()
            if (s == prefix) if exact else s.startswith(prefix):
                return s, noise, ""
            if s:
                noise.append(s[:200])
            if len(noise) >= max_noise_lines:
                return None, noise, "too_many_unexpected_lines"

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                with contextlib.suppress(Exception):
                    self.proc.wait(timeout=3)
        finally:
            for stream_name in ("stdin", "stdout", "stderr"):
                st = getattr(self.proc, stream_name, None)
                if st is not None:
                    with contextlib.suppress(Exception):
                        st.close()
            shutil.rmtree(self.scratch_dir, ignore_errors=True)


_SESSIONS: dict[str, _LiveSession] = {}
_SESSIONS_LOCK = threading.Lock()


def _sweep_expired_sessions_locked(now: float | None = None) -> None:
    cur = time.monotonic() if now is None else now
    expired = [
        sid
        for sid, sess in _SESSIONS.items()
        if (cur - sess.last_used) > SESSION_TTL_S or sess.proc.poll() is not None
    ]
    for sid in expired:
        sess = _SESSIONS.pop(sid, None)
        if sess is not None:
            sess.close()


def _read_line_with_timeout(stream: Any, timeout_s: float) -> str | None:
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([stream], [], [], min(0.5, remaining))
        if ready:
            line = stream.readline()
            return line if line else None


def _read_prefixed_line(
    stream: Any,
    prefix: str,
    timeout_s: float,
    *,
    exact: bool = False,
    max_noise_lines: int = _MAX_UNEXPECTED_STDOUT_LINES,
) -> tuple[str | None, list[str], str]:
    """Drain stray stdout lines until a protocol-framed line arrives (R3.1)."""
    deadline = time.monotonic() + timeout_s
    noise: list[str] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, noise, "timeout"
        raw = _read_line_with_timeout(stream, remaining)
        if raw is None:
            return None, noise, "timeout_or_eof"
        s = raw.strip()
        if (s == prefix) if exact else s.startswith(prefix):
            return s, noise, ""
        if s:
            noise.append(s[:200])
        if len(noise) >= max_noise_lines:
            return None, noise, "too_many_unexpected_lines"


def _session_rpc(
    sess: _LiveSession,
    payload: dict[str, Any],
    *,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    with sess.lock:
        if sess.proc.poll() is not None or sess.proc.stdin is None or sess.proc.stdout is None:
            err_tail = sess.stderr_tail(600).strip()
            return {
                "ok": False,
                "session_closed": True,
                "error": (
                    f"Процесс сессии FreeCAD завершился: {err_tail}"
                    if err_tail
                    else "Процесс сессии FreeCAD завершился"
                ),
            }
        sess.last_used = time.monotonic()
        try:
            sess.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            sess.proc.stdin.flush()
        except Exception as exc:  # noqa: BLE001
            sess.close()
            with _SESSIONS_LOCK:
                _SESSIONS.pop(sess.session_id, None)
            return {
                "ok": False,
                "session_closed": True,
                "error": f"Ошибка записи в сессию FreeCAD: {exc}",
            }

        matched, noise, reason = sess.read_prefixed_line(
            _SESSION_RESP_PREFIX,
            timeout_s,
            exact=False,
        )
        if matched is None:
            err_tail = sess.stderr_tail(800).strip()
            sess.close()
            with _SESSIONS_LOCK:
                _SESSIONS.pop(sess.session_id, None)
            if reason == "too_many_unexpected_lines":
                detail = f"Рассинхрон stdout сессии ({len(noise)} посторонних строк: {noise[0][:120]}); сессия закрыта"
            else:
                detail = (
                    f"Превышен лимит времени выполнения шага ({timeout_s:.0f} с); сессия закрыта"
                )
            if err_tail:
                detail = f"{detail} | stderr: {err_tail[:400]}"
            return {"ok": False, "session_closed": True, "error": detail}
        try:
            return json.loads(matched[len(_SESSION_RESP_PREFIX) :])
        except json.JSONDecodeError as exc:
            sess.close()
            with _SESSIONS_LOCK:
                _SESSIONS.pop(sess.session_id, None)
            return {
                "ok": False,
                "session_closed": True,
                "error": f"Некорректный JSON от session_worker (сессия закрыта): {exc}",
            }


class SessionExecRequest(BaseModel):
    code: str
    step_name: str | None = None
    timeout_s: float = Field(default=60.0, ge=MIN_TIMEOUT_S, le=MAX_TIMEOUT_S)


class SessionUndoRequest(BaseModel):
    steps: int = Field(default=1, ge=1, le=25)


class SessionSnapshotRequest(BaseModel):
    target: str = "result"
    timeout_s: float = Field(default=60.0, ge=MIN_TIMEOUT_S, le=MAX_TIMEOUT_S)


@app.post("/session")
def create_session() -> dict[str, Any]:
    with _SESSIONS_LOCK:
        _sweep_expired_sessions_locked()
        if len(_SESSIONS) >= MAX_CONCURRENT_EXECUTIONS:
            raise HTTPException(
                status_code=429,
                detail="Превышен лимит одновременных сессий FreeCAD",
                headers={"Retry-After": "2"},
            )
        scratch = tempfile.mkdtemp(prefix="fc_sess_", dir="/tmp")
        env = _clean_env(scratch)
        env["PYTHONPATH"] = (
            f"{SESSION_WORKER_PATH.parent}:{env['PYTHONPATH']}"
            if env.get("PYTHONPATH")
            else str(SESSION_WORKER_PATH.parent)
        )
        proc = subprocess.Popen(
            [sys.executable, str(SESSION_WORKER_PATH)],
            cwd=scratch,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=_make_session_limits(),  # noqa: PLW1509 — single-worker uvicorn sandbox (R3.2)
            env=env,
        )
        sid = uuid.uuid4().hex
        sess = _LiveSession(sid, proc, scratch)
        ready, _noise, _reason = sess.read_prefixed_line(_SESSION_READY_LINE, 20.0, exact=True)
        if not ready:
            err = sess.stderr_tail(600).strip()
            sess.close()
            raise HTTPException(
                status_code=500,
                detail=f"Не удалось запустить session_worker FreeCAD: {err[:300]}",
            )
        _SESSIONS[sid] = sess
    return {"ok": True, "session_id": sid, "ttl_s": SESSION_TTL_S}


def _get_session_or_404(session_id: str) -> _LiveSession:
    with _SESSIONS_LOCK:
        _sweep_expired_sessions_locked()
        sess = _SESSIONS.get(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="Сессия FreeCAD не найдена или истекла")
        return sess


@app.post("/session/{session_id}/exec")
def session_exec(session_id: str, req: SessionExecRequest) -> dict[str, Any]:
    t0 = time.monotonic()
    sess = _get_session_or_404(session_id)
    if not req.code or not req.code.strip():
        return {"ok": False, "error": "Пустой фрагмент кода", "duration_s": 0.0}
    if len(req.code) > MAX_CODE_LEN:
        return {
            "ok": False,
            "error": f"Код слишком длинный ({len(req.code)} > {MAX_CODE_LEN} символов)",
            "duration_s": 0.0,
        }
    gate_errors = _ast_gate(req.code)
    if gate_errors:
        return {
            "ok": False,
            "error": "Проверка безопасности отклонила скрипт:\n" + "\n".join(gate_errors[:12]),
            "duration_s": round(time.monotonic() - t0, 3),
        }
    if not _EXEC_SEMAPHORE.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="cad-freecad-runner занят: превышен лимит одновременных запусков FreeCAD",
            headers={"Retry-After": "2"},
        )
    try:
        out = _session_rpc(
            sess,
            {"cmd": "exec", "code": req.code, "step_name": req.step_name},
            timeout_s=float(req.timeout_s),
        )
        out["duration_s"] = round(time.monotonic() - t0, 3)
        return out
    finally:
        _EXEC_SEMAPHORE.release()


@app.get("/session/{session_id}/objects")
def session_objects(session_id: str) -> dict[str, Any]:
    sess = _get_session_or_404(session_id)
    return _session_rpc(sess, {"cmd": "objects"}, timeout_s=15.0)


@app.post("/session/{session_id}/undo")
def session_undo(session_id: str, req: SessionUndoRequest) -> dict[str, Any]:
    sess = _get_session_or_404(session_id)
    return _session_rpc(sess, {"cmd": "undo", "steps": int(req.steps)}, timeout_s=15.0)


@app.post("/session/{session_id}/snapshot")
def session_snapshot(session_id: str, req: SessionSnapshotRequest) -> dict[str, Any]:
    t0 = time.monotonic()
    sess = _get_session_or_404(session_id)
    if not _EXEC_SEMAPHORE.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="cad-freecad-runner занят",
            headers={"Retry-After": "2"},
        )
    try:
        out = _session_rpc(
            sess,
            {"cmd": "snapshot", "target": req.target},
            timeout_s=float(req.timeout_s),
        )
        out["duration_s"] = round(time.monotonic() - t0, 3)
        return out
    finally:
        _EXEC_SEMAPHORE.release()


@app.delete("/session/{session_id}")
def delete_session(session_id: str) -> dict[str, Any]:
    with _SESSIONS_LOCK:
        sess = _SESSIONS.pop(session_id, None)
    if sess is not None:
        sess.close()
    return {"ok": True, "session_id": session_id}
