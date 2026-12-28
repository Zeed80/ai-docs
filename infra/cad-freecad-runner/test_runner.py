"""Unit tests for the cad-freecad-runner AST security gate and concurrency semaphore."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_RUNNER_PATH = Path(__file__).resolve().parent / "runner.py"
_SPEC = importlib.util.spec_from_file_location("cad_freecad_runner_mod", _RUNNER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_ast_gate = _MOD._ast_gate


def test_valid_freecad_script_passes() -> None:
    code = """
import FreeCAD as App
import Part
import math

base = Part.makeCylinder(25.0, 40.0)
hole = Part.makeCylinder(10.0, 50.0, App.Vector(0, 0, -5))
r = math.sqrt(4.0)
result = base.cut(hole)
PART = {"name": "Втулка", "r": r}
"""
    assert _ast_gate(code) == []


def test_valid_from_imports_pass() -> None:
    code = """
from FreeCAD import Vector, Placement
from Part import makeBox, makeCylinder
import math

box = makeBox(10.0, 20.0, 30.0)
cyl = makeCylinder(3.0, 30.0, Vector(5.0, 10.0, 0.0))
box.Placement = Placement()
r = math.sqrt(9.0)
result = box.cut(cyl)
"""
    assert _ast_gate(code) == []


@pytest.mark.parametrize(
    "bad_code",
    [
        "import os\nresult = None",
        "from socket import socket\nresult = None",
        "f = open('/etc/passwd')\nresult = None",
        "x = ().__class__.__bases__\nresult = None",
        "import FreeCAD as App\nApp.openDocument('/tmp/a.fcstd')",
        "import Part\nPart.read('/tmp/a.brep')",
        "import Part\ngetattr(Part, 'read')('/tmp/a.brep')",
        "m = __import__('os')\nresult = None",
        "eval('1+1')\nresult = None",
        "exec('x=1')\nresult = None",
        '"{0.__class__}".format(1)\nresult = None',
        '"{x.__class__}".format_map({"x": 1})\nresult = None',
        'format(1, "d")\nresult = None',
        "result.exportBrepToString()",
        'import Part\nPart.Shape().importBrep("/tmp/x")',
        'import Part\nPart.Shape().importBrepFromString("")',
        'import FreeCAD as App\nApp.open("/tmp/x")',
        'import Part\nPart.open("/tmp/x")',
        'import FreeCAD as App\nApp.getDocument("d")',
        "import FreeCAD as App\nApp.listDocuments()",
        "doc.save()",
        'doc.saveAs("/tmp/x")',
        "import FreeCAD as App\nApp.ConfigGet('x')",
        'import Part\nPart.makeWireString("a", "/tmp", 1.0)',
        "from FreeCAD import ParamGet\nresult = None",
        "from FreeCAD.Base import open\nresult = None",
        "from Part import read\nresult = None",
        "from FreeCAD import *\nresult = None",
        "from Part import *\nresult = None",
        "from math import *\nresult = None",
        "from math import _hidden\nresult = None",
        "import FreeCAD as fc\nfc.ActiveDocument",
    ],
)
def test_hostile_scripts_rejected(bad_code: str) -> None:
    errors = _ast_gate(bad_code)
    assert len(errors) >= 1, f"Expected AST gate to reject: {bad_code}"


def test_freecad_base_vector_allowed() -> None:
    for ok_code in (
        "import FreeCAD as App\nv = App.Base.Vector(1, 2, 3)\nresult = None",
        "from FreeCAD import Base\nv = Base.Vector(1, 2, 3)\nresult = None",
        "from FreeCAD.Base import Vector\nv = Vector(1, 2, 3)\nresult = None",
    ):
        assert _ast_gate(ok_code) == [], f"Unexpected AST gate error for: {ok_code}"


def test_concurrency_semaphore_and_health() -> None:
    client = TestClient(_MOD.app)
    acquired = 0
    try:
        for _ in range(_MOD.MAX_CONCURRENT_EXECUTIONS):
            assert _MOD._EXEC_SEMAPHORE.acquire(blocking=False)
            acquired += 1

        resp = client.post(
            "/execute",
            json={"code": "import Part\nresult = Part.makeBox(10, 10, 10)", "timeout_s": 10.0},
        )
        assert resp.status_code == 429
        assert "Retry-After" in resp.headers
    finally:
        for _ in range(acquired):
            _MOD._EXEC_SEMAPHORE.release()

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.json() == {
        "status": "ok",
        "max_concurrency": _MOD.MAX_CONCURRENT_EXECUTIONS,
    }


def test_session_ast_gate_and_limits_without_freecad() -> None:
    """Verify session endpoints enforce AST gate, 404 on unknown session, TTL sweep, and 429 cap."""
    import tempfile
    import time

    client = TestClient(_MOD.app)

    # Unknown session -> 404
    r404 = client.get("/session/nonexistent/objects")
    assert r404.status_code == 404

    class _FakeProc:
        pid = 999999
        stdin = None
        stdout = None

        def poll(self):
            return None

    # Fill _SESSIONS up to MAX_CONCURRENT_EXECUTIONS and test AST gate + 429 cap + TTL sweep
    created_sids: list[str] = []
    try:
        with _MOD._SESSIONS_LOCK:
            for i in range(_MOD.MAX_CONCURRENT_EXECUTIONS):
                sid = f"fake_sess_{i}"
                scratch = tempfile.mkdtemp(prefix="fc_test_")
                sess = _MOD._LiveSession(sid, _FakeProc(), scratch)
                _MOD._SESSIONS[sid] = sess
                created_sids.append(sid)

        # Creating another session hits 429
        r429 = client.post("/session")
        assert r429.status_code == 429
        assert "Retry-After" in r429.headers

        # Hostile fragment on an existing session is rejected by AST gate before hitting worker
        r_bad = client.post(
            f"/session/{created_sids[0]}/exec",
            json={"code": "import os\nresult = None"},
        )
        assert r_bad.status_code == 200
        assert r_bad.json()["ok"] is False
        assert "запрещ" in r_bad.json()["error"]

        # TTL expiry sweeps stale sessions cleanly
        with _MOD._SESSIONS_LOCK:
            _MOD._SESSIONS[created_sids[0]].last_used = time.monotonic() - (_MOD.SESSION_TTL_S + 10)
            _MOD._sweep_expired_sessions_locked()
            assert created_sids[0] not in _MOD._SESSIONS
    finally:
        for sid in created_sids:
            client.delete(f"/session/{sid}")


def test_r3_1_noisy_stderr_and_stdout_desync_two_sided() -> None:
    """R3.1: >256 KB stderr + stray stdout lines recover with zero shift; runaway stdout closes session."""
    import subprocess
    import sys
    import tempfile
    import time

    # 1) Positive recovery side: worker floods 300 KB stderr + prints 4 stray stdout lines per RPC
    worker_ok_code = r"""
