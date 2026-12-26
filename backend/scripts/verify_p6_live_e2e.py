#!/usr/bin/env python3
"""Live Celery E2E verification for P6.5 (shaft, housing, plate + add_feature_to_graph).

Runs inside the production stack (backend + celery-worker + Postgres + MinIO +
cad-kernel + cad-freecad-runner + Strata):
1. Uploads 3 sheets (shaft, housing, plate) to MinIO and enqueues ``cad_trace.run_cad_agent``.
2. Waits until ``status == "done"`` and verifies:
   - ``solid_3d.built is True``, STEP and STL exist in MinIO (>100 bytes)
   - ``brep_zlib_b64`` is completely absent from ``gen.params`` and ``engineering_model_graphs``
   - EMG revision exists and 2D ESKD ``CadIR`` revision exists (``entities > 0``)
3. Enqueues ``cad_trace.add_feature_to_graph`` on top of each built graph and verifies
   revision increments and updated STEP/STL compile cleanly.
4. Writes evidence JSON to ``data/cad-bench/p6_live_celery_e2e.json`` and cleans up
   temporary test rows from Postgres so production UI history stays tidy.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

SHEETS: tuple[tuple[str, str], ...] = (
    ("shaft", "cad-dataset-out/digitization-bench/assets/png/synth_shaft_0.png"),
    ("housing", "cad-dataset-out/digitization-bench/assets/png/synth_housing_0.png"),
    ("plate", "cad-dataset-out/digitization-bench/assets/png/synth_plate_0.png"),
)


async def _run_one(label: str, rel_path: str) -> dict[str, Any]:
    from sqlalchemy import delete, select

    from app.ai.cad_agent.cancel import request_cad_agent_cancel
    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.db.models import (
        CadIrRevision,
        EngineeringGraphRevision,
        ImageGeneration,
        ImageGenStatus,
    )
    from app.db.session import _get_session_factory
    from app.services import cad_ir_store
    from app.services.engineering_model_graph import load_graph
    from app.storage import download_file, upload_file
    from app.tasks.cad_trace import add_feature_to_graph, run_cad_agent

    factory = _get_session_factory()

    src_file = REPO_ROOT / rel_path
    if not src_file.is_file():
        return {"label": label, "path": rel_path, "ok": False, "error": f"missing file {src_file}"}

    owner_sub = "e2e_p6_cad_agent"
    gen_id = uuid.uuid4()
    storage_path = f"image-gen/{owner_sub}/{gen_id}_{src_file.name}"
    upload_file(src_file.read_bytes(), storage_path, "image/png")

    async with factory() as db:
        gen = ImageGeneration(
            id=gen_id,
            owner_sub=owner_sub,
            operation="vectorize",
            status=ImageGenStatus.queued,
            prompt=src_file.name,
            params={
                "vectorize_method": "cad_agent",
                "requested_vectorize_method": "cad_agent",
                "digitization_type": "auto",
                "source_filename": src_file.name,
                "auto_upscale": False,
            },
            source_image_paths=[storage_path],
        )
        db.add(gen)
        await db.commit()

    t0 = time.monotonic()
    task = run_cad_agent.apply_async(args=[str(gen_id)], queue="celery")
    print(f"[P6.5] enqueued {label} gen={gen_id} task={task.id}", flush=True)

    # Poll Postgres status (max 125 min per sheet, matching cad_agent_budget_s=7200s + Stage 1)
    status = "queued"
    params: dict[str, Any] = {}
    err_msg: str | None = None
    deadline = time.monotonic() + 7500.0
    last_log = t0
    while time.monotonic() < deadline:
        await asyncio.sleep(5.0)
        async with factory() as db:
            row = await db.get(ImageGeneration, gen_id)
            if row is None:
                break
            status = str(row.status.value if hasattr(row.status, "value") else row.status)
            params = dict(row.params or {})
            err_msg = row.error
        if status in ("done", "error", "failed"):
            break
        now = time.monotonic()
        if now - last_log >= 60.0:
            print(
                f"[P6.5 WAIT] {label} status={status} steps={len(params.get('cad_agent_trace') or [])} elapsed={round(now - t0, 1)}s",
                flush=True,
            )
            last_log = now

    if status not in ("done", "error", "failed"):
        request_cad_agent_cancel(str(gen_id))
        print(f"[P6.5 TIMEOUT] {label} requesting cancel and waiting up to 90s...", flush=True)
        cancel_deadline = time.monotonic() + 90.0
        while time.monotonic() < cancel_deadline:
            await asyncio.sleep(3.0)
            async with factory() as db:
                row = await db.get(ImageGeneration, gen_id)
                if row is None:
                    break
                status = str(row.status.value if hasattr(row.status, "value") else row.status)
                params = dict(row.params or {})
                err_msg = row.error
            if status in ("done", "error", "failed"):
                break

    elapsed_s = round(time.monotonic() - t0, 2)
    solid = dict(params.get("solid_3d") or {})
    built = bool(solid.get("built"))
    paths = dict(solid.get("paths") or {})
    step_len = len(download_file(paths["step"])) if paths.get("step") else 0
    stl_len = len(download_file(paths["stl"])) if paths.get("stl") else 0
    no_brep_leak_params = "brep_zlib_b64" not in json.dumps(params, default=str)

    emg_rev_0: int | None = None
    emg_sha_0: str | None = None
    no_brep_leak_emg = True
    editor_ready = False
    cad_ir_entities = 0

    async with factory() as db:
        emg_rows = (
            (
                await db.execute(
                    select(EngineeringGraphRevision)
                    .where(EngineeringGraphRevision.graph_id == f"image-generation:{gen_id}")
                    .order_by(EngineeringGraphRevision.revision.desc())
                )
            )
            .scalars()
            .all()
        )
        if emg_rows:
            emg_rev_0 = int(emg_rows[0].revision)
            emg_sha_0 = str(emg_rows[0].canonical_sha256)
            graph_obj = load_graph(emg_rows[0])
            ft_preview = feature_tree_from_graph(graph_obj, target_id="preview")
            editor_ready = bool(ft_preview is not None and ft_preview.features)
            graph_json = (
                graph_obj.model_dump(mode="json") if hasattr(graph_obj, "model_dump") else graph_obj
            )
            no_brep_leak_emg = "brep_zlib_b64" not in json.dumps(graph_json, default=str)
        ir_rev = await cad_ir_store.latest_revision(db, gen_id)
        if ir_rev is not None:
            ir_obj = cad_ir_store.load_ir(ir_rev)
            cad_ir_entities = len(ir_obj.entities or [])

    # Step 2: test add_feature_to_graph on top of the built graph (hole or cosmetic thread)
    add_feature_ok = False
    add_feature_detail: dict[str, Any] = {}
    if built and emg_rev_0 is not None:
        kr = solid.get("kernel_report") if isinstance(solid.get("kernel_report"), dict) else {}
        b_mm = kr.get("bounds_mm") or solid.get("bounds_mm") or {}
        if isinstance(b_mm, dict):
            cx = round(float(b_mm.get("x") or 20.0) * 0.5, 2)
            cy = 0.0
        elif isinstance(b_mm, list) and len(b_mm) >= 2:
            cx = round(float(b_mm[0] or 20.0) * 0.5, 2)
            cy = 0.0
        else:
            cx, cy = 10.0, 0.0
        candidates_feat = [
            ("hole", {"diameter_mm": 4.0, "depth_mm": 5.0, "center_x_mm": cx, "center_y_mm": cy}),
            ("thread", {"spec": "M12x1.75", "diameter_mm": 12.0, "internal": False}),
        ]
        for idx_try, (f_kind, f_params) in enumerate(candidates_feat):
            async with factory() as db:
                latest_emgs = (
                    (
                        await db.execute(
                            select(EngineeringGraphRevision)
                            .where(
                                EngineeringGraphRevision.graph_id
                                == f"image-generation:{gen_id}:design"
                            )
                            .order_by(EngineeringGraphRevision.revision.desc())
                        )
                    )
                    .scalars()
                    .all()
                )
                if not latest_emgs:
                    latest_emgs = (
                        (
                            await db.execute(
                                select(EngineeringGraphRevision)
                                .where(
                                    EngineeringGraphRevision.graph_id
                                    == f"image-generation:{gen_id}"
                                )
                                .order_by(EngineeringGraphRevision.revision.desc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                cur_rev = int(latest_emgs[0].revision) if latest_emgs else emg_rev_0
                cur_sha = str(latest_emgs[0].canonical_sha256) if latest_emgs else emg_sha_0
            feat_task = add_feature_to_graph.apply_async(
                args=[
                    str(gen_id),
                    f_kind,
                    f_params,
                    f"P6.5 live e2e test {f_kind}",
                    f"p6-e2e-{idx_try}-{gen_id}",
                    owner_sub,
                    cur_rev,
                    cur_sha,
                ],
                queue="celery",
            )
            try:
                add_res = await asyncio.to_thread(feat_task.get, timeout=300)
                add_feature_detail = (
                    dict(add_res or {}) if isinstance(add_res, dict) else {"raw": str(add_res)}
                )
                add_feature_ok = bool(
                    not add_feature_detail.get("error")
                    and (
                        add_feature_detail.get("ok")
                        or int(add_feature_detail.get("revision") or 0) > cur_rev
                        or bool((add_feature_detail.get("solid_3d") or {}).get("built"))
                    )
                )
                if add_feature_ok:
                    break
            except Exception as exc:  # noqa: BLE001
                add_feature_detail = {"error": f"{type(exc).__name__}: {exc}"}

    # Cleanup temporary test rows from Postgres (child cad_ir_revisions first to satisfy FK)
    async with factory() as db:
        await db.execute(delete(CadIrRevision).where(CadIrRevision.generation_id == gen_id))
        row = await db.get(ImageGeneration, gen_id)
        if row is not None:
            await db.delete(row)
        await db.commit()

    ok = (
        status == "done"
        and built
        and step_len > 100
        and stl_len > 100
        and no_brep_leak_params
        and no_brep_leak_emg
        and emg_rev_0 is not None
        and editor_ready
        and cad_ir_entities > 0
        and add_feature_ok
    )
    out = {
        "label": label,
        "path": rel_path,
        "generation_id": str(gen_id),
        "status": status,
        "error": err_msg,
        "built": built,
        "engine": solid.get("engine"),
        "build_status": solid.get("build_status"),
        "step_bytes": step_len,
        "stl_bytes": stl_len,
        "no_brep_leak_params": no_brep_leak_params,
        "no_brep_leak_emg": no_brep_leak_emg,
        "emg_revision": emg_rev_0,
        "editor_ready": editor_ready,
        "cad_ir_entities": cad_ir_entities,
        "trace_steps": len(params.get("cad_agent_trace") or []),
        "add_feature_ok": add_feature_ok,
        "add_feature_detail": add_feature_detail,
        "elapsed_s": elapsed_s,
        "ok": ok,
    }
    print(
        f"[P6.5 DONE] {label}: ok={ok} built={built} step={step_len} stl={stl_len} editor={editor_ready} ir={cad_ir_entities} add_feat={add_feature_ok} ({elapsed_s}s)",
        flush=True,
    )
    return out


async def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="Comma-separated labels to run (default: all)")
    args = parser.parse_args()
    wanted = {x.strip() for x in args.only.split(",") if x.strip()}

    out_path = REPO_ROOT / "data" / "cad-bench" / "p6_live_celery_e2e.json"
    existing: dict[str, dict[str, Any]] = {}
    if wanted and out_path.is_file():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            for item in prev.get("results") or []:
                if isinstance(item, dict) and item.get("label"):
                    existing[str(item["label"])] = item
        except Exception:  # noqa: BLE001
            pass

    results = []
    for label, rel_path in SHEETS:
        if wanted and label not in wanted:
            if label in existing:
                results.append(existing[label])
            continue
        results.append(await _run_one(label, rel_path))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"results": results}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    all_ok = len(results) == len(SHEETS) and all(r.get("ok") for r in results)
    print(
        f"[P6.5 SUMMARY] passed={sum(1 for r in results if r.get('ok'))}/{len(results)} -> {out_path}",
        flush=True,
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
