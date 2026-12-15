#!/usr/bin/env python3
"""Ground-truth STEP Volumetric IoU benchmark comparing cad_api vs cad_native.

Generates (or reuses) synthetic ground-truth CAD drawings + STEP solids via
``synth_spec -> feature_tree_from_spec -> compile_candidate`` and
``build_sample``, evaluates both 3D reconstruction engines on the raster sheets,
computes aligned 3D Volumetric IoU against the ground-truth STEP via
``compare_step_iou``, and writes per-sample JSON + ``summary.md`` /
``summary.json``.

Usage:
    python backend/scripts/cad_step_iou_eval.py --out /tmp/step_iou_eval
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

SUPPORTED_METHODS = ("cad_api", "cad_native")


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.1%}"
    return "-"


def _fmt_float(val: Any, digits: int = 3) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "-"


def _fmt_ok(rec: dict[str, Any] | None) -> str:
    if not rec:
        return "-"
    if rec.get("ok"):
        return "yes"
    if rec.get("refused"):
        return "refused"
    return "NO"


async def _prepare_dataset(
    dataset_dir: Path,
    kinds: list[str],
    seeds: list[int],
    *,
    dpi: int,
) -> list[dict[str, Any]]:
    from app.ai.cad_solid import feature_tree_from_spec
    from app.ai.verify_corpus.build import build_sample
    from app.ai.verify_corpus.synth import synth_spec
    from app.services.cad_kernel import compile_candidate

    dataset_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []

    for kind in kinds:
        for seed in seeds:
            sample_id = f"{kind}_{seed}"
            png_path = dataset_dir / f"{sample_id}.png"
            step_path = dataset_dir / f"{sample_id}.step"
            truth_path = dataset_dir / f"{sample_id}_truth.json"

            if png_path.is_file() and step_path.is_file():
                print(f"[DATA] reuse {sample_id}", flush=True)
                items.append(
                    {
                        "sample_id": sample_id,
                        "kind": kind,
                        "seed": seed,
                        "png_path": png_path,
                        "step_path": step_path,
                        "truth_path": truth_path,
                    }
                )
                continue

            print(f"[DATA] generate {sample_id} (dpi={dpi}) ...", flush=True)
            spec = synth_spec(kind, seed)
            cand = feature_tree_from_spec(spec)
            if cand is None:
                raise RuntimeError(f"feature_tree_from_spec returned None for {sample_id}")

            art = await compile_candidate(
                cand,
                confirm_assumptions=True,
                metadata={"source": "step_iou_truth", "sample_id": sample_id},
            )
            sample = await build_sample(spec, dpi=dpi, true_orientation=True)

            png_path.write_bytes(sample.png)
            step_path.write_bytes(art.step)
            truth_path.write_text(
                json.dumps(sample.truth, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            items.append(
                {
                    "sample_id": sample_id,
                    "kind": kind,
                    "seed": seed,
                    "png_path": png_path,
                    "step_path": step_path,
                    "truth_path": truth_path,
                }
            )

    return items


async def _eval_sample(
    item: dict[str, Any],
    method_dir: Path,
    *,
    method: str,
    budget_s: float,
) -> dict[str, Any]:
    from app.ai.cad_api_constructor.inspection import evaluate_unified_kernel_coverage
    from app.ai.cad_api_constructor.pipeline import run_cad_api_pipeline
    from app.ai.cad_native.pipeline import run_cad_native_pipeline
    from app.services.cad_kernel import compare_step_iou

    sample_id = str(item["sample_id"])
    kind = str(item["kind"])
    seed = int(item["seed"])
    png_path = Path(item["png_path"])
    truth_step = Path(item["step_path"]).read_bytes()

    gray = np.asarray(Image.open(png_path).convert("L"))
    runner_fn = run_cad_native_pipeline if method == "cad_native" else run_cad_api_pipeline

    started = time.monotonic()
    try:
        res = await runner_fn(gray, enable_visual_audit=True, budget_s=budget_s)
        elapsed_s = round(time.monotonic() - started, 2)

        kr = res.kernel_report or {}
        kcov = evaluate_unified_kernel_coverage(list(res.labels or []), kr)
        reason = str(res.reason or "")
        iou_res: dict[str, Any] = {}

        step_bytes = getattr(res.artifacts, "step", None) if res.artifacts is not None else None
        if res.ok and step_bytes:
            (method_dir / f"{sample_id}.step").write_bytes(step_bytes)
            try:
                iou_res = await compare_step_iou(truth_step, step_bytes)
            except Exception as exc:  # noqa: BLE001
                iou_err = f"compare_step_iou {type(exc).__name__}: {exc}"
                reason = f"{reason}; {iou_err}".strip("; ")

        record: dict[str, Any] = {
            "sample_id": sample_id,
            "kind": kind,
            "seed": seed,
            "method": method,
            "ok": bool(res.ok),
            "refused": bool(res.refused),
            "degraded": bool(getattr(res, "degraded", False)),
            "iou": iou_res.get("iou"),
            "volume_ratio": iou_res.get("volume_ratio"),
            "bbox_l1_error_mm": iou_res.get("bbox_l1_error_mm"),
            "truth_volume_mm3": iou_res.get("truth_volume_mm3"),
            "pred_volume_mm3": iou_res.get("pred_volume_mm3"),
            "kernel_coverage_share": kcov.get("share"),
            "elapsed_s": elapsed_s,
            "turns": int(res.turns or 0),
            "reason": reason,
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_s = round(time.monotonic() - started, 2)
        record = {
            "sample_id": sample_id,
            "kind": kind,
            "seed": seed,
            "method": method,
            "ok": False,
            "refused": False,
            "degraded": True,
            "iou": None,
            "volume_ratio": None,
            "bbox_l1_error_mm": None,
            "truth_volume_mm3": None,
            "pred_volume_mm3": None,
            "kernel_coverage_share": None,
            "elapsed_s": elapsed_s,
            "turns": 0,
            "reason": f"EXCEPTION {type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-2000:],
        }

    (method_dir / f"{sample_id}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return record


def _aggregate_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(records)
    ok_count = sum(1 for r in records if r.get("ok"))
    ious = [float(r["iou"]) for r in records if isinstance(r.get("iou"), (int, float))]
    vol_ratios = [
        float(r["volume_ratio"]) for r in records if isinstance(r.get("volume_ratio"), (int, float))
    ]
    bbox_errs = [
        float(r["bbox_l1_error_mm"])
        for r in records
        if isinstance(r.get("bbox_l1_error_mm"), (int, float))
    ]
    kcovs = [
        float(r["kernel_coverage_share"])
        for r in records
        if isinstance(r.get("kernel_coverage_share"), (int, float))
    ]
    elapsed = [
        float(r["elapsed_s"]) for r in records if isinstance(r.get("elapsed_s"), (int, float))
    ]
    return {
        "count": count,
        "ok_count": ok_count,
        "ok_rate": round(ok_count / count, 4) if count else None,
        "iou_count": len(ious),
        "mean_iou": _mean(ious),
        "mean_volume_ratio": _mean(vol_ratios),
        "mean_bbox_l1_error_mm": _mean(bbox_errs),
        "mean_kernel_coverage_share": _mean(kcovs),
        "mean_elapsed_s": round(sum(elapsed) / len(elapsed), 2) if elapsed else None,
    }


def _write_summaries(
    out_dir: Path,
    dataset_items: list[dict[str, Any]],
    methods: list[str],
    records_by_method: dict[str, list[dict[str, Any]]],
    *,
    kinds: list[str],
    seeds: list[int],
    budget_s: float,
    dpi: int,
) -> None:
    by_method_sample: dict[str, dict[str, dict[str, Any]]] = {
        m: {str(r["sample_id"]): r for r in recs} for m, recs in records_by_method.items()
    }

    per_kind_averages: dict[str, dict[str, dict[str, Any]]] = {}
    overall_averages: dict[str, dict[str, Any]] = {}
    for method in methods:
        recs = records_by_method.get(method, [])
        overall_averages[method] = _aggregate_metrics(recs)
        per_kind_averages[method] = {
            kind: _aggregate_metrics([r for r in recs if r.get("kind") == kind]) for kind in kinds
        }

    summary_payload = {
        "config": {
            "kinds": kinds,
            "seeds": seeds,
            "methods": methods,
            "budget_s": budget_s,
            "dpi": dpi,
        },
        "overall_averages": overall_averages,
        "per_kind_averages": per_kind_averages,
        "samples": [
            {
                "sample_id": item["sample_id"],
                "kind": item["kind"],
                "seed": item["seed"],
                "results": {
                    m: by_method_sample.get(m, {}).get(str(item["sample_id"])) for m in methods
                },
            }
            for item in dataset_items
        ],
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines: list[str] = [
        "# CAD Ground-Truth STEP Volumetric IoU Benchmark",
        "",
        f"Samples: **{len(dataset_items)}** (`kinds={','.join(kinds)}`, `seeds={','.join(map(str, seeds))}`, "
        f"`dpi={dpi}`, `budget_s={budget_s:.0f}`)",
        "",
        "## Per-Sample Comparison",
        "",
    ]

    header_cols = ["sample_id"]
    for m in methods:
        header_cols.extend([f"{m} ok", f"{m} IoU", f"{m} vol_ratio", f"{m} kcov", f"{m} time (s)"])
    lines.append("| " + " | ".join(header_cols) + " |")
    lines.append("| " + " | ".join("---" for _ in header_cols) + " |")

    for item in dataset_items:
        sid = str(item["sample_id"])
        row = [f"`{sid}`"]
        for m in methods:
            rec = by_method_sample.get(m, {}).get(sid)
            row.extend(
                [
                    _fmt_ok(rec),
                    _fmt_float(rec.get("iou") if rec else None, 4),
                    _fmt_float(rec.get("volume_ratio") if rec else None, 4),
                    _fmt_pct(rec.get("kernel_coverage_share") if rec else None),
                    _fmt_float(rec.get("elapsed_s") if rec else None, 1),
                ]
            )
        lines.append("| " + " | ".join(row) + " |")

    lines.extend(["", "## Per-Kind Averages", ""])
    kind_cols = ["kind"]
    for m in methods:
        kind_cols.extend([f"{m} ok", f"{m} IoU", f"{m} vol_ratio", f"{m} kcov", f"{m} time (s)"])
    lines.append("| " + " | ".join(kind_cols) + " |")
    lines.append("| " + " | ".join("---" for _ in kind_cols) + " |")

    for kind in kinds:
        row = [f"`{kind}`"]
        for m in methods:
            agg = per_kind_averages[m][kind]
            row.extend(
                [
                    f"{agg['ok_count']}/{agg['count']}",
                    _fmt_float(agg.get("mean_iou"), 4),
                    _fmt_float(agg.get("mean_volume_ratio"), 4),
                    _fmt_pct(agg.get("mean_kernel_coverage_share")),
                    _fmt_float(agg.get("mean_elapsed_s"), 1),
                ]
            )
        lines.append("| " + " | ".join(row) + " |")

    lines.extend(["", "## Overall Averages", ""])
    lines.append(
        "| method | ok | mean IoU | mean vol_ratio | mean bbox_l1 (mm) | mean kcov | mean time (s) |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for m in methods:
        agg = overall_averages[m]
        lines.append(
            f"| `{m}` | {agg['ok_count']}/{agg['count']} | {_fmt_float(agg.get('mean_iou'), 4)} "
            f"| {_fmt_float(agg.get('mean_volume_ratio'), 4)} "
            f"| {_fmt_float(agg.get('mean_bbox_l1_error_mm'), 3)} "
            f"| {_fmt_pct(agg.get('mean_kernel_coverage_share'))} "
            f"| {_fmt_float(agg.get('mean_elapsed_s'), 1)} |"
        )

    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _main_async(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    kinds = _parse_csv(args.kinds)
    seeds = [int(s) for s in _parse_csv(args.seeds)]
    methods = _parse_csv(args.methods)
    for m in methods:
        if m not in SUPPORTED_METHODS:
            raise ValueError(f"Unsupported method {m!r}; expected one of {SUPPORTED_METHODS}")

    dataset_items = await _prepare_dataset(
        out_dir / "dataset",
        kinds,
        seeds,
        dpi=int(args.dpi),
    )

    records_by_method: dict[str, list[dict[str, Any]]] = {m: [] for m in methods}
    for method in methods:
        method_dir = out_dir / method
        method_dir.mkdir(parents=True, exist_ok=True)
        for item in dataset_items:
            print(f"[RUN] {method} {item['sample_id']} ...", flush=True)
            rec = await _eval_sample(
                item,
                method_dir,
                method=method,
                budget_s=float(args.budget_s),
            )
            records_by_method[method].append(rec)
            print(
                f"[DONE] {method} {rec['sample_id']}: ok={rec['ok']} "
                f"iou={rec['iou']} vol_ratio={rec['volume_ratio']} "
                f"bbox_l1={rec['bbox_l1_error_mm']} kcov={rec['kernel_coverage_share']} "
                f"turns={rec['turns']} elapsed={rec['elapsed_s']}s",
                flush=True,
            )

    _write_summaries(
        out_dir,
        dataset_items,
        methods,
        records_by_method,
        kinds=kinds,
        seeds=seeds,
        budget_s=float(args.budget_s),
        dpi=int(args.dpi),
    )
    print(f"Summary written to {out_dir / 'summary.md'} and {out_dir / 'summary.json'}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run ground-truth STEP Volumetric IoU benchmark for CAD digitization engines."
    )
    parser.add_argument("--out", default="/tmp/step_iou_eval", help="Output directory")
    parser.add_argument(
        "--kinds",
        default="housing,shaft,flange,plate",
        help="Comma-separated synthetic part kinds",
    )
    parser.add_argument(
        "--seeds",
        default="0,1",
        help="Comma-separated integer seeds",
    )
    parser.add_argument(
        "--methods",
        default="cad_api,cad_native",
        help="Comma-separated methods to evaluate (cad_api,cad_native)",
    )
    parser.add_argument(
        "--budget-s",
        type=float,
        default=480.0,
        help="Per-drawing time budget in seconds",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=300,
        help="Rasterization DPI for synthetic sheets",
    )
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