import json, sys
sys.stdout.write("__SESSION_READY__\n")
sys.stdout.flush()
seq = 0
for raw in sys.stdin:
    req = json.loads(raw)
    if req.get("cmd") == "quit":
        break
    seq += 1
    # Write >300 KB to stderr (both newline-delimited and long chunks without newlines)
    sys.stderr.write(("OCC_WARN_" * 100 + "\n") * 200)
    sys.stderr.write("X" * 150_000)
    sys.stderr.flush()
    # Write stray non-protocol stdout noise before the framed __RESP__
    for i in range(4):
        sys.stdout.write(f"C_LEVEL_NOISE_{seq}_{i}\n")
    sys.stdout.write("__RESP__" + json.dumps({"ok": True, "seq": seq}) + "\n")
    sys.stdout.flush()
"""
    scratch = tempfile.mkdtemp(prefix="fc_r3_1_ok_")
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_ok_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    sess = _MOD._LiveSession("r3_1_ok", proc, scratch)
    try:
        ready, _noise, _reason = sess.read_prefixed_line(_MOD._SESSION_READY_LINE, 5.0, exact=True)
        assert ready == _MOD._SESSION_READY_LINE

        t0 = time.monotonic()
        r1 = _MOD._session_rpc(sess, {"cmd": "ping"}, timeout_s=5.0)
        r2 = _MOD._session_rpc(sess, {"cmd": "ping"}, timeout_s=5.0)
        assert time.monotonic() - t0 < 4.0, "stderr flood must never deadlock"
        assert r1 == {"ok": True, "seq": 1}
        assert r2 == {"ok": True, "seq": 2}
        # Give daemon stderr thread a brief moment to flush ring buffer
        time.sleep(0.05)
        assert "X" in sess.stderr_tail(2000)
    finally:
        sess.close()

    # 2) Negative side: runaway stdout garbage (>64 lines without __RESP__) closes & evicts session
    worker_bad_code = r"""
import json, sys
sys.stdout.write("__SESSION_READY__\n")
sys.stdout.flush()
for raw in sys.stdin:
    for i in range(100):
        sys.stdout.write(f"GARBAGE_{i}\n")
    sys.stdout.flush()
"""
    scratch_bad = tempfile.mkdtemp(prefix="fc_r3_1_bad_")
    proc_bad = subprocess.Popen(
        [sys.executable, "-c", worker_bad_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    sess_bad = _MOD._LiveSession("r3_1_bad", proc_bad, scratch_bad)
    with _MOD._SESSIONS_LOCK:
        _MOD._SESSIONS["r3_1_bad"] = sess_bad
    try:
        ready_b, _, _ = sess_bad.read_prefixed_line(_MOD._SESSION_READY_LINE, 5.0, exact=True)
        assert ready_b == _MOD._SESSION_READY_LINE
        r_bad = _MOD._session_rpc(sess_bad, {"cmd": "ping"}, timeout_s=5.0)
        assert r_bad["ok"] is False
        assert r_bad.get("session_closed") is True
        with _MOD._SESSIONS_LOCK:
            assert "r3_1_bad" not in _MOD._SESSIONS
    finally:
        sess_bad.close()


def test_r3_2_session_preexec_rlimits_applied() -> None:
    """R3.2: Session worker preexec_fn enforces RLIMIT_CPU, RLIMIT_FSIZE (64 MiB), RLIMIT_NOFILE (128)."""
    import json
    import subprocess
    import sys

    probe = r"""
import json, resource
print(json.dumps({
    "cpu": resource.getrlimit(resource.RLIMIT_CPU),
    "fsize": resource.getrlimit(resource.RLIMIT_FSIZE),
    "nofile": resource.getrlimit(resource.RLIMIT_NOFILE),
}))
"""
    out = subprocess.check_output(
        [sys.executable, "-c", probe],
        preexec_fn=_MOD._make_session_limits(),
        text=True,
        timeout=5.0,
    )
    lims = json.loads(out)
    assert lims["cpu"][0] >= 300 and lims["cpu"][0] == lims["cpu"][1]
    assert lims["fsize"] == [64 * 1024 * 1024, 64 * 1024 * 1024]
    assert lims["nofile"] == [128, 128]
