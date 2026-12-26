#!/usr/bin/env python3
"""Live product E2E verification for R0.3 (cad_agent_2d through real HTTP API + Celery).

Runs against the live production stack (https://localhost) with X-API-Key:
1. Uploads sheet #2 (synth_flange_0.png) via POST /api/image-gen/upload-source.
2. Enqueues cad_agent_2d via POST /api/image-gen/generate (operation="vectorize").
3. Polls GET /api/image-gen/{id} until status == "done".
4. Verifies params.cad_agent_trace entries are step dicts (D-R0b), GET /ir returns
   entities > 0, DXF renders and reopens cleanly with ezdxf, and PATCH /ir increments
   the CadIR revision.
5. Combines with Sheet #1 (live unmocked Playwright on synth_plate_0.png) into
   data/cad-bench/r0_3_live_cad_agent_2d_e2e.json and optionally deletes the
   temporary E2E generations via DELETE /api/image-gen/{id}.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _load_api_key() -> str:
    for key in ("API_KEY", "PLAYWRIGHT_API_KEY", "AGENT_SERVICE_KEY"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    env_file = REPO_ROOT / "infra" / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("AGENT_SERVICE_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    raise SystemExit("Set API_KEY / AGENT_SERVICE_KEY or provide infra/.env")


def _run_http_sheet(
    base_url: str,
    api_key: str,
    rel_path: str,
    *,
    label: str,
    timeout_s: float = 2400.0,
) -> dict[str, Any]:
    src_file = REPO_ROOT / rel_path
    if not src_file.is_file():
        return {"label": label, "sheet": rel_path, "ok": False, "error": f"missing {src_file}"}

    headers = {"X-API-Key": api_key}
    t0 = time.monotonic()

    with httpx.Client(base_url=base_url, headers=headers, verify=False, timeout=60.0) as client:
        # 1. Upload source sheet
        with src_file.open("rb") as fh:
            up = client.post(
                "/api/image-gen/upload-source",
                files={"file": (src_file.name, fh, "image/png")},
            )
        if up.status_code not in (200, 201):
            return {
                "label": label,
                "sheet": src_file.name,
                "ok": False,
                "error": f"upload-source HTTP {up.status_code}: {up.text[:300]}",
            }
        up_json = up.json()
        storage_path = up_json.get("path") or up_json.get("storage_path")
        if not storage_path:
            return {
                "label": label,
                "sheet": src_file.name,
                "ok": False,
                "error": f"upload-source missing path: {up_json}",
            }

        # 2. Enqueue cad_agent_2d via real HTTP API
        gen_resp = client.post(
            "/api/image-gen/generate",
            json={
                "operation": "vectorize",
                "prompt": src_file.name,
                "source_image_paths": [storage_path],
                "params": {
                    "vectorize_method": "cad_agent_2d",
                    "digitization_type": "auto",
                    "source_filename": src_file.name,
                    "auto_upscale": False,
                },
            },
        )
        if gen_resp.status_code not in (200, 201, 202):
            return {
                "label": label,
                "sheet": src_file.name,
                "ok": False,
                "error": f"generate HTTP {gen_resp.status_code}: {gen_resp.text[:300]}",
            }
        gen_created = gen_resp.json()
        gen_id = str(gen_created["id"])
        print(
            f"[R0.3] enqueued {label} ({src_file.name}) gen={gen_id} "
            f"task={gen_created.get('celery_task_id')}",
            flush=True,
        )

        # 3. Poll until terminal status
        status = str(gen_created.get("status") or "queued")
        gen_payload: dict[str, Any] = gen_created
        deadline = time.monotonic() + timeout_s
        last_log = t0
        while time.monotonic() < deadline:
            time.sleep(5.0)
            poll = client.get(f"/api/image-gen/{gen_id}")
            if poll.status_code != 200:
                continue
            gen_payload = poll.json()
            status = str(gen_payload.get("status") or "")
            if status in ("done", "failed", "error", "cancelled"):
                break
            now = time.monotonic()
            if now - last_log >= 60.0:
                p_cur = gen_payload.get("params") or {}
                print(
                    f"[R0.3 WAIT] {label} status={status} "
                    f"trace={len(p_cur.get('cad_agent_trace') or [])} "
                    f"elapsed={round(now - t0, 1)}s",
                    flush=True,
                )
                last_log = now

        elapsed_s = round(time.monotonic() - t0, 2)
        params = dict(gen_payload.get("params") or {})
        trace = params.get("cad_agent_trace") or []
        trace_valid = isinstance(trace, list) and all(
            isinstance(item, dict) and "step" in item and "tool" in item for item in trace
        )

        if status != "done":
            return {
                "label": label,
                "sheet": src_file.name,
                "generation_id": gen_id,
                "celery_task_id": gen_payload.get("celery_task_id"),
                "status": status,
                "error": gen_payload.get("error"),
                "trace_entries": len(trace) if isinstance(trace, list) else 0,
                "trace_valid": trace_valid,
                "elapsed_s": elapsed_s,
                "ok": False,
            }

        # 4. Verify GET /ir
        ir_resp = client.get(f"/api/image-gen/{gen_id}/ir")
        ir_ok = ir_resp.status_code == 200
        ir_payload = ir_resp.json() if ir_ok else {}
        ir_dict = ir_payload.get("ir") if isinstance(ir_payload, dict) else {}
        ir_entities = len((ir_dict or {}).get("entities") or [])
        initial_rev = int(ir_payload.get("revision", -1)) if ir_ok else -1

        # 5. Verify DXF roundtrip from returned CadIR
        dxf_reopens = False
        dxf_bytes_len = 0
        if ir_ok and ir_entities > 0:
            try:
                import ezdxf

                from app.ai.cad_ir.dxf_render import render_ir_to_dxf
                from app.ai.cad_ir.schema import CadIR

                ir_obj = CadIR.model_validate(ir_dict)
                dxf_bytes = render_ir_to_dxf(ir_obj)
                dxf_bytes_len = len(dxf_bytes)
                ezdxf.read(io.StringIO(dxf_bytes.decode("utf-8")))
                dxf_reopens = True
            except Exception as exc:  # noqa: BLE001
                print(f"[R0.3 WARN] dxf roundtrip error: {exc}", flush=True)

        # 6. Verify PATCH /ir increments revision
        patch_resp = client.patch(
            f"/api/image-gen/{gen_id}/ir",
            json={
                "ops": [
                    {
                        "op": "add",
                        "entity": {
                            "type": "segment",
                            "p1": {"x": 5.0, "y": 5.0},
                            "p2": {"x": 25.0, "y": 5.0},
                            "line_class": "contour",
                            "width_class": "main",
                        },
                    }
                ]
            },
        )
        patch_ok = patch_resp.status_code == 200
        patched_rev = int(patch_resp.json().get("revision", -1)) if patch_ok else -1

        report = params.get("cad_agent_2d_report") or {}
        ok = (
            status == "done"
            and params.get("vectorize_method") == "cad_agent_2d"
            and trace_valid
            and ir_ok
            and ir_entities > 0
            and initial_rev >= 0
            and patch_ok
            and patched_rev == initial_rev + 1
            and dxf_reopens
        )
        return {
            "label": label,
            "sheet": src_file.name,
            "generation_id": gen_id,
            "celery_task_id": gen_payload.get("celery_task_id"),
            "status": status,
            "vectorize_method": params.get("vectorize_method"),
            "turns": report.get("turns", len(trace)),
            "trace_entries": len(trace),
            "trace_valid": trace_valid,
            "build_status": report.get("build_status"),
            "ir_revision_initial": initial_rev,
            "ir_revision_after_patch": patched_rev,
            "ir_entities": ir_entities,
            "dxf_bytes": dxf_bytes_len,
            "dxf_reopens": dxf_reopens,
            "elapsed_s": elapsed_s,
            "ok": ok,
        }


def _cleanup_generations(base_url: str, api_key: str, gen_ids: list[str]) -> dict[str, int]:
    headers = {"X-API-Key": api_key}
    statuses: dict[str, int] = {}
    with httpx.Client(base_url=base_url, headers=headers, verify=False, timeout=30.0) as client:
        for gid in gen_ids:
            if not gid:
                continue
            r = client.delete(f"/api/image-gen/{gid}")
            statuses[gid] = r.status_code
    return statuses


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument(
        "--sheet",
        default="cad-dataset-out/digitization-bench/assets/png/synth_flange_0.png",
    )
    parser.add_argument("--playwright-json", default="/tmp/r0_3_sheet1_playwright.json")
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "data/cad-bench/r0_3_live_cad_agent_2d_e2e.json"),
    )
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()

    api_key = _load_api_key()
    sheet2 = _run_http_sheet(args.base_url, api_key, args.sheet, label="flange_api_live")

    sheets: list[dict[str, Any]] = []
    pw_path = Path(args.playwright_json)
    if pw_path.is_file():
        sheets.append(json.loads(pw_path.read_text(encoding="utf-8")))
    sheets.append(sheet2)

    all_ok = len(sheets) >= 2 and all(bool(s.get("ok")) for s in sheets)
    cleanup_res: dict[str, int] = {}
    if args.cleanup:
        # Clean up only the generation created on args.base_url (sheet2); sheet1 ran
        # against the isolated aiworkspace_test DB.
        cleanup_res = _cleanup_generations(
            args.base_url,
            api_key,
            [str(sheet2.get("generation_id") or "")],
        )

    out_payload = {
        "task": "R0.3",
        "base_url": args.base_url,
        "all_ok": all_ok,
        "sheets": sheets,
        "cleanup": cleanup_res,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(out_payload, ensure_ascii=False, indent=2), flush=True)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
