#!/usr/bin/env python3
"""Re-score existing 3D benchmark tags with unified R1.1/R1.2/R1.5 independent metrics.

Loads each built ``<id>.step`` artifact via ``cad-kernel /step-to-brep``, runs
``_evaluate_r1_3d_metrics`` against the cached prepared sheet PNG and Stage 1
LabelRegistry, and writes updated per-sheet JSON + ``summary.json`` / ``summary.md``
so ``cad_api``, ``cad_native``, ``views``, and ``cad_agent`` are compared under
100% identical R1 metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import io
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_bench import (  # noqa: E402
    BenchManifest,
    aggregate_bench_records,
    render_summary_markdown,
    score_bbox_match,
)
from app.services import cad_kernel  # noqa: E402


def _load_bench_module() -> Any:
    script_path = REPO_ROOT / "backend" / "scripts" / "cad_digitize_bench.py"
    spec = importlib.util.spec_from_file_location("cad_digitize_bench_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_prepared_png(bench_root: Path, entry_path: str) -> tuple[bytes, np.ndarray, str, str]:
    from app.tasks.cad_trace import _dewarp_photo

    raw = (REPO_ROOT / entry_path).read_bytes()
    raw_sha = hashlib.sha256(raw).hexdigest()[:24]
    up_file = bench_root / "_cache" / "prepared" / f"{raw_sha}_up.png"
    prep = up_file.read_bytes() if up_file.is_file() else _dewarp_photo(raw)
    prep_sha = hashlib.sha256(prep).hexdigest()[:24]
    gray = np.asarray(Image.open(io.BytesIO(prep)).convert("L"))
    return prep, gray, raw_sha, prep_sha


def _load_best_stage1_reading(
    bench_mod: Any, bench_root: Path, prep: bytes, raw_sha: str, prep_sha: str
) -> Any | None:
    readings_dir = bench_root / "_cache" / "readings"
    if not readings_dir.is_dir():
        return None
    best_payload: dict[str, Any] | None = None
    best_len = -1
    for sha in (prep_sha, raw_sha):
        for p in sorted(readings_dir.glob(f"*_{sha}.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            reg = data.get("label_registry") or []
            if isinstance(reg, list) and len(reg) > best_len:
                best_len = len(reg)
                best_payload = data
    if best_payload is None:
        return None
    reading, _ = bench_mod._deserialize_sheet_reading(best_payload, prep)
    return reading


async def _rescore_tag(
    *,
    source_tag: str,
    out_tag: str,
    manifest_path: Path,
    bench_root: Path,
    skip_ids: set[str],
) -> None:
    bench_mod = _load_bench_module()
    manifest = BenchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    entries_by_id = {e.id: e for e in manifest.entries}

    src_dir = bench_root / source_tag
    out_dir = bench_root / out_tag
    out_dir.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    for rec_file in sorted(src_dir.glob("*.json")):
        if rec_file.name == "summary.json":
            continue
        rec = json.loads(rec_file.read_text(encoding="utf-8"))
        eid = str(rec.get("id") or rec_file.stem)
        entry = entries_by_id.get(eid)
        if entry is None:
            continue

        step_src = src_dir / f"{eid}.step"
        step_dst = out_dir / f"{eid}.step"
        if step_src.is_file() and step_src.resolve() != step_dst.resolve():
            shutil.copy2(step_src, step_dst)

        if eid in skip_ids:
            # Already freshly evaluated in out_dir
            existing_out = out_dir / f"{eid}.json"
            if existing_out.is_file():
                records.append(json.loads(existing_out.read_text(encoding="utf-8")))
                continue

        rec["has_step_truth"] = bool(entry.truth.step)
        if rec.get("built") and step_dst.is_file():
            prep, gray, raw_sha, prep_sha = _load_prepared_png(bench_root, entry.path)
            reading = _load_best_stage1_reading(bench_mod, bench_root, prep, raw_sha, prep_sha)
            step_bytes = step_dst.read_bytes()
            cand, kr = await cad_kernel.step_to_brep_candidate(step_bytes, label=eid)
            kr = dict(kr or {})
            if not kr.get("bounds_mm") and rec.get("bounds_mm"):
                kr["bounds_mm"] = rec["bounds_mm"]
            if not kr.get("volume_mm3") and rec.get("volume_mm3"):
                kr["volume_mm3"] = rec["volume_mm3"]
            rec["bbox_match"] = score_bbox_match(kr.get("bounds_mm"), entry.truth.bbox_mm)
            if entry.truth.step:
                truth_step_path = REPO_ROOT / entry.truth.step
                if truth_step_path.is_file():
                    try:
                        iou_res = await cad_kernel.compare_step_iou(
                            truth_step_path.read_bytes(), step_bytes
                        )
                        rec["step_iou"] = round(float(iou_res.get("iou", 0.0)), 4)
                        rec["step_iou_detail"] = iou_res
                    except Exception as exc:  # noqa: BLE001
                        rec["step_iou_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            lvf = dict(rec.get("labels_value_found") or rec.get("labels_at_place") or {})
            fallback_labels = list(getattr(reading, "extracted_labels", []) or [])
            lap, reproj, r1_status = await bench_mod._evaluate_r1_3d_metrics(
                prep,
                gray,
                cand,
                kr,
                precomputed_reading=reading,
                fallback_labels=fallback_labels,
                labels_value_found=lvf,
                generation_id=f"r1_rescore_{eid}",
            )
            rec["labels_value_found"] = lvf
            rec["labels_at_place"] = lap
            rec["reprojection"] = reproj
            rec["r1_independent_status"] = r1_status
            if rec.get("method") != "cad_agent":
                rec["build_status"] = (
                    "preview_review_required" if rec.get("degraded") else r1_status
                )
            print(
                f"[RESCORE] {out_tag}/{eid}: iou={rec.get('step_iou')} "
                f"lap={lap.get('share')} reproj_f1={reproj.get('f1')} status={rec.get('build_status')}",
                flush=True,
            )
        else:
            rec["bbox_match"] = score_bbox_match(None, entry.truth.bbox_mm)
            rec.setdefault("r1_independent_status", rec.get("build_status") or "")

        (out_dir / f"{eid}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        records.append(rec)

    summary = aggregate_bench_records(records, mode="3d")
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(
        render_summary_markdown(
            records,
            summary,
            tag=out_tag,
            method=str(records[0].get("method") or "3d"),
            split=str(records[0].get("split") or "holdout"),
            mode="3d",
        ),
        encoding="utf-8",
    )
    false_ver = [
        r["id"]
        for r in records
        if r.get("build_status") == "built_verified"
        and isinstance(r.get("step_iou"), (int, float))
        and float(r["step_iou"]) < 0.90
    ]
    print(
        f"[DONE] {out_tag}: n={len(records)} false_verified={false_ver} summary={json.dumps(summary)}",
        flush=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-tag", required=True)
    ap.add_argument("--out-tag", required=True)
    ap.add_argument("--manifest", default="cad-dataset-out/digitization-bench/manifest.json")
    ap.add_argument("--bench-root", default="data/cad-bench")
    ap.add_argument("--skip-ids", default="")
    args = ap.parse_args()
    skip = {s.strip() for s in args.skip_ids.split(",") if s.strip()}
    asyncio.run(
        _rescore_tag(
            source_tag=args.source_tag,
            out_tag=args.out_tag,
            manifest_path=REPO_ROOT / args.manifest,
            bench_root=REPO_ROOT / args.bench_root,
            skip_ids=skip,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
