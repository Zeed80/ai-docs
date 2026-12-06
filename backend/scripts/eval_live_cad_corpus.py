"""Live end-to-end CAD digitization benchmark across real 3D & 2D drawing corpora.

Runs inside `infra-celery-worker-1` against the live Strata VLM, ComfyUI
Unlimited-SVG, Technical-Vectorizer, and OCCT cad-kernel services.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
import time
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


async def eval_3d_sheet(path: pathlib.Path, *, prepared_gray: Any | None = None) -> dict[str, Any]:
    import cv2
    import numpy as np

    from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
    from app.ai.cad_views.pipeline import digitize
    from app.ai.cad_views.reprojection import evaluate_reprojection
    from app.ai.cad_views.to_spec import views_to_spec
    from app.services.cad_kernel import CadKernelError, compile_candidate

    t0 = time.monotonic()
    if prepared_gray is not None:
        gray = prepared_gray
    else:
        raw = path.read_bytes()
        gray = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return {"sheet": path.name, "mode": "3d", "ok": False, "error": "cannot decode image"}

    result, reading, labels = await digitize(gray)
    rec: dict[str, Any] = {
        "sheet": path.name,
        "mode": "3d",
        "ok": result.ok,
        "reason": result.reason,
        "sheet_kind": reading.sheet_kind,
        "kind": (result.profile or {}).get("kind") or "revolve",
        "labels_count": len(labels),
        "coverage_share": (result.coverage or {}).get("share"),
        "explained_count": len((result.coverage or {}).get("explained") or []),
        "missing": (result.coverage or {}).get("missing") or [],
        "features_count": len(result.features or []),
        "chamfers": (result.profile or {}).get("chamfers") or [],
        "fillets": (result.profile or {}).get("fillets") or [],
        "outer": (result.profile or {}).get("outer") or [],
        "bore": (result.profile or {}).get("bore") or [],
        "notes": (result.notes or [])[-6:],
    }

    if result.ok and result.candidate:
        rp = evaluate_reprojection(gray, result, render_overlay=False)
        rec["reprojection"] = {
            "status": rp.get("status"),
            "ok": rp.get("ok"),
            "body_supported": rp.get("body_supported"),
            "sheet_explained": rp.get("sheet_explained"),
        }
        try:
            cand = FeatureTreeCandidate.model_validate(result.candidate["candidate"])
            art = await compile_candidate(
                cand, confirm_assumptions=True, metadata={"source": "eval_live_cad_corpus"}
            )
            rec["kernel_ok"] = True
            rec["step_bytes"] = len(art.step or b"")
            rec["volume_mm3"] = (art.report or {}).get("volume_mm3")
            rec["bounds_mm"] = (art.report or {}).get("bounds_mm")
        except CadKernelError as exc:
            rec["kernel_ok"] = False
            rec["kernel_error"] = str(exc)[:240]

        spec = views_to_spec(result, labels, source_box=(result.profile or {}).get("source_box"))
        if spec:
            try:
                from app.ai.cad_recognize.spec_vectorize import EngineeringDrawingSpec

                EngineeringDrawingSpec.model_validate(spec)
                rec["spec_valid"] = True
            except Exception as exc:  # noqa: BLE001
                rec["spec_valid"] = False
                rec["spec_error"] = str(exc)[:200]
        else:
            rec["spec_valid"] = None

    rec["elapsed_s"] = round(time.monotonic() - t0, 1)
    return rec


async def eval_2d_sheet(path: pathlib.Path) -> dict[str, Any]:
    import cv2
    import numpy as np

    from app.ai.cad_flat import run_flat_svg_pipeline
    from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster
    from app.ai.cad_flat.layer_separation import detect_raster_text_regions
    from app.ai.cad_flat.pipeline import _clean_sheet_for_svg
    from app.ai.cad_flat.raster_guard import apply_raster_guard
    from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
    from app.ai.cad_ir.dxf_render import verify_dxf_roundtrip
    from app.ai.cad_ir.schema import TextEntity
    from app.ai.cad_ir.svg_render import render_ir_to_svg
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.schemas import AITask
    from app.config import settings

    t0 = time.monotonic()
    content = path.read_bytes()
    flat_result = await asyncio.to_thread(
        run_flat_svg_pipeline,
        content,
        comfy_url=settings.comfyui_url,
        checkpoint=settings.unlimited_svg_checkpoint,
        timeout_s=settings.unlimited_svg_timeout_s,
    )
    dec = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    cleaned = (_clean_sheet_for_svg(dec) if dec is not None else content) or content

    existing_texts = [e for e in flat_result.ir.entities if isinstance(e, TextEntity)]
    raster_candidates = detect_raster_text_regions(cleaned, existing_texts)
    if raster_candidates:
        flat_result.ir.entities.extend(raster_candidates)

    async with precision_task_session(AITask.DRAWING_ANALYSIS_VLM, reason="eval_2d_text"):
        vlm_texts = await refine_flat_texts_with_vlm(flat_result.ir, cleaned)

    ref = refine_geometry_against_raster(flat_result.ir, cleaned)
    refined_svg = render_ir_to_svg(flat_result.ir)
    guard = apply_raster_guard(flat_result.ir, cleaned, refined_svg)
    dxf_check = verify_dxf_roundtrip(flat_result.ir)

    texts = [e.text for e in flat_result.ir.entities if isinstance(e, TextEntity)]
    return {
        "sheet": path.name,
        "mode": "2d",
        "ok": True,
        "entities_total": len(flat_result.ir.entities),
        "counts": flat_result.ir.counts(),
        "raster_text_candidates": len(raster_candidates),
        "vlm_texts": vlm_texts,
        "sample_texts": texts[:12],
        "recall_2px": guard.recall_2px,
        "recall_4px": guard.recall_4px,
        "precision_4px": guard.precision_4px,
        "drift_med_px": guard.drift_med_px,
        "purged_scribbles": ref.purged_scribbles,
        "dash_lines": ref.dash_lines,
        "snapped_junctions": ref.snapped_junctions,
        "hatch_lines": ref.hatch_lines,
        "dim_lines": ref.dim_lines,
        "blocks_defined": ref.blocks_defined,
        "title_block_detected": bool((flat_result.ir.sheet.title_block or {}).get("region")),
        "dxf_roundtrip_ok": bool(dxf_check.get("ok")),
        "elapsed_s": round(time.monotonic() - t0, 1),
    }


async def main() -> int:
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    parser = argparse.ArgumentParser()
    parser.add_argument("--sheet-3d", action="append", default=[])
    parser.add_argument("--sheet-2d", action="append", default=[])
    parser.add_argument("--minio-2d", action="append", default=[])
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()

    results: list[dict[str, Any]] = []

    if args.sheet_3d:
        prepared_map: dict[str, Any] = {}
        if args.prepare:
            import cv2
            import numpy as np

            from scripts.eval_views_pipeline import prepare_like_product

            for item in args.sheet_3d:
                p = pathlib.Path(item)
                g0 = cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8), cv2.IMREAD_GRAYSCALE)
                if g0 is not None and min(g0.shape[:2]) < 1400:
                    g_prep, note = prepare_like_product(g0)
                    prepared_map[item] = g_prep
                    if note:
                        print(f"[PREP] {p.name}: {note}", flush=True)

        task = (
            AITask.CAD_SPEC_READ
            if get_routing_for(AITask.CAD_SPEC_READ).primary
            else AITask.DRAWING_ANALYSIS_VLM
        )
        async with precision_task_session(task, reason="eval_live_3d_corpus"):
            for item in args.sheet_3d:
                p = pathlib.Path(item)
                print(f"[3D] Running {p.name}...", flush=True)
                rec = await eval_3d_sheet(p, prepared_gray=prepared_map.get(item))
                results.append(rec)
                print(
                    f"[3D] {p.name}: ok={rec.get('ok')} kind={rec.get('kind')} "
                    f"cov={rec.get('coverage_share')} reproj={rec.get('reprojection')} "
                    f"kernel={rec.get('kernel_ok')} t={rec.get('elapsed_s')}s",
                    flush=True,
                )

    for obj_key in args.minio_2d:
        from app.storage import download_file

        tmp_p = pathlib.Path("/tmp/cad-bench") / f"minio_{pathlib.Path(obj_key).name}"
        tmp_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_p.write_bytes(download_file(obj_key))
        args.sheet_2d.append(str(tmp_p))

    for item in args.sheet_2d:
        p = pathlib.Path(item)
        print(f"[2D] Running {p.name}...", flush=True)
        rec = await eval_2d_sheet(p)
        results.append(rec)
        print(
            f"[2D] {p.name}: ents={rec.get('entities_total')} vlm_txt={rec.get('vlm_texts')} "
            f"recall4={rec.get('recall_4px')} drift={rec.get('drift_med_px')} "
            f"dxf_ok={rec.get('dxf_roundtrip_ok')} t={rec.get('elapsed_s')}s",
            flush=True,
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(f"Saved {len(results)} results to {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
