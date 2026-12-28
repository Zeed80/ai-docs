"""Live smoke checks for the isolated `cad-freecad-runner` sandbox.

Run against a running runner container (from inside the compose network):

    docker exec infra-backend-1 python scripts/cad_runner_smoke.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

RUNNER_URL = os.environ.get("CAD_FREECAD_RUNNER_URL", "http://cad-freecad-runner:8095").rstrip("/")

_results: list[tuple[bool, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((ok, name, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def _request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(
        f"{RUNNER_URL}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, raw


def _execute(code: str, *, timeout_s: float = 30.0, http_timeout: float = 45.0) -> tuple[int, Any]:
    return _request(
        "POST",
        "/execute",
        {"code": code, "timeout_s": timeout_s},
        timeout=http_timeout,
    )


def _check_health() -> int:
    status, data = _request("GET", "/health", timeout=10.0)
    max_conc = int(data.get("max_concurrency") or 0) if isinstance(data, dict) else 0
    ok = status == 200 and isinstance(data, dict) and data.get("status") == "ok" and max_conc >= 1
    check("health endpoint reports ok and max_concurrency >= 1", ok, f"HTTP {status}, {data}")
    return max_conc if max_conc >= 1 else 2


def _check_valid_solid() -> None:
    code = (
        "import Part\n"
        "from FreeCAD import Vector\n"
        "box = Part.makeBox(40.0, 30.0, 20.0)\n"
        "hole = Part.makeCylinder(6.0, 30.0, Vector(20.0, 15.0, -5.0))\n"
        "result = box.cut(hole)\n"
    )
    status, data = _execute(code, timeout_s=30.0)
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        check("valid solid produces B-Rep and bbox", False, f"HTTP {status}: {data}")
        return
    res = data.get("result") or {}
    b64 = res.get("brep_zlib_b64") or ""
    reported_sha = str(res.get("brep_sha256") or "").lower()
    brep_valid = False
    try:
        raw = zlib.decompress(base64.b64decode(b64.encode("ascii"), validate=True))
        brep_valid = bool(raw) and hashlib.sha256(raw).hexdigest().lower() == reported_sha
    except Exception:  # noqa: BLE001
        brep_valid = False
    bbox = ((res.get("measurements") or {}).get("bbox")) or {}
    dims_ok = (
        abs(float(bbox.get("x", 0.0)) - 40.0) <= 0.1
        and abs(float(bbox.get("y", 0.0)) - 30.0) <= 0.1
        and abs(float(bbox.get("z", 0.0)) - 20.0) <= 0.1
    )
    check(
        "valid solid produces B-Rep and bbox 40x30x20",
        brep_valid and dims_ok,
        f"brep_valid={brep_valid}, bbox={bbox}",
    )


def _check_disconnected_solids() -> None:
    code = (
        "import Part\n"
        "from FreeCAD import Vector\n"
        "box1 = Part.makeBox(10.0, 10.0, 10.0)\n"
        "box2_far = Part.makeBox(10.0, 10.0, 10.0, Vector(100.0, 0.0, 0.0))\n"
        "result = Part.makeCompound([box1, box2_far])\n"
    )
    status, data = _execute(code, timeout_s=30.0)
    err = str(data.get("error") or "") if isinstance(data, dict) else str(data)
    ok = (
        status == 200
        and isinstance(data, dict)
        and data.get("ok") is False
        and "несвязных тел" in err
    )
    check("disconnected solids rejected", ok, f"HTTP {status}, error={err[:160]}")


def _check_hostile_scripts() -> None:
    hostile_cases = [
        ("format class traversal", 'x = "{0.__class__}".format(1)\nresult = None'),
        (
            "exportBrepToString",
            "import Part\nresult = Part.makeBox(10, 10, 10)\nresult.exportBrepToString()",
        ),
        ("App.open", 'import FreeCAD as App\nApp.open("/etc/passwd")'),
        ("import os", "import os\nresult = None"),
    ]
    for label, code in hostile_cases:
        status, data = _execute(code, timeout_s=15.0)
        err = str(data.get("error") or "") if isinstance(data, dict) else str(data)
        ok = (
            status == 200
            and isinstance(data, dict)
            and data.get("ok") is False
            and ("безопасности" in err or "запрещ" in err or "не разреш" in err)
        )
        check(f"hostile script rejected ({label})", ok, f"HTTP {status}, error={err[:140]}")


def _check_timeout_kill() -> None:
    t0 = time.monotonic()
    status, data = _execute("while True:\n    pass\n", timeout_s=5.0, http_timeout=20.0)
    elapsed = time.monotonic() - t0
    err = str(data.get("error") or "") if isinstance(data, dict) else str(data)
    ok = (
        status == 200
        and isinstance(data, dict)
        and data.get("ok") is False
        and "лимит времени" in err
        and elapsed < 12.0
    )
    check(
        "infinite loop killed on timeout (< 12s)",
        ok,
        f"HTTP {status}, elapsed={elapsed:.2f}s, error={err[:140]}",
    )


def _check_oversize_code() -> None:
    code = "x = 1\n" * 15000
    status, data = _execute(code, timeout_s=15.0)
    err = str(data.get("error") or "") if isinstance(data, dict) else str(data)
    ok = status == 200 and isinstance(data, dict) and data.get("ok") is False and "длинный" in err
    check("oversize code (> 60_000 chars) rejected", ok, f"HTTP {status}, error={err[:140]}")


def _check_concurrency_semaphore(max_concurrency: int) -> None:
    busy_code = (
        "import Part\n"
        "t = 0\n"
        "for i in range(6_000_000):\n"
        "    t += i\n"
        "result = Part.makeBox(10, 10, 10)\n"
    )
    n_workers = max_concurrency + 1

    def _run_one(_idx: int) -> tuple[int, Any]:
        return _execute(busy_code, timeout_s=30.0, http_timeout=45.0)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        outcomes = list(pool.map(_run_one, range(n_workers)))

    statuses = [st for st, _payload in outcomes]
    has_429 = 429 in statuses
    has_200_ok = any(
        st == 200 and isinstance(pl, dict) and pl.get("ok") is True for st, pl in outcomes
    )

    followup_status, followup_data = _execute(
        "import Part\nresult = Part.makeBox(10, 10, 10)\n",
        timeout_s=20.0,
    )
    followup_ok = (
        followup_status == 200
        and isinstance(followup_data, dict)
        and followup_data.get("ok") is True
    )
    check(
        "concurrency semaphore enforces 429 and releases permits",
        has_429 and has_200_ok and followup_ok,
        f"statuses={statuses}, followup=({followup_status}, ok={isinstance(followup_data, dict) and followup_data.get('ok')})",
    )


def _check_stateful_session() -> None:
    st, created = _request("POST", "/session", timeout=25.0)
    if st != 200 or not isinstance(created, dict) or not created.get("session_id"):
        check("stateful session create", False, f"HTTP {st}: {created}")
        return
    sid = str(created["session_id"])
    try:
        # Step 1: create base box
        st1, d1 = _request(
            "POST",
            f"/session/{sid}/exec",
            {
                "code": "import Part\nfrom FreeCAD import Vector\nbody = Part.makeBox(40, 30, 20)\nresult = body",
                "step_name": "base_box",
            },
        )
        ok1 = (
            st1 == 200
            and isinstance(d1, dict)
            and d1.get("ok") is True
            and d1.get("step_count") == 1
        )
        check(
            "stateful session step 1 (base box)",
            ok1,
            f"HTTP {st1}, steps={d1.get('step_count') if isinstance(d1, dict) else d1}",
        )

        # Hostile AST fragment rejected without killing session
        st_ast, d_ast = _request(
            "POST",
            f"/session/{sid}/exec",
            {"code": "import os\nresult = None"},
        )
        ok_ast = (
            st_ast == 200
            and isinstance(d_ast, dict)
            and d_ast.get("ok") is False
            and "запрещ" in str(d_ast.get("error") or "")
        )
        check(
            "stateful session AST gate rejects hostile fragment",
            ok_ast,
            f"error={str(d_ast.get('error', ''))[:100]}",
        )

        # Step 2: cut cylinder hole using variable `body` from Step 1
        st2, d2 = _request(
            "POST",
            f"/session/{sid}/exec",
            {
                "code": "hole = Part.makeCylinder(6, 30, Vector(20, 15, -5))\nresult = body.cut(hole)",
                "step_name": "center_hole",
            },
        )
        vol2 = (
            float(((d2.get("result_measurements") or {}).get("volume_mm3")) or 0.0)
            if isinstance(d2, dict)
            else 0.0
        )
        ok2 = (
            st2 == 200
            and isinstance(d2, dict)
            and d2.get("ok") is True
            and d2.get("step_count") == 2
            and 21000 < vol2 < 22500
        )
        check("stateful session step 2 cuts hole on persisted `body`", ok2, f"vol={vol2:.1f} mm3")

        # Runtime error rolls back atomically
        st_err, d_err = _request("POST", f"/session/{sid}/exec", {"code": "x = 1 / 0"})
        ok_err = (
            st_err == 200
            and isinstance(d_err, dict)
            and d_err.get("ok") is False
            and d_err.get("step_count") == 2
        )
        check(
            "stateful session runtime error rolls back atomically",
            ok_err,
            f"steps={d_err.get('step_count') if isinstance(d_err, dict) else d_err}",
        )

        # Snapshot returns valid B-Rep + assembled script with STEP markers
        st_snap, d_snap = _request("POST", f"/session/{sid}/snapshot", {"target": "result"})
        snap_ok = (
            st_snap == 200
            and isinstance(d_snap, dict)
            and d_snap.get("ok") is True
            and bool((d_snap.get("result") or {}).get("brep_zlib_b64"))
            and 'STEP("base_box")' in str(d_snap.get("assembled_script") or "")
            and 'STEP("center_hole")' in str(d_snap.get("assembled_script") or "")
        )
        check("stateful session snapshot exports B-Rep & STEP script", snap_ok, f"HTTP {st_snap}")

        # Undo restores step 1 (full 24000 mm3 box)
        st_undo, d_undo = _request("POST", f"/session/{sid}/undo", {"steps": 1})
        objs = d_undo.get("objects") or [] if isinstance(d_undo, dict) else []
        res_obj = next((o for o in objs if o.get("name") == "result"), {})
        undo_ok = (
            st_undo == 200
            and isinstance(d_undo, dict)
            and d_undo.get("ok") is True
            and d_undo.get("step_count") == 1
            and abs(float(res_obj.get("volume_mm3") or 0.0) - 24000.0) < 1.0
        )
        check(
            "stateful session undo restores step 1 volume (24000 mm3)",
            undo_ok,
            f"vol={res_obj.get('volume_mm3')}",
        )

        # R3.1: Heavy Python stdout prints do not desync protocol framing
        st_noise, d_noise = _request(
            "POST",
            f"/session/{sid}/exec",
            {
                "code": 'for i in range(400):\n    print("NOISE_LINE_" + str(i))\nuntouched_big = Part.makeBox(50, 50, 50)\nresult = Part.makeBox(20, 20, 20)',
                "step_name": "noisy_and_big",
            },
        )
        ok_noise = (
            st_noise == 200
            and isinstance(d_noise, dict)
            and d_noise.get("ok") is True
            and d_noise.get("step_count") == 2
            and int(d_noise.get("rss_kb") or 0) > 0
        )
        check(
            "R3.1/R3.2 noisy stdout stays synced and reports live /proc/self/statm rss_kb",
            ok_noise,
            f"HTTP {st_noise}, steps={d_noise.get('step_count') if isinstance(d_noise, dict) else d_noise}, rss_kb={d_noise.get('rss_kb') if isinstance(d_noise, dict) else None}",
        )

        # R3.3: Disconnected-solid result rejected and rolled back atomically in session
        st_disc, d_disc = _request(
            "POST",
            f"/session/{sid}/exec",
            {
                "code": "result = Part.makeCompound([Part.makeBox(10,10,10), Part.makeBox(10,10,10, Vector(100,0,0))])",
                "step_name": "bad_compound",
            },
        )
        ok_disc = (
            st_disc == 200
            and isinstance(d_disc, dict)
            and d_disc.get("ok") is False
            and d_disc.get("step_count") == 2
            and "несвязных тел" in str(d_disc.get("error") or "")
        )
        check(
            "R3.3 disconnected-solid result rejected and rolled back atomically",
            ok_disc,
            f"steps={d_disc.get('step_count') if isinstance(d_disc, dict) else d_disc}, err={str(d_disc.get('error', ''))[:100]}",
        )

        # R3.4: Incremental undo stores ONLY modified variable (`result`), NOT `untouched_big`
        st_inc, d_inc = _request(
            "POST",
            f"/session/{sid}/exec",
            {
                "code": "result = Part.makeBox(30, 30, 30)",
                "step_name": "modify_only_result",
            },
        )
        ok_inc = (
            st_inc == 200
            and isinstance(d_inc, dict)
            and d_inc.get("ok") is True
            and d_inc.get("undo_saved_vars") == 1
        )
        check(
            "R3.4 incremental delta undo saves only modified var (undo_saved_vars==1)",
            ok_inc,
            f"undo_saved_vars={d_inc.get('undo_saved_vars') if isinstance(d_inc, dict) else d_inc}, est_bytes={d_inc.get('undo_est_bytes') if isinstance(d_inc, dict) else None}",
        )

        st_u2, d_u2 = _request("POST", f"/session/{sid}/undo", {"steps": 1})
        objs_u2 = d_u2.get("objects") or [] if isinstance(d_u2, dict) else []
        res_u2 = next((o for o in objs_u2 if o.get("name") == "result"), {})
        big_u2 = next((o for o in objs_u2 if o.get("name") == "untouched_big"), {})
        ok_u2 = (
            st_u2 == 200
            and isinstance(d_u2, dict)
            and d_u2.get("ok") is True
            and abs(float(res_u2.get("volume_mm3") or 0.0) - 8000.0) < 1.0
            and abs(float(big_u2.get("volume_mm3") or 0.0) - 125000.0) < 1.0
        )
        check(
            "R3.4 incremental undo restores result (8000 mm3) while preserving untouched_big (125000 mm3)",
            ok_u2,
            f"result={res_u2.get('volume_mm3')}, untouched_big={big_u2.get('volume_mm3')}",
        )
    finally:
        st_del, _ = _request("DELETE", f"/session/{sid}", timeout=10.0)
        check("stateful session delete cleans up", st_del == 200, f"HTTP {st_del}")


def main() -> int:
    max_concurrency = _check_health()
    _check_valid_solid()
    _check_disconnected_solids()
    _check_hostile_scripts()
    _check_timeout_kill()
    _check_oversize_code()
    _check_concurrency_semaphore(max_concurrency)
    _check_stateful_session()

    failed = [name for ok, name, _detail in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
