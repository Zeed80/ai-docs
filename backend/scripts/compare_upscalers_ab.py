#!/usr/bin/env python3
"""Head-to-head A/B comparison of SeedVR2 vs kandinsky_imagesr_2_0_upscale_image (R4.5).

Evaluates low-quality / degraded engineering drawings across:
- raw (no upscale)
- seedvr2 (current SeedVR2 7B INT8 tiled workflow)
- kandinsky_imagesr_2_0 (Kandinsky-ImageSR-2.0-INT8-ConvRot + KandinskyImageSRScheduler)

Measures wall-clock speed, line thickness recovery, tile-agreement fidelity
(zero digit hallucination), and Stage 1 ``read_drawing_sheet`` label recall
against ground-truth labels. Saves side-by-side PNG outputs and JSON report
in ``data/cad-bench/r4_5_upscaler_ab/``.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_recognize.sheet_upscale import (  # noqa: E402
    agreement,
    main_line_px,
    upscale_sheet,
)
from app.config import settings  # noqa: E402

LOW_RES_SAMPLES: tuple[dict[str, Any], ...] = (
    {
        "id": "part_02_val_gost",
        "path": "test-drawings/part_02_val_gost.png",
        "truth_labels": ["Ø6k6", "Ø6,5g6", "58", "29,5", "24,5", "40,5", "R3,5", "2,5N9", "2,7"],
    },
    {
        "id": "part_03_vtulka_gost",
        "path": "test-drawings/part_03_vtulka_gost.png",
        "truth_labels": [
            "Ø16js7",
            "Ø15",
            "Ø13H7",
            "Ø11",
            "Ø29",
            "Ø22±0,1",
            "Ø2,5",
            "24",
            "4",
            "2",
            "6",
        ],
    },
    {
        "id": "part_05_krishka_gost",
        "path": "test-drawings/part_05_krishka_gost.png",
        "truth_labels": [
            "70",
            "60",
            "62",
            "Ø50",
            "Ø35",
            "R20",
            "R12,5",
            "Ø12",
            "40",
            "45",
            "Ø14",
            "65",
            "R10",
            "20",
            "31",
            "49",
            "115",
        ],
    },
    {
        "id": "synth_flange_2_jpeg150",
        "path": "cad-dataset-out/digitization-bench/assets/png/synth_flange_2_jpeg150.png",
        "truth_labels": None,  # loaded from manifest/ir
    },
    {
        "id": "synth_shaft_0_jpeg150",
        "path": "cad-dataset-out/digitization-bench/assets/png/synth_shaft_0_jpeg150.png",
        "truth_labels": None,
    },
)


def _norm_lbl(s: str) -> str:
    t = str(s or "").strip().lower().replace(",", ".").replace(" ", "")
    t = t.replace("⌀", "ø").replace("φ", "ø").replace("ф", "ø").replace("×", "x")
    return re.sub(r"\s+", "", t)


def _score_label_recall(truth: list[str], pred: list[str]) -> dict[str, Any]:
    if not truth:
        return {"matched": 0, "total": 0, "recall": None}
    pred_norm = [_norm_lbl(p) for p in pred if str(p or "").strip()]
    matched = 0
    missed: list[str] = []
    for t in truth:
        nt = _norm_lbl(t)
        if any(nt == pn or (len(nt) >= 2 and nt in pn) for pn in pred_norm):
            matched += 1
        else:
            missed.append(t)
    return {
        "matched": matched,
        "total": len(truth),
        "recall": round(matched / len(truth), 4),
        "missed": missed,
    }


def _load_truth_labels(sample: dict[str, Any]) -> list[str]:
    if sample.get("truth_labels"):
        return list(sample["truth_labels"])
    ir_path = (
        REPO_ROOT
        / "cad-dataset-out"
        / "digitization-bench"
        / "assets"
        / "ir"
        / f"{sample['id']}.ir.json"
    )
    if ir_path.is_file():
        from app.ai.cad_bench import extract_ir_texts
        from app.ai.cad_ir.schema import CadIR

        ir = CadIR.model_validate_json(ir_path.read_text(encoding="utf-8"))
        return list(dict.fromkeys(extract_ir_texts(ir)))
    return []


async def _main_async() -> int:
    from app.ai.cad_api_constructor.pipeline import read_drawing_sheet
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.router import ai_router
    from app.ai.schemas import AITask

    out_dir = REPO_ROOT / "data" / "cad-bench" / "r4_5_upscaler_ab"
    out_dir.mkdir(parents=True, exist_ok=True)
    comfy_url = settings.comfyui_url

    # Pass 1 (ComfyUI only, zero GPU thrashing): upscale all samples with SeedVR2 and Kandinsky 2.0
    variants: dict[str, dict[str, dict[str, Any]]] = {}
    for sample in LOW_RES_SAMPLES:
        sid = sample["id"]
        raw_bytes = (REPO_ROOT / sample["path"]).read_bytes()
        gray_orig = np.asarray(Image.open(io.BytesIO(raw_bytes)).convert("L"))
        orig_line = round(main_line_px(gray_orig), 2)
        variants[sid] = {
            "none": {
                "png": raw_bytes,
                "applied": False,
                "factor": 1,
                "seconds": 0.0,
                "line_px": orig_line,
                "line_after_px": orig_line,
                "agreement": {"worst_tile": 1.0, "tile_p1": 1.0, "tiles": 0.0},
                "reason": "baseline",
            }
        }
        for vname, eng, creat in (
            ("seedvr2", "seedvr2", 2.0),
            ("kandinsky_c2", "kandinsky_imagesr_2_0", 2.0),
            ("kandinsky_c4", "kandinsky_imagesr_2_0", 4.0),
        ):
            print(f"[UPSCALE] {sid} :: {vname} ...", flush=True)
            res = upscale_sheet(
                raw_bytes,
                comfy_url=comfy_url,
                min_line_px=4.5,
                timeout_s=300,
                engine=eng,
                creativity=creat,
            )
            png_out = res.content
            (out_dir / f"{sid}_{vname}.png").write_bytes(png_out)
            gray_up = np.asarray(Image.open(io.BytesIO(png_out)).convert("L"))
            agr = res.agreement or agreement(gray_orig, gray_up)
            variants[sid][vname] = {
                "png": png_out,
                "applied": bool(res.applied),
                "factor": int(res.factor),
                "seconds": round(float(res.seconds), 2),
                "line_px": round(float(res.line_px), 2),
                "line_after_px": round(float(res.line_after_px or main_line_px(gray_up)), 2),
                "agreement": {k: round(float(v), 4) for k, v in agr.items()},
                "reason": res.reason,
                "size_px": [int(gray_up.shape[1]), int(gray_up.shape[0])],
            }
            print(
                f"[UPSCALE DONE] {sid}::{vname}: applied={res.applied} x{res.factor} "
                f"t={res.seconds:.1f}s line={res.line_px:.2f}->{res.line_after_px:.2f} "
                f"worst_tile={agr.get('worst_tile', 0):.3f} ({res.reason})",
                flush=True,
            )

    # Pass 2 (Strata warm session): run Stage 1 read_drawing_sheet on all variants
    records: list[dict[str, Any]] = []
    async with precision_task_session(AITask.CAD_SPEC_READ, reason="r4_5.upscaler_ab"):
        for sample in LOW_RES_SAMPLES:
            sid = sample["id"]
            truth = _load_truth_labels(sample)
            row: dict[str, Any] = {
                "id": sid,
                "path": sample["path"],
                "truth_count": len(truth),
                "variants": {},
            }
            for vname, info in variants[sid].items():
                print(f"[STAGE1] {sid} :: {vname} ...", flush=True)
                gray_v = np.asarray(Image.open(io.BytesIO(info["png"])).convert("L"))
                t0 = time.monotonic()
                reading = await read_drawing_sheet(
                    gray_v, router=ai_router, stage_prefix=f"ab_{vname}"
                )
                s1_s = round(time.monotonic() - t0, 2)
                pred_labels = list(getattr(reading, "extracted_labels", []) or [])
                if not pred_labels and getattr(reading, "label_registry", None) is not None:
                    reg = reading.label_registry
                    items = reg.to_dict() if hasattr(reg, "to_dict") else list(reg)
                    pred_labels = [
                        str(it.get("text") or "") for it in items if isinstance(it, dict)
                    ]
                score = _score_label_recall(truth, pred_labels)
                row["variants"][vname] = {
                    **{k: v for k, v in info.items() if k != "png"},
                    "stage1_s": s1_s,
                    "pred_labels_count": len(pred_labels),
                    "label_recall": score,
                }
                print(
                    f"[STAGE1 DONE] {sid}::{vname}: recall={score.get('recall')} "
                    f"({score.get('matched')}/{score.get('total')}) s1={s1_s}s",
                    flush=True,
                )
            records.append(row)

    # Aggregate summary per variant
    summary: dict[str, Any] = {}
    for vname in ("none", "seedvr2", "kandinsky_c2", "kandinsky_c4"):
        ups_s = [r["variants"][vname]["seconds"] for r in records]
        recalls = [
            r["variants"][vname]["label_recall"]["recall"]
            for r in records
            if r["variants"][vname]["label_recall"]["recall"] is not None
        ]
        applied = sum(1 for r in records if r["variants"][vname]["applied"])
        worst_tiles = [r["variants"][vname]["agreement"].get("worst_tile", 0.0) for r in records]
        summary[vname] = {
            "applied_count": applied,
            "mean_upscale_s": round(sum(ups_s) / len(ups_s), 2),
            "mean_label_recall": round(sum(recalls) / len(recalls), 4) if recalls else None,
            "min_worst_tile": round(min(worst_tiles), 4) if worst_tiles else None,
        }

    report = {"summary": summary, "records": records}
    report_path = out_dir / "summary.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[DONE] {report_path}\n{json.dumps(summary, ensure_ascii=False, indent=2)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main_async()))
