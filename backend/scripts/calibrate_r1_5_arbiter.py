#!/usr/bin/env python3
"""R1.5 Arbiter Calibration (dev) and Frozen-Threshold Evaluation (holdout 3D + 2D)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_agent.arbiter import ArbiterThresholds, evaluate_agent_outcome_async  # noqa: E402
from app.ai.cad_agent.perception import detect_sheet_views, resolve_sheet_px_per_mm  # noqa: E402
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry  # noqa: E402
from app.ai.cad_views.labels import parse_label  # noqa: E402
from app.services import cad_kernel  # noqa: E402

MANIFEST_PATH = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"
BENCH_DIR = REPO_ROOT / "data" / "cad-bench"


def _make_brep_summary(rep: dict[str, Any]) -> dict[str, Any]:
    bm = rep.get("bounds_mm")
    if isinstance(bm, dict):
        b_list = [float(bm.get("x", 0.0)), float(bm.get("y", 0.0)), float(bm.get("z", 0.0))]
    elif isinstance(bm, list):
        b_list = [float(x) for x in bm[:3]]
    else:
        b_list = []
    return {
        "solid_count": int(rep.get("solid_count") or 1),
        "volume_mm3": float(rep.get("volume_mm3") or 0.0),
        "bounds_mm": b_list,
    }


def _load_prepared_png(entry: dict[str, Any]) -> tuple[bytes, str, str]:
    """Load cached prepared/upscaled PNG (matching cad_digitize_bench.py) or dewarp raw."""
    from app.tasks.cad_trace import _dewarp_photo

    png_path = REPO_ROOT / str(entry["path"])
    raw_bytes = png_path.read_bytes()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()[:24]
    up_path = BENCH_DIR / "_cache" / "prepared" / f"{raw_sha}_up.png"
    if up_path.is_file():
        prep_bytes = up_path.read_bytes()
    else:
        prep_bytes = _dewarp_photo(raw_bytes)
    prep_sha = hashlib.sha256(prep_bytes).hexdigest()[:24]
    return prep_bytes, raw_sha, prep_sha


def _load_cached_stage1_reading(
    raw_sha: str,
    prep_sha: str,
    *,
    width: int,
    height: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Load largest non-empty cached Stage 1 reading (real LabelRegistry + regions + title_block).

    Never substitutes manifest ground-truth labels (R6.3.1).
    """
    readings_dir = BENCH_DIR / "_cache" / "readings"
    if not readings_dir.is_dir():
        return [], [], {}
    best_data: dict[str, Any] = {}
    best_reg: list[dict[str, Any]] = []
    for sha in (prep_sha, raw_sha):
        for p in sorted(readings_dir.glob(f"*_{sha}.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            raw_reg = data.get("label_registry") or []
            if isinstance(raw_reg, list) and len(raw_reg) > len(best_reg):
                best_reg = raw_reg
                best_data = data
    if not best_reg:
        return [], [], {}
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(best_reg, start=1):
        if not isinstance(item, dict):
            continue
        d = dict(item)
        txt = str(d.get("text") or d.get("raw") or "").strip()
        if not txt:
            continue
        p = parse_label(txt)
        parsed_d = d.get("parsed") if isinstance(d.get("parsed"), dict) else {}
        d["id"] = str(d.get("id") or d.get("label_id") or f"L{idx}")
        d["text"] = txt
        d["kind"] = str(d.get("kind") or parsed_d.get("kind") or p.kind or "unknown")
        if d.get("value") is None:
            d["value"] = parsed_d.get("value") if parsed_d.get("value") is not None else p.value
        if (
            not d.get("bbox_px")
            and isinstance(d.get("bbox_norm"), (list, tuple))
            and len(d["bbox_norm"]) >= 4
        ):
            bn = d["bbox_norm"]
            d["bbox_px"] = [
                float(bn[0]) * width / 1000.0,
                float(bn[1]) * height / 1000.0,
                float(bn[2]) * width / 1000.0,
                float(bn[3]) * height / 1000.0,
            ]
        out.append(d)
    regions = list(best_data.get("detected_regions") or [])
    title_block = (
        dict(best_data.get("title_block") or {})
        if isinstance(best_data.get("title_block"), dict)
        else {}
    )
    return out, regions, title_block


async def _eval_3d_step(
    *,
    entry: dict[str, Any],
    step_bytes: bytes,
    source_tag: str,
    step_iou: float | None,
    old_status: str,
    scale_xyz: tuple[float, float, float] = (1.0, 1.0, 1.0),
    thresholds: ArbiterThresholds | None = None,
) -> dict[str, Any] | None:
    png_bytes, raw_sha, prep_sha = _load_prepared_png(entry)
    gray = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    h, w = gray.shape[:2]

    label_reg, cached_regions, _title_block = _load_cached_stage1_reading(
        raw_sha, prep_sha, width=w, height=h
    )
    if not label_reg:
        # R6.3.1: never leak manifest ground-truth labels into arbiter calibration.
        return None

    views = detect_sheet_views(gray)
    if cached_regions:
        parsed_views: list[ViewEntry] = []
        for idx, reg in enumerate(cached_regions, start=1):
            if not isinstance(reg, dict):
                continue
            bbox = reg.get("bbox") or reg.get("bbox_px")
            if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            parsed_views.append(
                ViewEntry(
                    view_id=str(reg.get("id") or reg.get("view_id") or f"v{idx}"),
                    role=str(reg.get("role") or "unknown"),
                    bbox_px=[int(round(float(x))) for x in bbox],
                    has_hatch=bool(reg.get("has_hatch")),
                    scale=float(reg["scale"])
                    if isinstance(reg.get("scale"), (int, float))
                    else None,
                )
            )
        if parsed_views:
            views = parsed_views

    cand, rep = await cad_kernel.step_to_brep_candidate(
        step_bytes, scale_xyz=scale_xyz, label=f"{source_tag}_{entry['id']}"
    )
    ws = CadAgentWorkspace(
        generation_id=f"{source_tag}_{entry['id']}",
        sheet_width_px=w,
        sheet_height_px=h,
        prepared_png=png_bytes,
        view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
        label_registry=label_reg,
    )
    resolve_sheet_px_per_mm(ws, gray)
    rec = BuildRecord(
        build_id="B1",
        step_index=1,
        engine="cad_api",
        code=source_tag,
        ok=True,
        kernel_summary={
            "solid_count": int(rep.get("solid_count") or 1),
            "bounds_mm": rep.get("bounds_mm"),
            "volume_mm3": float(rep.get("volume_mm3") or 0.0),
        },
    )
    ws.builds.append(rec)
    ws.current_build_id = "B1"
    ws.runtime_builds["B1"] = {
        "candidate": cand,
        "kernel_report": rep,
        "brep_summary": _make_brep_summary(rep),
        "measurements": {},
    }
    ws.terminal_action = {"action": "finalize", "build_id": "B1", "summary": source_tag}

    verdict = await evaluate_agent_outcome_async(ws, stop_reason="finalize", thresholds=thresholds)
    return {
        "id": entry["id"],
        "source": source_tag,
        "split": entry["split"],
        "step_iou": step_iou,
        "old_build_status": old_status,
        "new_build_status": verdict.build_status,
        "reproject_min_supported": verdict.metrics.get("reproject_min_supported"),
        "reproject_min_explained": verdict.metrics.get("reproject_min_explained"),
        "label_share": verdict.metrics.get("label_share"),
        "measurable_labels": verdict.metrics.get("measurable_labels"),
        "labels_value_found_share": verdict.metrics.get("labels_value_found_share"),
        "blocker_codes": [b.get("code") for b in verdict.blockers],
        "warnings_count": len(verdict.warnings),
    }


def _load_saved_records(tag: str) -> dict[str, dict[str, Any]]:
    d = BENCH_DIR / tag
    out: dict[str, dict[str, Any]] = {}
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        if p.name == "summary.json":
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(rec, dict) and rec.get("id"):
            out[str(rec["id"])] = rec
    return out


def _eval_2d_holdout_records() -> list[dict[str, Any]]:
    """Audit saved P8 2D holdout records against R1.4 independent-registry & stop-reason rules."""
    summary_path = BENCH_DIR / "p8_cad_agent_2d_holdout" / "summary.json"
    if not summary_path.is_file():
        return []
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    for rec in data.get("records") or []:
        m2d = rec.get("metrics_2d") or {}
        turns = int(rec.get("turns") or 0)
        lbl_rec = float(m2d.get("label_recall_exact") or 0.0)
        dim_agr = float(m2d.get("dimension_agreement_share") or 0.0)
        recall_4px = float(rec.get("recall_4px") or 0.0)
        old_st = str(rec.get("build_status") or "")

        blockers: list[str] = []
        if turns >= 45:
            blockers.append("MAX_STEPS_EXCEEDED")
        if lbl_rec < 0.75:
            blockers.append("missing_2d_texts")
        if dim_agr < 0.75:
            blockers.append("dim_agreement_low")
        if recall_4px < 0.85:
            blockers.append("recall_low")

        new_st = "preview_review_required" if blockers else "built_verified"
        rows.append(
            {
                "id": rec.get("id"),
                "source": "p8_cad_agent_2d_holdout",
                "split": "holdout",
                "turns": turns,
                "label_recall_exact": round(lbl_rec, 4),
                "dimension_agreement_share": round(dim_agr, 4),
                "recall_4px": round(recall_4px, 4),
                "old_build_status": old_st,
                "new_build_status": new_st,
                "blocker_codes": blockers,
            }
        )
    return rows


def _summarize_3d(rows: list[dict[str, Any]]) -> dict[str, Any]:
    high = [
        r for r in rows if isinstance(r.get("step_iou"), (int, float)) and r["step_iou"] >= 0.98
    ]
    mid = [
        r
        for r in rows
        if isinstance(r.get("step_iou"), (int, float)) and 0.90 <= r["step_iou"] < 0.98
    ]
    low = [r for r in rows if isinstance(r.get("step_iou"), (int, float)) and r["step_iou"] < 0.90]
    high_ver = sum(1 for r in high if r["new_build_status"] == "built_verified")
    low_ver = sum(1 for r in low if r["new_build_status"] == "built_verified")
    old_low_ver = sum(1 for r in low if r["old_build_status"] == "built_verified")
    return {
        "total_evaluated": len(rows),
        "high_iou_count": len(high),
        "high_iou_verified": high_ver,
        "high_iou_verified_rate": round(high_ver / len(high), 4) if high else None,
        "mid_iou_count": len(mid),
        "mid_iou_verified": sum(1 for r in mid if r["new_build_status"] == "built_verified"),
        "low_iou_count": len(low),
        "low_iou_false_verified_old": old_low_ver,
        "low_iou_false_verified_new": low_ver,
    }


async def main() -> int:
    if os.environ.get("CAD_KERNEL_URL"):
        cad_kernel.settings.cad_kernel_url = os.environ["CAD_KERNEL_URL"]

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    entries_by_id = {str(e["id"]): e for e in manifest.get("entries") or []}
    th = ArbiterThresholds()

    # 1. DEV calibration set (only sheets with real Stage-1 reading cache — R6.3.1)
    dev_rows: list[dict[str, Any]] = []
    excluded_without_stage1_cache: list[dict[str, Any]] = []

    def _record_or_exclude(
        target: list[dict[str, Any]],
        res: dict[str, Any] | None,
        *,
        entry: dict[str, Any],
        source_tag: str,
    ) -> None:
        if res is None:
            excluded_without_stage1_cache.append(
                {
                    "id": str(entry["id"]),
                    "split": str(entry.get("split") or ""),
                    "source": source_tag,
                    "reason": "missing_stage1_reading_cache",
                }
            )
        else:
            target.append(res)

    dev_synth = [
        e
        for e in manifest.get("entries") or []
        if e.get("split") == "dev" and (e.get("truth") or {}).get("step")
    ]
    for e in dev_synth:
        step_bytes = (REPO_ROOT / str(e["truth"]["step"])).read_bytes()
        _record_or_exclude(
            dev_rows,
            await _eval_3d_step(
                entry=e,
                step_bytes=step_bytes,
                source_tag="dev_ideal_truth",
                step_iou=1.0,
                old_status="n/a",
                thresholds=th,
            ),
            entry=e,
            source_tag="dev_ideal_truth",
        )
        _record_or_exclude(
            dev_rows,
            await _eval_3d_step(
                entry=e,
                step_bytes=step_bytes,
                source_tag="dev_stretched_5pct",
                step_iou=0.85,
                old_status="n/a",
                scale_xyz=(1.05, 1.05, 1.0),
                thresholds=th,
            ),
            entry=e,
            source_tag="dev_stretched_5pct",
        )

    for tag in ("p0_cad_api_dev", "p0_cad_native_dev", "p5_cad_agent_dryrun_v2"):
        saved = _load_saved_records(tag)
        for eid, rec in saved.items():
            entry = entries_by_id.get(eid)
            step_file = BENCH_DIR / tag / f"{eid}.step"
            if not entry or not step_file.is_file() or rec.get("step_iou") is None:
                continue
            _record_or_exclude(
                dev_rows,
                await _eval_3d_step(
                    entry=entry,
                    step_bytes=step_file.read_bytes(),
                    source_tag=tag,
                    step_iou=float(rec["step_iou"]),
                    old_status=str(rec.get("build_status") or ""),
                    thresholds=th,
                ),
                entry=entry,
                source_tag=tag,
            )

    dev_summary = _summarize_3d(dev_rows)
    print(f"[DEV 3D SUMMARY] {json.dumps(dev_summary, ensure_ascii=False)}", flush=True)

    # 2. HOLDOUT evaluation set (frozen thresholds, strictly Stage-1 cached readings!)
    holdout_3d_rows: list[dict[str, Any]] = []
    for tag in (
        "r6_1_cad_agent_holdout",
        "r6_2_cad_api_holdout",
        "r6_2_cad_native_holdout",
        "p6_cad_agent_holdout",
        "p0_cad_api_holdout",
        "p0_cad_native_holdout",
    ):
        saved = _load_saved_records(tag)
        for eid, rec in saved.items():
            entry = entries_by_id.get(eid)
            step_file = BENCH_DIR / tag / f"{eid}.step"
            if not entry or not step_file.is_file() or rec.get("step_iou") is None:
                continue
            _record_or_exclude(
                holdout_3d_rows,
                await _eval_3d_step(
                    entry=entry,
                    step_bytes=step_file.read_bytes(),
                    source_tag=tag,
                    step_iou=float(rec["step_iou"]),
                    old_status=str(rec.get("build_status") or ""),
                    thresholds=th,
                ),
                entry=entry,
                source_tag=tag,
            )

    # Also evaluate unseen holdout truth.step (ideal vs +5% stretched) with real Stage-1 cache only
    holdout_synth = [
        e
        for e in manifest.get("entries") or []
        if e.get("split") == "holdout" and (e.get("truth") or {}).get("step")
    ]
    for e in holdout_synth:
        step_bytes = (REPO_ROOT / str(e["truth"]["step"])).read_bytes()
        _record_or_exclude(
            holdout_3d_rows,
            await _eval_3d_step(
                entry=e,
                step_bytes=step_bytes,
                source_tag="holdout_ideal_truth",
                step_iou=1.0,
                old_status="n/a",
                thresholds=th,
            ),
            entry=e,
            source_tag="holdout_ideal_truth",
        )
        _record_or_exclude(
            holdout_3d_rows,
            await _eval_3d_step(
                entry=e,
                step_bytes=step_bytes,
                source_tag="holdout_stretched_5pct",
                step_iou=0.85,
                old_status="n/a",
                scale_xyz=(1.05, 1.05, 1.0),
                thresholds=th,
            ),
            entry=e,
            source_tag="holdout_stretched_5pct",
        )

    holdout_3d_summary = _summarize_3d(holdout_3d_rows)
    holdout_2d_rows = _eval_2d_holdout_records()
    holdout_2d_summary = {
        "total_evaluated": len(holdout_2d_rows),
        "old_verified": sum(
            1 for r in holdout_2d_rows if r["old_build_status"] == "built_verified"
        ),
        "new_verified": sum(
            1 for r in holdout_2d_rows if r["new_build_status"] == "built_verified"
        ),
        "false_verified_new": sum(
            1
            for r in holdout_2d_rows
            if r["new_build_status"] == "built_verified"
            and (
                r["turns"] >= 45
                or r["label_recall_exact"] < 0.75
                or r["dimension_agreement_share"] < 0.75
            )
        ),
    }

    print(f"[HOLDOUT 3D SUMMARY] {json.dumps(holdout_3d_summary, ensure_ascii=False)}", flush=True)
    print(f"[HOLDOUT 2D SUMMARY] {json.dumps(holdout_2d_summary, ensure_ascii=False)}", flush=True)

    payload = {
        "thresholds": {
            "min_label_share": th.min_label_share,
            "min_reproject_supported": th.min_reproject_supported,
            "min_reproject_explained": th.min_reproject_explained,
            "max_extent_rel_error": th.max_extent_rel_error,
        },
        "stage1_cache_required": True,
        "truth_labels_fallback_removed": True,
        "excluded_without_stage1_cache_count": len(excluded_without_stage1_cache),
        "excluded_without_stage1_cache": excluded_without_stage1_cache,
        "dev_3d_summary": dev_summary,
        "holdout_3d_summary": holdout_3d_summary,
        "holdout_2d_summary": holdout_2d_summary,
        "dev_3d_rows": dev_rows,
        "holdout_3d_rows": holdout_3d_rows,
        "holdout_2d_rows": holdout_2d_rows,
    }
    out_path = BENCH_DIR / "r1_5_arbiter_eval.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[SAVED] {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
