#!/usr/bin/env python3
"""Multi-shape 3D CAD reconstruction benchmark (16 parts across 5 shape families).

Runs the live end-to-end 3D digitization pipeline (`cad_views.pipeline.digitize` +
FreeCAD `cad-kernel` compilation + reprojection + optional VLM spec fusion) on a
diverse package of real GOST/web drawings and exact ground-truth synthetic parts:
  A. Complex hollow & stepped rotational parts (4)
  B. Contoured plates, L-brackets & flanges (4)
  C. Multi-view prismatic housings, forked clevis & hex nut (5)
  D. Welded structural brackets (2)
  E. Multi-part GOST assembly (1)

Usage inside `infra-celery-worker-1`:
    python /app/scripts/eval_multishape_3d_package.py \
        --dir /tmp/multishape-benchmark \
        --out /tmp/multishape_baseline.json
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


PACKAGE_MANIFEST: list[dict[str, Any]] = [
    # Family A — Hollow & Stepped Rotational
    {
        "id": "detal_126",
        "family": "rotation",
        "file": "detal_126.png",
        "expected": {"length_mm": 470.0, "max_d_mm": 102.0, "hollow": True},
    },
    {
        "id": "part_03_vtulka_gost",
        "family": "rotation",
        "file": "part_03_vtulka_gost.png",
        "expected": {"length_mm": 24.0, "max_d_mm": 29.0, "hollow": True},
    },
    {
        "id": "4264de9f_p009",
        "family": "rotation",
        "file": "4264de9f_p009.png",
        "expected": {"length_mm": 54.0, "max_d_mm": 78.0, "hollow": True},
    },
    {
        "id": "2cb28437_p063_body",
        "family": "rotation",
        "file": "2cb28437_p063_body.png",
        "expected": {"length_mm": 185.0, "max_d_mm": 140.0, "hollow": True},
    },
    # Family B — Contoured Plates, L-Brackets & Flanges
    {
        "id": "part_04_planka_gost",
        "family": "plate",
        "file": "part_04_planka_gost.png",
        "expected": {"bounds_sorted": [3.0, 90.0, 100.0]},
    },
    {
        "id": "flange_detail",
        "family": "plate",
        "file": "flange_detail.png",
        "expected": {"bounds_sorted": [20.0, 560.0, 560.0]},
    },
    {
        "id": "plate-0",
        "family": "plate",
        "file": "plate-0.png",
        "truth_json": "plate-0.json",
    },
    {
        "id": "plate-1",
        "family": "plate",
        "file": "plate-1.png",
        "truth_json": "plate-1.json",
    },
    # Family C — Multi-View Prismatic Housings, Clevis & Hex
    {
        "id": "housing-0",
        "family": "prismatic",
        "synth": ("housing", 0),
        "file": "housing-0.png",
        "truth_json": "housing-0.json",
    },
    {
        "id": "housing-1",
        "family": "prismatic",
        "synth": ("housing", 1),
        "file": "housing-1.png",
        "truth_json": "housing-1.json",
    },
    {
        "id": "4264de9f_p081",
        "family": "prismatic",
        "file": "4264de9f_p081.png",
        "expected": {"length_mm": 92.0, "max_d_mm": 56.0},
    },
    {
        "id": "1c411279_p012",
        "family": "prismatic",
        "file": "1c411279_p012.png",
        "expected": {"bounds_sorted": [14.0, 17.0, 19.6]},
    },
    {
        "id": "part_07_korpus_gost",
        "family": "prismatic",
        "file": "part_07_korpus_gost.png",
        "expected": {"bounds_sorted": [56.0, 72.0, 92.0]},
    },
    # Family D — Welded Structural Brackets & Sheet Metal
    {
        "id": "welded_bracket",
        "family": "weldment",
        "file": "welded_bracket.png",
        "expected": {"expect_refusal": True},
    },
    {
        "id": "weldment-0",
        "family": "weldment",
        "synth": ("weldment", 0),
        "file": "weldment-0.png",
        "truth_json": "weldment-0.json",
    },
    {
        "id": "sheet_metal-0",
        "family": "weldment",
        "synth": ("sheet_metal", 0),
        "file": "sheet_metal-0.png",
        "truth_json": "sheet_metal-0.json",
    },
    # Family E — Multi-Part Assembly
    {
        "id": "asm_03_sborka_gost",
        "family": "assembly",
        "file": "asm_03_sborka_gost.png",
        "expected": {"assembly": True},
    },
]


async def ensure_synth_sheets(bench_dir: pathlib.Path) -> None:
    """Generate exact ground-truth synthetic sheets (housing, weldment) if missing."""
    from app.ai.verify_corpus.build import build_sample
    from app.ai.verify_corpus.synth import synth_spec

    for item in PACKAGE_MANIFEST:
        synth = item.get("synth")
        if not synth:
            continue
        png_path = bench_dir / item["file"]
        json_path = bench_dir / item["truth_json"]
        if png_path.exists() and json_path.exists():
            continue
        kind, seed = synth
        try:
            spec = synth_spec(kind, seed)
            sample = await build_sample(spec, dpi=300)
            png_path.write_bytes(sample.png)
            rep = (sample.truth or {}).get("report") or {}
            truth = {
                "kind": kind,
                "seed": seed,
                "spec": spec,
                "volume_mm3": rep.get("volume_mm3"),
                "bounds_mm": rep.get("bounds_mm"),
            }
            json_path.write_text(json.dumps(truth, ensure_ascii=False, indent=2))
            print(f"[SYNTH] Built {item['id']} -> {png_path.name}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[SYNTH] Failed {item['id']}: {exc}", flush=True)


def _sorted_bounds(bounds: Any) -> list[float] | None:
    if isinstance(bounds, dict) and all(k in bounds for k in ("x", "y", "z")):
        return sorted(round(float(bounds[k]), 2) for k in ("x", "y", "z"))
    if isinstance(bounds, list) and len(bounds) >= 3:
        return sorted(round(float(v), 2) for v in bounds[:3])
    return None


def _bounds_close(
    actual: list[float] | None, expected: list[float] | None, tol: float = 0.08
) -> bool | None:
    if not actual or not expected or len(actual) != 3 or len(expected) != 3:
        return None
    return all(abs(a - e) <= max(1.0, tol * max(abs(e), 1.0)) for a, e in zip(actual, expected))


async def eval_one(
    item: dict[str, Any],
    bench_dir: pathlib.Path,
    *,
    method: str = "views",
    overlay_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    import cv2
    import numpy as np

    from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
    from app.ai.cad_views.pipeline import digitize
    from app.ai.cad_views.reprojection import evaluate_reprojection
    from app.services.cad_kernel import CadKernelError, compile_candidate

    png_path = bench_dir / item["file"]
    if not png_path.exists():
        return {
            "id": item["id"],
            "family": item["family"],
            "ok": False,
            "error": f"missing {png_path}",
        }

    expected = dict(item.get("expected") or {})
    if item.get("truth_json") and (bench_dir / item["truth_json"]).exists():
        truth = json.loads((bench_dir / item["truth_json"]).read_text())
        rep = truth.get("report") if isinstance(truth.get("report"), dict) else truth
        if rep.get("bounds_mm"):
            expected["bounds_sorted"] = _sorted_bounds(rep["bounds_mm"])
        if rep.get("volume_mm3"):
            expected["volume_mm3"] = round(float(rep["volume_mm3"]), 1)

    t0 = time.monotonic()
    raw = png_path.read_bytes()
    gray = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return {"id": item["id"], "family": item["family"], "ok": False, "error": "decode_failed"}

    if method == "cad_api":
        from app.ai.cad_api_constructor.pipeline import run_cad_api_pipeline

        res = await run_cad_api_pipeline(gray)
        kr = res.kernel_report or {}
        rec: dict[str, Any] = {
            "id": item["id"],
            "family": item["family"],
            "method": "cad_api",
            "ok": res.ok,
            "refused": res.refused,
            "reason": res.reason,
            "sheet_kind": res.sheet_kind,
            "part_archetype": (res.part_info or {}).get("archetype"),
            "built_kind": "cad_api" if res.ok else None,
            "coverage_share": (res.coverage or {}).get("share"),
            "n_features": len(res.candidate.features) if res.candidate else 0,
            "has_bore": any(
                f.kind == "revolve" and (f.params.get("bore_points") or f.params.get("bore_runs"))
                for f in (res.candidate.features if res.candidate else [])
            ),
            "threads": [
                t.get("spec") for t in (kr.get("cosmetic_threads") or []) if isinstance(t, dict)
            ],
            "turns": res.turns,
            "expected": expected,
            "notes": (res.notes or [])[-5:],
        }
        if res.ok and res.artifacts is not None:
            rec["kernel_ok"] = True
            rec["has_topology"] = bool(getattr(res.artifacts, "topology", None))
            if overlay_dir is not None and res.overlay_png:
                overlay_dir.mkdir(parents=True, exist_ok=True)
                ov_path = overlay_dir / f"{item['id']}_overlay.png"
                ov_path.write_bytes(res.overlay_png)
                rec["overlay_path"] = str(ov_path)
            rec["volume_mm3"] = round(float(kr.get("volume_mm3") or 0.0), 1)
            rec["bounds_mm"] = kr.get("bounds_mm")
            rec["bounds_sorted"] = _sorted_bounds(rec["bounds_mm"])
            if expected.get("bounds_sorted"):
                rec["bounds_match"] = _bounds_close(rec["bounds_sorted"], expected["bounds_sorted"])
            elif expected.get("length_mm") and expected.get("max_d_mm") and rec["bounds_sorted"]:
                exp_s = sorted([expected["max_d_mm"], expected["max_d_mm"], expected["length_mm"]])
                rec["bounds_match"] = _bounds_close(rec["bounds_sorted"], exp_s)
        rec["elapsed_s"] = round(time.monotonic() - t0, 1)
        return rec

    result, reading, labels = await digitize(gray)
    prof = result.profile or {}
    rec: dict[str, Any] = {
        "id": item["id"],
        "family": item["family"],
        "ok": result.ok,
        "reason": result.reason,
        "sheet_kind": reading.sheet_kind,
        "part_archetype": getattr(reading, "part_archetype", None),
        "hollow_hint": getattr(reading, "hollow", None),
        "main_region": reading.main,
        "n_regions": len(reading.regions or []),
        "built_kind": prof.get("kind") or ("revolve" if result.ok else None),
        "source_box": prof.get("source_box"),
        "source_role": prof.get("role"),
        "coverage_share": (result.coverage or {}).get("share"),
        "n_features": len((result.candidate or {}).get("candidate", {}).get("features") or []),
        "has_bore": bool(prof.get("bore")),
        "expected": expected,
        "notes": (result.notes or [])[-5:],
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
                cand, confirm_assumptions=True, metadata={"source": "eval_multishape"}
            )
            rec["kernel_ok"] = True
            rec["has_topology"] = bool(art.topology)
            rec["volume_mm3"] = round(float((art.report or {}).get("volume_mm3") or 0.0), 1)
            rec["bounds_mm"] = (art.report or {}).get("bounds_mm")
            rec["bounds_sorted"] = _sorted_bounds(rec["bounds_mm"])
            if expected.get("bounds_sorted"):
                rec["bounds_match"] = _bounds_close(rec["bounds_sorted"], expected["bounds_sorted"])
            elif expected.get("length_mm") and expected.get("max_d_mm") and rec["bounds_sorted"]:
                exp_s = sorted([expected["max_d_mm"], expected["max_d_mm"], expected["length_mm"]])
                rec["bounds_match"] = _bounds_close(rec["bounds_sorted"], exp_s)
        except CadKernelError as exc:
            rec["kernel_ok"] = False
            rec["kernel_error"] = str(exc)[:240]

    rec["elapsed_s"] = round(time.monotonic() - t0, 1)
    return rec


async def main() -> int:
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--method", choices=("views", "cad_api"), default="views")
    parser.add_argument("--overlay-dir", type=pathlib.Path, default=None)
    args = parser.parse_args()

    args.dir.mkdir(parents=True, exist_ok=True)
    await ensure_synth_sheets(args.dir)

    items = [
        it
        for it in PACKAGE_MANIFEST
        if not args.only or it["id"] in args.only or it["family"] in args.only
    ]
    task = (
        AITask.CAD_SPEC_READ
        if get_routing_for(AITask.CAD_SPEC_READ).primary
        else AITask.DRAWING_ANALYSIS_VLM
    )
    results: list[dict[str, Any]] = []
    async with precision_task_session(task, reason="eval_multishape_3d_package"):
        for item in items:
            print(f"[BENCH] {item['family']}/{item['id']} ...", flush=True)
            rec = await eval_one(item, args.dir, method=args.method, overlay_dir=args.overlay_dir)
            results.append(rec)
            rp = rec.get("reprojection") or {}
            print(
                f"  -> ok={rec.get('ok')} kind={rec.get('built_kind')} kernel={rec.get('kernel_ok')} "
                f"bounds={rec.get('bounds_sorted')} match={rec.get('bounds_match')} "
                f"bore={rec.get('has_bore')} cov={rec.get('coverage_share')} "
                f"reproj={rp.get('body_supported')}/{rp.get('sheet_explained')} t={rec.get('elapsed_s')}s",
                flush=True,
            )

    summary = {
        "total": len(results),
        "built_ok": sum(1 for r in results if r.get("ok") and r.get("kernel_ok")),
        "bounds_match": sum(1 for r in results if r.get("bounds_match") is True),
        "reproj_ok": sum(
            1
            for r in results
            if ((r.get("reprojection") or {}).get("body_supported") or 0.0) >= 0.45
        ),
        "by_family": {},
    }
    for fam in ("rotation", "plate", "prismatic", "weldment", "assembly"):
        sub = [r for r in results if r.get("family") == fam]
        summary["by_family"][fam] = {
            "total": len(sub),
            "built_ok": sum(1 for r in sub if r.get("ok") and r.get("kernel_ok")),
            "bounds_match": sum(1 for r in sub if r.get("bounds_match") is True),
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2)
    )
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
