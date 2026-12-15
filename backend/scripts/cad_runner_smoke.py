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


def main() -> int:
    max_concurrency = _check_health()
    _check_valid_solid()
    _check_disconnected_solids()
    _check_hostile_scripts()
    _check_timeout_kill()
    _check_oversize_code()
    _check_concurrency_semaphore(max_concurrency)

    failed = [name for ok, name, _detail in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
