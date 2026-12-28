#!/usr/bin/env python3
"""Build the unified CAD digitization benchmark corpus & manifest (P0.1).

Collects strictly open-source and synthetic drawings (never private customer
files from cleanup_test_files / test_vector_files / example-invoices / /tmp),
generates deterministic synthetic STEP + 2D CadIR + DXF + photo/JPEG-degraded
truth assets, validates privacy and split ratios, and writes:
    cad-dataset-out/digitization-bench/manifest.json
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_bench import (  # noqa: E402
    BenchEntry,
    BenchManifest,
    BenchTruth,
    validate_manifest_contract,
)

# Deterministic synthetic STEP+IR parts:
# seeds 0..1 were previously evaluated in cad_step_iou_eval -> keep in dev;
# seeds 2..3 are fresh unseen holdout parts.
SYNTH_CLEAN_SPECS: tuple[tuple[str, int, str, list[str]], ...] = (
    ("housing", 0, "dev", ["3d", "2d"]),
    ("housing", 1, "dev", ["3d", "2d"]),
    ("shaft", 0, "dev", ["3d", "2d"]),
    ("shaft", 1, "dev", ["3d", "2d"]),
    ("flange", 0, "dev", ["3d", "2d"]),
    ("flange", 1, "dev", ["3d", "2d"]),
    ("plate", 0, "dev", ["3d", "2d"]),
    ("plate", 1, "dev", ["3d", "2d"]),
    ("housing", 2, "holdout", ["3d", "2d"]),
    ("shaft", 2, "holdout", ["3d", "2d"]),
    ("flange", 2, "holdout", ["3d", "2d"]),
    ("plate", 2, "holdout", ["3d", "2d"]),
    ("shaft", 3, "holdout", ["3d"]),
)

SYNTH_PHOTO_3D_SPECS: tuple[tuple[str, int, str], ...] = (
    ("shaft", 0, "dev"),
    ("plate", 0, "dev"),
    ("housing", 2, "holdout"),
    ("flange", 2, "holdout"),
)

SYNTH_JPEG150_2D_SPECS: tuple[tuple[str, int, str], ...] = (
    ("shaft", 0, "dev"),
    ("flange", 2, "holdout"),
)

DXF_2D_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("dxf_gear_detail", "example-drawings/gear_detail.dxf", "gear", "dev"),
    ("dxf_threaded_shaft", "example-drawings/threaded_shaft.dxf", "shaft", "holdout"),
)


def _rel(path: Path) -> str:
    return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()


def _det_seed(key: str) -> int:
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:4], "big")


def _extract_bounds_list(report: dict[str, Any] | None) -> list[float] | None:
    if not isinstance(report, dict):
        return None
    b = report.get("bounds_mm")
    if isinstance(b, dict):
        vals = [b.get("x"), b.get("y"), b.get("z")]
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in vals):
            return [round(float(v), 4) for v in vals]
    if isinstance(b, (list, tuple)) and len(b) == 3:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in b):
            return [round(float(v), 4) for v in b]
    return None


async def _build_synthetic_assets(
    assets_dir: Path,
    *,
    dpi: int,
    force: bool,
) -> tuple[list[BenchEntry], dict[str, dict[str, Any]]]:
    from app.ai.cad_ir.dxf_render import render_ir_to_dxf
    from app.ai.cad_ir.resize import resize_ir
    from app.ai.cad_ir.schema import CadIR
    from app.ai.cad_ir.sheet_from_solid import PAPER_PX_PER_MM, build_sheet_from_solid
    from app.ai.cad_solid import feature_tree_from_spec
    from app.ai.verify_corpus.degrade import degrade, step_by_name
    from app.ai.verify_corpus.render import render_sheet
    from app.ai.verify_corpus.synth import synth_spec
    from app.services.cad_kernel import compile_candidate

    png_dir = assets_dir / "png"
    step_dir = assets_dir / "step"
    ir_dir = assets_dir / "ir"
    dxf_dir = assets_dir / "dxf"
    truth_dir = assets_dir / "truth"
    for d in (png_dir, step_dir, ir_dir, dxf_dir, truth_dir):
        d.mkdir(parents=True, exist_ok=True)

    entries: list[BenchEntry] = []
    clean_cache: dict[str, dict[str, Any]] = {}

    for kind, seed, split, modes in SYNTH_CLEAN_SPECS:
        sid = f"synth_{kind}_{seed}"
        png_path = png_dir / f"{sid}.png"
        step_path = step_dir / f"{sid}.step"
        ir_path = ir_dir / f"{sid}.ir.json"
        dxf_path = dxf_dir / f"{sid}.dxf"
        truth_meta_path = truth_dir / f"{sid}_meta.json"

        if (
            not force
            and png_path.is_file()
            and step_path.is_file()
            and ir_path.is_file()
            and dxf_path.is_file()
            and truth_meta_path.is_file()
        ):
            meta = json.loads(truth_meta_path.read_text(encoding="utf-8"))
            print(f"[REUSE] {sid}", flush=True)
        else:
            print(f"[BUILD] {sid} (dpi={dpi}) ...", flush=True)
            spec = synth_spec(kind, seed)
            candidate = feature_tree_from_spec(spec)
            if candidate is None:
                raise RuntimeError(f"feature_tree_from_spec returned None for {sid}")
            artifacts = await compile_candidate(
                candidate,
                confirm_assumptions=True,
                metadata={"source": "digitization_bench", "sample_id": sid},
            )
            sheet = await build_sheet_from_solid(
                candidate, spec, artifacts.report, true_orientation=True
            )
            if sheet is None:
                raise RuntimeError(f"build_sheet_from_solid returned None for {sid}")

            rendered = render_sheet(sheet.ir, dpi=dpi, ir_px_per_mm=PAPER_PX_PER_MM)
            aligned_ir = resize_ir(sheet.ir, rendered.width_px, rendered.height_px)
            aligned_ir.scale = 25.4 / (float(dpi) * float(sheet.plan.ratio))

            png_path.write_bytes(rendered.png)
            step_path.write_bytes(artifacts.step)
            ir_path.write_text(aligned_ir.model_dump_json(indent=1), encoding="utf-8")
            dxf_path.write_bytes(render_ir_to_dxf(aligned_ir))

            bbox_mm = _extract_bounds_list(artifacts.report)
            meta = {
                "bbox_mm": bbox_mm,
                "labels": rendered.labels,
                "ratio": float(sheet.plan.ratio),
                "dpi": dpi,
                "image_size_px": [rendered.width_px, rendered.height_px],
                "px_per_part_mm": (dpi / 25.4) * float(sheet.plan.ratio),
            }
            truth_meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        clean_cache[sid] = {
            "png_path": png_path,
            "step_path": step_path,
            "ir_path": ir_path,
            "dxf_path": dxf_path,
            "meta": meta,
            "kind": kind,
        }
        entries.append(
            BenchEntry(
                id=sid,
                path=_rel(png_path),
                modes=list(modes),  # type: ignore[arg-type]
                kind="detail",
                class_hint=kind,
                split=split,  # type: ignore[arg-type]
                source="synth-step",
                degradation="clean",
                truth=BenchTruth(
                    step=_rel(step_path),
                    bbox_mm=meta.get("bbox_mm"),
                    labels=meta.get("labels"),
                    ir_json=_rel(ir_path) if "2d" in modes else None,
                    ir_dxf=_rel(dxf_path) if "2d" in modes else None,
                ),
            )
        )

    # Photo-degraded 3D entries
    photo_step = step_by_name("photo")
    for kind, seed, split in SYNTH_PHOTO_3D_SPECS:
        base_sid = f"synth_{kind}_{seed}"
        sid = f"{base_sid}_photo"
        base = clean_cache[base_sid]
        png_path = png_dir / f"{sid}.png"
        truth_meta_path = truth_dir / f"{sid}_meta.json"

        if not force and png_path.is_file() and truth_meta_path.is_file():
            meta = json.loads(truth_meta_path.read_text(encoding="utf-8"))
            print(f"[REUSE] {sid}", flush=True)
        else:
            print(f"[BUILD] {sid} (photo degradation) ...", flush=True)
            deg_png, moved_truth = degrade(
                base["png_path"].read_bytes(),
                base["meta"],
                photo_step,
                seed=_det_seed(f"{sid}:photo"),
            )
            png_path.write_bytes(deg_png)
            meta = moved_truth
            truth_meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        entries.append(
            BenchEntry(
                id=sid,
                path=_rel(png_path),
                modes=["3d"],
                kind="detail",
                class_hint=kind,
                split=split,  # type: ignore[arg-type]
                source="synth-step-photo",
                degradation="photo",
                truth=BenchTruth(
                    step=_rel(base["step_path"]),
                    bbox_mm=base["meta"].get("bbox_mm"),
                    labels=meta.get("labels"),
                ),
            )
        )

    # JPEG-150 degraded 2D entries (exact 0.5x coordinate scaling of CadIR)
    jpeg_step = step_by_name("jpeg-150")
    for kind, seed, split in SYNTH_JPEG150_2D_SPECS:
        base_sid = f"synth_{kind}_{seed}"
        sid = f"{base_sid}_jpeg150"
        base = clean_cache[base_sid]
        png_path = png_dir / f"{sid}.png"
        ir_path = ir_dir / f"{sid}.ir.json"

        if not force and png_path.is_file() and ir_path.is_file():
            print(f"[REUSE] {sid}", flush=True)
        else:
            print(f"[BUILD] {sid} (jpeg-150 degradation) ...", flush=True)
            deg_png, moved_truth = degrade(
                base["png_path"].read_bytes(),
                base["meta"],
                jpeg_step,
                seed=_det_seed(f"{sid}:jpeg-150"),
            )
            png_path.write_bytes(deg_png)
            base_ir = CadIR.model_validate_json(base["ir_path"].read_text(encoding="utf-8"))
            w_new, h_new = moved_truth["image_size_px"]
            deg_ir = resize_ir(base_ir, int(w_new), int(h_new))
            ir_path.write_text(deg_ir.model_dump_json(indent=1), encoding="utf-8")

        entries.append(
            BenchEntry(
                id=sid,
                path=_rel(png_path),
                modes=["2d"],
                kind="detail",
                class_hint=kind,
                split=split,  # type: ignore[arg-type]
                source="synth-step-jpeg150",
                degradation="jpeg-150",
                truth=BenchTruth(
                    ir_json=_rel(ir_path),
                    ir_dxf=_rel(base["dxf_path"]),
                ),
            )
        )

    return entries, clean_cache


def _build_dxf_2d_assets(assets_dir: Path, *, force: bool) -> list[BenchEntry]:
    from app.ai.cad_ir.adapters.from_dxf import dxf_to_ir
    from app.ai.cad_ir.png_render import render_ir_to_png
    from app.ai.cad_ir.resize import ensure_min_long_side, fit_ir_to_long_side

    png_dir = assets_dir / "png"
    ir_dir = assets_dir / "ir"
    png_dir.mkdir(parents=True, exist_ok=True)
    ir_dir.mkdir(parents=True, exist_ok=True)

    entries: list[BenchEntry] = []
    for sid, dxf_rel, class_hint, split in DXF_2D_SPECS:
        dxf_full = REPO_ROOT / dxf_rel
        png_path = png_dir / f"{sid}.png"
        ir_path = ir_dir / f"{sid}.ir.json"

        if not force and png_path.is_file() and ir_path.is_file():
            print(f"[REUSE] {sid}", flush=True)
        else:
            print(f"[BUILD] {sid} from {dxf_rel} ...", flush=True)
            ir = dxf_to_ir(dxf_full.read_bytes())
            ir = fit_ir_to_long_side(ensure_min_long_side(ir, 1400), 2048)
            png_bytes = render_ir_to_png(ir, keep_raster=None, draw_text=True)
            png_path.write_bytes(png_bytes)
            ir_path.write_text(ir.model_dump_json(indent=1), encoding="utf-8")

        entries.append(
            BenchEntry(
                id=sid,
                path=_rel(png_path),
                modes=["2d"],
                kind="detail",
                class_hint=class_hint,
                split=split,  # type: ignore[arg-type]
                source="dxf-truth",
                degradation="clean",
                truth=BenchTruth(
                    ir_dxf=dxf_rel,
                    ir_json=_rel(ir_path),
                ),
            )
        )
    return entries


def _build_open_and_real_entries() -> list[BenchEntry]:
    """Assemble existing open-source and synthetic 3D sheets without copying files."""
    entries: list[BenchEntry] = [
        # --- example-drawings/ (synthetic) ---
        BenchEntry(
            id="bearing_housing_section",
            path="example-drawings/bearing_housing_section.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="dev",
            source="example-drawings",
            truth=BenchTruth(
                bbox_mm=[200.0, 200.0, 80.0],
                labels=["Ø120H7", "200", "80"],
            ),
        ),
        BenchEntry(
            id="flange_detail",
            path="example-drawings/flange_detail.png",
            modes=["3d"],
            kind="detail",
            class_hint="flange",
            split="dev",
            source="example-drawings",
            truth=BenchTruth(
                bbox_mm=[560.0, 560.0, 20.0],
                labels=["Ø560", "Ø80H7", "Ø18", "Ø200", "20"],
            ),
        ),
        BenchEntry(
            id="shaft_detail",
            path="example-drawings/shaft_detail.png",
            modes=["3d"],
            kind="detail",
            class_hint="shaft",
            split="dev",
            source="example-drawings",
            truth=BenchTruth(
                bbox_mm=[50.0, 50.0, 840.0],
                labels=["Ø50h6", "Ø30h6", "Ø30k6", "Ø10H7", "12", "6", "840", "220", "400"],
            ),
        ),
        BenchEntry(
            id="welded_bracket",
            path="example-drawings/welded_bracket.png",
            modes=["3d"],
            kind="detail",
            class_hint="weldment",
            split="dev",
            source="example-drawings",
            expect_review=True,
            truth=BenchTruth(bbox_mm=None),
        ),
        BenchEntry(
            id="gearbox_assembly",
            path="example-drawings/gearbox_assembly.png",
            modes=["3d"],
            kind="assembly",
            class_hint="assembly",
            split="dev",
            source="example-drawings",
            expect_refusal=True,
            truth=BenchTruth(),
        ),
        # --- test-drawings/ (open Wikimedia & cadinstructor.org educational drawings) ---
        BenchEntry(
            id="part_01_shaft_wikimedia",
            path="test-drawings/part_01_shaft_wikimedia.jpg",
            modes=["3d"],
            kind="detail",
            class_hint="shaft",
            split="dev",
            source="test-drawings",
            truth=BenchTruth(bbox_mm=[42.0, 42.0, 182.0]),
        ),
        BenchEntry(
            id="part_02_val_gost",
            path="test-drawings/part_02_val_gost.png",
            modes=["3d"],
            kind="detail",
            class_hint="shaft",
            split="dev",
            source="test-drawings",
            truth=BenchTruth(
                bbox_mm=[6.5, 6.5, 58.0],
                labels=["Ø6k6", "Ø6,5g6", "58", "29,5", "24,5", "40,5", "R3,5", "2,5N9", "2,7"],
            ),
        ),
        BenchEntry(
            id="part_03_vtulka_gost",
            path="test-drawings/part_03_vtulka_gost.png",
            modes=["3d", "2d"],
            kind="detail",
            class_hint="sleeve",
            split="holdout",
            source="test-drawings",
            truth=BenchTruth(
                step="cad-dataset-out/digitization-bench/assets/step/part_03_vtulka_gost_truth.step",
                bbox_mm=[24.0, 27.4089, 24.0],
                ir_json="cad-dataset-out/digitization-bench/assets/ir/part_03_vtulka_gost_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/part_03_vtulka_gost_truth.dxf",
                labels=[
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
            ),
        ),
        BenchEntry(
            id="part_04_planka_gost",
            path="test-drawings/part_04_planka_gost.png",
            modes=["3d"],
            kind="detail",
            class_hint="plate",
            split="dev",
            source="test-drawings",
            truth=BenchTruth(
                bbox_mm=[90.0, 100.0, 3.0],
                labels=[
                    "90",
                    "100",
                    "30",
                    "20",
                    "R16",
                    "R10",
                    "R25",
                    "Ø16",
                    "Ø10",
                    "16",
                    "14",
                    "80",
                    "3",
                ],
            ),
        ),
        BenchEntry(
            id="part_05_krishka_gost",
            path="test-drawings/part_05_krishka_gost.png",
            modes=["3d", "2d"],
            kind="detail",
            class_hint="housing",
            split="holdout",
            source="test-drawings",
            truth=BenchTruth(
                bbox_mm=[135.0, 75.0, 70.0],
                ir_json="cad-dataset-out/digitization-bench/assets/ir/part_05_krishka_gost_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/part_05_krishka_gost_truth.dxf",
            ),
        ),
        BenchEntry(
            id="part_06_gear_gost",
            path="test-drawings/part_06_gear_gost.png",
            modes=["3d"],
            kind="detail",
            class_hint="gear",
            split="dev",
            source="test-drawings",
            truth=BenchTruth(
                bbox_mm=[46.0, 46.0, 15.0],
                labels=["Ø46", "Ø38", "Ø16", "Ø14", "Ø7", "15", "6", "2"],
            ),
        ),
        BenchEntry(
            id="part_07_korpus_gost",
            path="test-drawings/part_07_korpus_gost.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="dev",
            source="test-drawings",
            truth=BenchTruth(),
        ),
        BenchEntry(
            id="sys_01_pump_tank_pid_wikimedia",
            path="test-drawings/sys_01_pump_tank_pid_wikimedia.png",
            modes=["3d"],
            kind="scheme",
            class_hint="scheme",
            split="holdout",
            source="test-drawings",
            expect_refusal=True,
            truth=BenchTruth(),
        ),
        # --- cad-dataset-out/real-web/sheets/ (open university textbooks, split preserved) ---
        BenchEntry(
            id="4264de9f_p007",
            path="cad-dataset-out/real-web/sheets/4264de9f_p007.png",
            modes=["3d"],
            kind="detail",
            class_hint="shaft",
            split="dev",
            source="real-web",
            truth=BenchTruth(bbox_mm=[56.0, 56.0, 222.0]),
        ),
        BenchEntry(
            id="4264de9f_p009",
            path="cad-dataset-out/real-web/sheets/4264de9f_p009.png",
            modes=["3d"],
            kind="detail",
            class_hint="gear",
            split="dev",
            source="real-web",
            truth=BenchTruth(bbox_mm=[78.0, 78.0, 54.0]),
        ),
        BenchEntry(
            id="5c7d2ba9_p121",
            path="cad-dataset-out/real-web/sheets/5c7d2ba9_p121.png",
            modes=["3d"],
            kind="detail",
            class_hint="shaft",
            split="dev",
            source="real-web",
            truth=BenchTruth(bbox_mm=[50.0, 50.0, 207.0]),
        ),
        BenchEntry(
            id="793539cc_p015",
            path="cad-dataset-out/real-web/sheets/793539cc_p015.png",
            modes=["3d"],
            kind="detail",
            class_hint="sleeve",
            split="dev",
            source="real-web",
            truth=BenchTruth(bbox_mm=[22.0, 22.0, 9.0]),
        ),
        BenchEntry(
            id="1c411279_p011",
            path="cad-dataset-out/real-web/sheets/1c411279_p011.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="dev",
            source="real-web",
            truth=BenchTruth(),
        ),
        BenchEntry(
            id="793539cc_p012",
            path="cad-dataset-out/real-web/sheets/793539cc_p012.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="dev",
            source="real-web",
            truth=BenchTruth(),
        ),
        BenchEntry(
            id="1c411279_p003",
            path="cad-dataset-out/real-web/sheets/1c411279_p003.png",
            modes=["3d"],
            kind="scheme",
            class_hint="scheme",
            split="dev",
            source="real-web",
            expect_refusal=True,
            truth=BenchTruth(),
        ),
        BenchEntry(
            id="4264de9f_p008",
            path="cad-dataset-out/real-web/sheets/4264de9f_p008.png",
            modes=["3d", "2d"],
            kind="detail",
            class_hint="sleeve",
            split="holdout",
            source="real-web",
            truth=BenchTruth(
                step="cad-dataset-out/digitization-bench/assets/step/4264de9f_p008_truth.step",
                bbox_mm=[70.0, 56.0, 64.6632],
                ir_json="cad-dataset-out/digitization-bench/assets/ir/4264de9f_p008_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/4264de9f_p008_truth.dxf",
            ),
        ),
        BenchEntry(
            id="4264de9f_p081",
            path="cad-dataset-out/real-web/sheets/4264de9f_p081.png",
            modes=["3d", "2d"],
            kind="detail",
            class_hint="housing",
            split="holdout",
            source="real-web",
            truth=BenchTruth(
                step="cad-dataset-out/digitization-bench/assets/step/4264de9f_p081_truth.step",
                bbox_mm=[92.0, 56.0, 42.0],
                ir_json="cad-dataset-out/digitization-bench/assets/ir/4264de9f_p081_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/4264de9f_p081_truth.dxf",
            ),
        ),
        BenchEntry(
            id="c8d8313e_p018",
            path="cad-dataset-out/real-web/sheets/c8d8313e_p018.png",
            modes=["3d"],
            kind="detail",
            class_hint="gear",
            split="holdout",
            source="real-web",
            truth=BenchTruth(bbox_mm=[70.0, 70.0, 146.0]),
        ),
        BenchEntry(
            id="c8d8313e_p002",
            path="cad-dataset-out/real-web/sheets/c8d8313e_p002.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="holdout",
            source="real-web",
            truth=BenchTruth(bbox_mm=[150.0, 92.0, 147.0]),
        ),
        BenchEntry(
            id="c8d8313e_p006",
            path="cad-dataset-out/real-web/sheets/c8d8313e_p006.png",
            modes=["3d"],
            kind="detail",
            class_hint="housing",
            split="holdout",
            source="real-web",
            truth=BenchTruth(
                step="cad-dataset-out/digitization-bench/assets/step/c8d8313e_p006_truth.step",
                bbox_mm=[60.0, 60.0, 18.0],
            ),
        ),
        BenchEntry(
            id="5bc5f05e_p021",
            path="cad-dataset-out/real-web/sheets/5bc5f05e_p021.png",
            modes=["3d"],
            kind="assembly",
            class_hint="assembly",
            split="holdout",
            source="real-web",
            expect_refusal=True,
            truth=BenchTruth(),
        ),
        # --- R4.1 additional clean real 2D holdout scans (not in dev) ---
        BenchEntry(
            id="4264de9f_p076",
            path="cad-dataset-out/real-web/sheets/4264de9f_p076.png",
            modes=["2d"],
            kind="detail",
            class_hint="housing",
            split="holdout",
            source="real-web",
            truth=BenchTruth(
                ir_json="cad-dataset-out/digitization-bench/assets/ir/4264de9f_p076_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/4264de9f_p076_truth.dxf",
            ),
        ),
        BenchEntry(
            id="793539cc_p013",
            path="cad-dataset-out/real-web/sheets/793539cc_p013.png",
            modes=["2d"],
            kind="detail",
            class_hint="sleeve",
            split="holdout",
            source="real-web",
            truth=BenchTruth(
                ir_json="cad-dataset-out/digitization-bench/assets/ir/793539cc_p013_truth.ir.json",
                ir_dxf="cad-dataset-out/digitization-bench/assets/dxf/793539cc_p013_truth.dxf",
            ),
        ),
    ]
    return entries


async def _main_async(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = REPO_ROOT / out_dir
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    synth_entries, _ = await _build_synthetic_assets(
        assets_dir, dpi=int(args.dpi), force=bool(args.force)
    )
    dxf_entries = _build_dxf_2d_assets(assets_dir, force=bool(args.force))
    open_entries = _build_open_and_real_entries()

    manifest = BenchManifest(
        schema_version=1,
        generated_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        entries=[*open_entries, *synth_entries, *dxf_entries],
    )
    stats = validate_manifest_contract(manifest, REPO_ROOT, check_files_exist=True)

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[OK] Wrote {manifest_path}", flush=True)
    print(json.dumps(stats, ensure_ascii=False, indent=2), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build unified open/synthetic CAD digitization benchmark manifest (P0.1)."
    )
    parser.add_argument(
        "--out",
        default="cad-dataset-out/digitization-bench",
        help="Output benchmark directory (repo-relative or absolute)",
    )
    parser.add_argument("--dpi", type=int, default=300, help="Synthetic sheet render DPI")
    parser.add_argument("--force", action="store_true", help="Regenerate all synthetic assets")
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
