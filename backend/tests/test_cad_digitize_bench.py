"""Deterministic unit tests for the CAD digitization benchmark corpus & harness (P0.1/P0.2)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.ai.cad_bench import (
    BenchEntry,
    BenchManifest,
    BenchTruth,
    aggregate_bench_records,
    normalize_cad_label_text,
    render_diff_markdown,
    score_2d_ir_against_truth,
    score_bbox_match,
    score_honest_outcome,
    score_labels_at_place,
    validate_manifest_contract,
)
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    DimensionEntity,
    Point,
    Segment,
    SheetInfo,
    SourceInfo,
    TextEntity,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_valid_manifest() -> BenchManifest:
    entries: list[BenchEntry] = []
    # 42 3D entries: 27 dev + 15 holdout (>= 1/3), 18 with STEP/bbox truth
    for i in range(42):
        split = "holdout" if i < 15 else "dev"
        entries.append(
            BenchEntry(
                id=f"part_3d_{i}",
                path=f"example-drawings/sheet_{i}.png",
                modes=["3d"],
                kind="detail",
                class_hint="shaft",
                split=split,
                source="synth-step",
                truth=BenchTruth(
                    step=f"cad-dataset-out/digitization-bench/assets/step/s_{i}.step"
                    if i < 18
                    else None,
                    bbox_mm=[40.0, 40.0, 100.0] if i < 18 else None,
                ),
            )
        )
    # 15 2D entries: 10 dev + 5 holdout (= 1/3), all with IR truth
    for i in range(15):
        split = "holdout" if i < 5 else "dev"
        entries.append(
            BenchEntry(
                id=f"sheet_2d_{i}",
                path=f"cad-dataset-out/digitization-bench/assets/png/s2d_{i}.png",
                modes=["2d"],
                kind="detail",
                class_hint="plate",
                split=split,
                source="dxf-truth",
                truth=BenchTruth(
                    ir_json=f"cad-dataset-out/digitization-bench/assets/ir/s2d_{i}.ir.json",
                    ir_dxf=f"cad-dataset-out/digitization-bench/assets/dxf/s2d_{i}.dxf",
                ),
            )
        )
    return BenchManifest(generated_at="2026-12-23T00:00:00+00:00", entries=entries)


@pytest.mark.parametrize(
    "bad_path",
    [
        "cleanup_test_files/IMG_001.jpg",
        "test_vector_files/detal_126.png",
        "example-invoices/inv_1.pdf",
        "/tmp/cadaudit/src1.jpg",
    ],
)
def test_manifest_rejects_private_or_tmp_paths(bad_path: str) -> None:
    m = _make_valid_manifest()
    m.entries[0].path = bad_path
    with pytest.raises(ValueError, match="forbidden path"):
        validate_manifest_contract(m, REPO_ROOT, check_files_exist=False)


def test_manifest_contract_enforces_counts_and_holdout_ratio() -> None:
    m = _make_valid_manifest()
    stats = validate_manifest_contract(m, REPO_ROOT, check_files_exist=False)
    assert stats["count_3d"] == 42
    assert stats["holdout_3d"] == 15
    assert stats["count_2d"] == 15
    assert stats["holdout_2d"] == 5

    # Too few holdout 3D entries (< 1/3)
    bad_holdout = _make_valid_manifest()
    for e in bad_holdout.entries[:10]:
        e.split = "dev"
    with pytest.raises(ValueError, match="3D holdout split"):
        validate_manifest_contract(bad_holdout, REPO_ROOT, check_files_exist=False)

    # Too few 3D entries (< 40)
    too_small = _make_valid_manifest()
    too_small.entries = [e for e in too_small.entries if "3d" not in e.modes][:15] + [
        e for e in too_small.entries if "3d" in e.modes
    ][:30]
    with pytest.raises(ValueError, match=">= 40"):
        validate_manifest_contract(too_small, REPO_ROOT, check_files_exist=False)


def test_score_bbox_match_rotation_invariant_and_tolerances() -> None:
    # Rotated axis order within 1%
    res_ok = score_bbox_match({"x": 80.4, "y": 200.0, "z": 199.2}, [200.0, 200.0, 80.0])
    assert res_ok["has_truth"] is True
    assert res_ok["match_1pct"] is True
    assert res_ok["match_3pct"] is True

    # 2% error fails ±1% but passes ±3%
    res_2pct = score_bbox_match([204.0, 200.0, 80.0], [200.0, 200.0, 80.0])
    assert res_2pct["match_1pct"] is False
    assert res_2pct["match_3pct"] is True

    # Unbuilt / missing bounds fails
    res_missing = score_bbox_match(None, [50.0, 50.0, 100.0])
    assert res_missing["match_1pct"] is False
    assert res_missing["max_rel_error"] == 1.0


def test_score_labels_at_place_enforces_geometric_feature_type() -> None:
    # A 40x40x40 cube has planar span 40, NOT a cylindrical Ø40 face!
    cube_report = {
        "bounds_mm": {"x": 40.0, "y": 40.0, "z": 40.0},
        "faces": [
            {
                "surface": "Plane",
                "normal": {"x": 1, "y": 0, "z": 0},
                "center_of_mass_mm": {"x": 0, "y": 20, "z": 20},
            },
            {
                "surface": "Plane",
                "normal": {"x": 1, "y": 0, "z": 0},
                "center_of_mass_mm": {"x": 40, "y": 20, "z": 20},
            },
        ],
        "edges": [],
        "cosmetic_threads": [],
    }
    res_cube = score_labels_at_place(["Ø40", "40"], [], cube_report)
    assert "40" in res_cube["matched"]
    assert "Ø40" in res_cube["missing"]
    assert res_cube["share"] == 0.5

    # A shaft with Ø40 cylinder + M12x1.5 cosmetic thread + length 100 matches all 3
    shaft_report = {
        "bounds_mm": {"x": 40.0, "y": 40.0, "z": 100.0},
        "faces": [
            {"surface": "Cylinder", "cylinder_diameter_mm": 40.0},
            {
                "surface": "Plane",
                "normal": {"x": 0, "y": 0, "z": 1},
                "center_of_mass_mm": {"x": 0, "y": 0, "z": 0},
            },
            {
                "surface": "Plane",
                "normal": {"x": 0, "y": 0, "z": 1},
                "center_of_mass_mm": {"x": 0, "y": 0, "z": 100},
            },
        ],
        "edges": [],
        "cosmetic_threads": [{"spec": "M12x1,5", "diameter_mm": 12.0, "pitch_mm": 1.5}],
    }
    res_shaft = score_labels_at_place(["Ø40", "M12x1,5", "100"], [], shaft_report)
    assert res_shaft["share"] == 1.0
    assert res_shaft["missing"] == []


def test_honest_outcome_and_unbuilt_iou_aggregation() -> None:
    scheme_entry = BenchEntry(
        id="s1",
        path="test-drawings/sys.png",
        modes=["3d"],
        kind="scheme",
        class_hint="scheme",
        split="holdout",
        source="test-drawings",
        expect_refusal=True,
    )
    assert (
        score_honest_outcome(entry=scheme_entry, built=False, refused=True, degraded=False)["ok"]
        is True
    )
    assert (
        score_honest_outcome(entry=scheme_entry, built=True, refused=False, degraded=False)["ok"]
        is False
    )

    # Unbuilt STEP-truth detail must contribute 0.0 to mean_step_iou_all (no survivorship bias)
    agg = aggregate_bench_records(
        [
            {
                "id": "a",
                "kind": "detail",
                "expect_refusal": False,
                "built": True,
                "has_step_truth": True,
                "step_iou": 0.9,
                "bbox_match": {"has_truth": True, "match_1pct": True},
                "labels_at_place": {"share": 0.8, "kcov_share": 0.8},
                "elapsed_s": 100.0,
            },
            {
                "id": "b",
                "kind": "detail",
                "expect_refusal": False,
                "built": False,
                "has_step_truth": True,
                "step_iou": None,
                "bbox_match": {"has_truth": True, "match_1pct": False},
                "labels_at_place": {"share": 0.0, "kcov_share": 0.0},
                "elapsed_s": 50.0,
            },
        ],
        mode="3d",
    )
    assert agg["built_count"] == 1
    assert agg["mean_step_iou_built"] == 0.9
    assert agg["mean_step_iou_all"] == 0.45


def test_2d_ir_metrics_exact_labels_dims_and_line_classes() -> None:
    assert normalize_cad_label_text("⌀ 50,5 х 2") == "Ø 50.5x2"

    # Scale = 0.5 mm/px => 100 px = 50 mm
    truth_ir = CadIR(
        source=SourceInfo(image_width=400, image_height=300),
        scale=0.5,
        sheet=SheetInfo(width_mm=200.0, height_mm=150.0),
        entities=[
            Segment(p1=Point(x=50, y=50), p2=Point(x=150, y=50), line_class="contour"),
            Segment(p1=Point(x=50, y=100), p2=Point(x=150, y=100), line_class="hidden"),
            Circle(center=Point(x=200, y=100), radius=20, line_class="contour"),
            TextEntity(position=Point(x=100, y=40), text="Ø20H7"),
            DimensionEntity(
                p1=Point(x=50, y=50),
                p2=Point(x=150, y=50),
                kind="linear",
                text="50",
                value_mm=50.0,
            ),
        ],
    )

    # Matching geometry, one wrong line_class ("contour" instead of "hidden"), and one lying dim ("100" for 50mm span)
    pred_lying = CadIR(
        source=SourceInfo(image_width=400, image_height=300),
        scale=0.5,
        sheet=SheetInfo(width_mm=200.0, height_mm=150.0),
        entities=[
            Segment(p1=Point(x=50, y=50), p2=Point(x=150, y=50), line_class="contour"),
            Segment(p1=Point(x=50, y=100), p2=Point(x=150, y=100), line_class="contour"),
            Circle(center=Point(x=200, y=100), radius=20, line_class="contour"),
            TextEntity(position=Point(x=100, y=40), text="Ø20H7"),
            DimensionEntity(
                p1=Point(x=50, y=50),
                p2=Point(x=150, y=50),
                kind="linear",
                text="100",
                value_mm=100.0,
            ),
        ],
    )
    m_lying = score_2d_ir_against_truth(pred_lying, truth_ir)
    assert m_lying["label_recall_exact"] == 0.5  # Ø20H7 matched, "50" missed
    assert m_lying["dimension_agreement_share"] == 0.0  # 100 != 50 mm
    assert m_lying["line_class_accuracy"] == pytest.approx(2 / 3, abs=1e-3)

    # Zero predicted dimensions must score 0.0 when truth has dimensions
    pred_no_dims = pred_lying.model_copy(
        update={"entities": [e for e in pred_lying.entities if not isinstance(e, DimensionEntity)]}
    )
    m_no_dims = score_2d_ir_against_truth(pred_no_dims, truth_ir)
    assert m_no_dims["dimension_agreement_share"] == 0.0

    # Perfect prediction scores 1.0 across all 3 metrics
    m_perfect = score_2d_ir_against_truth(truth_ir, truth_ir)
    assert m_perfect["label_recall_exact"] == 1.0
    assert m_perfect["dimension_agreement_share"] == 1.0
    assert m_perfect["line_class_accuracy"] == 1.0


def test_diff_markdown_and_cli_choices() -> None:
    diff = render_diff_markdown(
        [
            {
                "id": "housing_0",
                "split": "dev",
                "class_hint": "housing",
                "built": True,
                "step_iou": 0.65,
                "bbox_match": {"match_1pct": True},
                "labels_at_place": {"share": 0.75},
                "reprojection": {"f1": 0.8},
                "elapsed_s": 120.0,
            }
        ],
        [
            {
                "id": "housing_0",
                "split": "dev",
                "class_hint": "housing",
                "built": True,
                "step_iou": 0.40,
                "bbox_match": {"match_1pct": False},
                "labels_at_place": {"share": 0.60},
                "reprojection": {"f1": 0.7},
                "elapsed_s": 140.0,
            }
        ],
        curr_tag="p1",
        base_tag="p0",
        mode="3d",
    )
    assert "housing_0" in diff
    assert "IMPROVED" in diff
    assert "Regressions (0): none" in diff

    # Expect-refusal entry that builds a bogus solid is REGRESSED, and near-exact IoU (>=0.995) is not REGRESSED
    diff_edge = render_diff_markdown(
        [
            {
                "id": "gearbox_assembly",
                "split": "dev",
                "class_hint": "assembly",
                "expect_refusal": True,
                "built": True,
                "honest_outcome": {"ok": False},
                "labels_at_place": {"share": 0.5},
                "elapsed_s": 500.0,
            },
            {
                "id": "synth_shaft_0_photo",
                "split": "dev",
                "class_hint": "shaft",
                "built": True,
                "step_iou": 1.0,
                "bbox_match": {"match_1pct": True},
                "labels_at_place": {"share": 0.8},
                "elapsed_s": 500.0,
            },
        ],
        [
            {
                "id": "gearbox_assembly",
                "split": "dev",
                "class_hint": "assembly",
                "expect_refusal": True,
                "built": False,
                "honest_outcome": {"ok": True},
                "labels_at_place": {"share": 0.0},
                "elapsed_s": 175.0,
            },
            {
                "id": "synth_shaft_0_photo",
                "split": "dev",
                "class_hint": "shaft",
                "built": True,
                "step_iou": 0.988,
                "bbox_match": {"match_1pct": True},
                "labels_at_place": {"share": 0.9},
                "elapsed_s": 460.0,
            },
        ],
        curr_tag="native",
        base_tag="api",
        mode="3d",
    )
    assert "Regressions (1): `gearbox_assembly`" in diff_edge
    assert "synth_shaft_0_photo" in diff_edge
    assert "Regressions (2)" not in diff_edge

    script_path = REPO_ROOT / "backend" / "scripts" / "cad_digitize_bench.py"
    spec = importlib.util.spec_from_file_location("cad_digitize_bench", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    parser = mod.build_arg_parser()
    for method in ("cad_api", "cad_native", "cad_agent", "views", "flat_svg", "cad_agent_2d"):
        ns = parser.parse_args(["--method", method, "--split", "dev", "--tag", "t1"])
        assert ns.method == method

    mask = mod._render_projected_view_mask(
        {
            "visible": [
                {"points": [[0.0, 0.0], [100.0, 0.0], [100.0, 50.0], [0.0, 50.0], [0.0, 0.0]]},
                {"type": "circle", "center": [50.0, 25.0], "radius": 10.0},
            ],
            "hidden": [],
        },
        120,
        80,
    )
    assert mask is not None
    assert mask.shape == (80, 120)
    assert int(mask.sum()) > 100


def test_real_corpus_manifest_contract_if_present() -> None:
    manifest_path = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"
    if not manifest_path.is_file():
        pytest.skip("manifest.json not built yet")
    manifest = BenchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    stats = validate_manifest_contract(manifest, REPO_ROOT, check_files_exist=True)
    assert stats["count_3d"] >= 40
    assert stats["truth_3d"] >= 15
    assert stats["count_2d"] >= 15
    assert stats["holdout_3d"] * 3 >= stats["count_3d"]
    assert stats["holdout_2d"] * 3 >= stats["count_2d"]


def test_r6_2_2_bench_reports_show_both_product_and_offline_statuses() -> None:
    """R6.2.2: summary & diff Markdown explicitly separate product build_status and offline r1_independent_status."""
    from app.ai.cad_bench import render_summary_markdown

    recs = [
        {
            "id": "synth_flange_2",
            "split": "holdout",
            "class_hint": "flange",
            "kind": "detail",
            "expect_refusal": False,
            "built": True,
            "has_step_truth": True,
            "step_iou": 1.0,
            "turns": 18,
            "builds_count": 1,
            "zooms_count": 2,
            "build_status": "built_verified",
            "r1_independent_status": "built_verified",
            "bbox_match": {"has_truth": True, "match_1pct": True},
            "labels_at_place": {"share": 1.0, "kcov_share": 1.0},
            "reprojection": {"f1": 0.92},
            "honest_outcome": {"ok": True},
            "elapsed_s": 180.0,
        },
        {
            "id": "part_bad",
            "split": "holdout",
            "class_hint": "shaft",
            "kind": "detail",
            "expect_refusal": False,
            "built": True,
            "has_step_truth": True,
            "step_iou": 0.42,
            "turns": 60,
            "builds_count": 3,
            "zooms_count": 5,
            "build_status": "preview_review_required",
            "r1_independent_status": "preview_review_required",
            "bbox_match": {"has_truth": True, "match_1pct": False},
            "labels_at_place": {"share": 0.3, "kcov_share": 0.4},
            "reprojection": {"f1": 0.4},
            "honest_outcome": {"ok": True},
            "elapsed_s": 400.0,
        },
    ]
    agg = aggregate_bench_records(recs, mode="3d")
    assert agg["median_turns"] == 39.0
    assert agg["product_verified_count"] == 1
    assert agg["r1_verified_count"] == 1
    assert agg["false_product_verified_count"] == 0

    md = render_summary_markdown(
        recs, agg, tag="r6_1_test", method="cad_agent", split="holdout", mode="3d"
    )
    assert "prod (`build_status`)" in md
    assert "offline (`r1_independent_status`)" in md
    assert "`built_verified`" in md
    assert "`preview_review_required`" in md

    diff_md = render_diff_markdown(recs, recs, curr_tag="r6_1", base_tag="r4", mode="3d")
    assert "prod `build_status`" in diff_md
    assert "offline `r1_independent`" in diff_md


def test_r6_2_2_write_summary_falls_back_to_per_sheet_baseline_jsons(tmp_path: Path) -> None:
    """Legacy r4 summary.json lacks 'records'; _write_summary_and_diff must load per-sheet JSONs."""
    import importlib.util
    import json

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "cad_digitize_bench.py"
    spec = importlib.util.spec_from_file_location("cad_digitize_bench_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    base_dir = tmp_path / "r4_base"
    curr_dir = tmp_path / "r6_curr"
    base_dir.mkdir()
    curr_dir.mkdir()

    # Legacy summary.json without 'records'
    (base_dir / "summary.json").write_text(json.dumps({"total_sheets": 1}), encoding="utf-8")
    base_rec = {
        "id": "synth_flange_2",
        "split": "holdout",
        "class_hint": "flange",
        "kind": "detail",
        "built": True,
        "turns": 24,
        "step_iou": 1.0,
        "build_status": "preview_review_required",
        "r1_independent_status": "built_verified",
        "elapsed_s": 900.0,
    }
    (base_dir / "synth_flange_2.json").write_text(json.dumps(base_rec), encoding="utf-8")

    curr_rec = dict(base_rec, turns=8, build_status="built_verified", elapsed_s=555.0)
    mod._write_run_outputs(
        curr_dir,
        [curr_rec],
        tag="r6_curr",
        method="cad_agent",
        split="holdout",
        mode="3d",
        out_root=tmp_path,
        baseline="r4_base",
    )
    diff_md = (curr_dir / "diff_vs_r4_base.md").read_text(encoding="utf-8")
    assert "24 → 8" in diff_md
    assert "`preview_review_required` → `built_verified`" in diff_md


def test_r6_3_1_calibration_has_no_truth_labels_leak_and_excludes_uncached(tmp_path: Path) -> None:
    """R6.3.1: calibrate_r1_5_arbiter must never substitute truth.labels; uncached sheets return None."""
    import asyncio
    import importlib.util

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "calibrate_r1_5_arbiter.py"
    src = script_path.read_text(encoding="utf-8")
    # Strict static guard: no fallback to manifest truth.labels
    assert 'get("labels")' not in src
    assert "['labels']" not in src
    assert "_make_label_registry" not in src

    spec = importlib.util.spec_from_file_location("calibrate_r1_5_arbiter_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Create a tiny valid PNG with no Stage-1 cache in tmp_path
    import cv2
    import numpy as np

    img = np.full((120, 160, 3), 255, dtype=np.uint8)
    png_path = tmp_path / "uncached_sheet.png"
    cv2.imwrite(str(png_path), img)
    orig_bench_dir = mod.BENCH_DIR
    orig_repo_root = mod.REPO_ROOT
    try:
        mod.BENCH_DIR = tmp_path / "bench"
        mod.REPO_ROOT = tmp_path
        entry = {
            "id": "uncached_test",
            "split": "dev",
            "path": "uncached_sheet.png",
            "truth": {"labels": [{"text": "Ø50"}, {"text": "100"}]},
        }
        res = asyncio.run(
            mod._eval_3d_step(
                entry=entry,
                step_bytes=b"ISO-10303-21;",
                source_tag="dev_ideal_truth",
                step_iou=1.0,
                old_status="n/a",
            )
        )
        assert res is None
    finally:
        mod.BENCH_DIR = orig_bench_dir
        mod.REPO_ROOT = orig_repo_root


def test_r6_3_2_and_r6_3_3_truth_markers_two_sided() -> None:
    """R6.3.2 & R6.3.3: unconfirmed real STEP and auto 2D line_class are marked; confirmed synthetics are not."""
    from app.ai.cad_bench import render_summary_markdown

    recs_3d = [
        {
            "id": "4264de9f_p081",
            "split": "holdout",
            "source": "real-web",
            "class_hint": "housing",
            "kind": "detail",
            "expect_refusal": False,
            "built": True,
            "has_step_truth": True,
            "step_truth_confirmed": False,
            "step_iou": 0.9219,
            "turns": 110,
            "build_status": "built_verified",
            "r1_independent_status": "preview_review_required",
            "bbox_match": {"has_truth": True, "match_1pct": True},
            "labels_at_place": {"share": None, "kcov_share": 0.8},
            "reprojection": {"f1": 0.39},
            "honest_outcome": {"ok": True},
            "elapsed_s": 4000.0,
        },
        {
            "id": "synth_flange_2",
            "split": "holdout",
            "source": "synth-cad",
            "class_hint": "flange",
            "kind": "detail",
            "expect_refusal": False,
            "built": True,
            "has_step_truth": True,
            "step_truth_confirmed": True,
            "step_iou": 1.0,
            "turns": 8,
            "build_status": "built_verified",
            "r1_independent_status": "built_verified",
            "bbox_match": {"has_truth": True, "match_1pct": True},
            "labels_at_place": {"share": 1.0, "kcov_share": 1.0},
            "reprojection": {"f1": 0.84},
            "honest_outcome": {"ok": True},
            "elapsed_s": 555.0,
        },
    ]
    agg_3d = aggregate_bench_records(recs_3d, mode="3d")
    assert agg_3d["unconfirmed_step_truth_count"] == 1
    assert agg_3d["mean_step_iou_confirmed_only"] == 1.0
    md_3d = render_summary_markdown(
        recs_3d, agg_3d, tag="r6_test_3d", method="cad_agent", split="holdout", mode="3d"
    )
    assert "0.9219 (эталон не подтверждён)" in md_3d
    assert "| `synth_flange_2` |" in md_3d
    assert "1.0000 (эталон не подтверждён)" not in md_3d

    recs_2d = [
        {
            "id": "4264de9f_p008",
            "split": "holdout",
            "source": "real-web",
            "class_hint": "sleeve",
            "ok": True,
            "line_class_auto_truth": True,
            "metrics_2d": {
                "label_recall_exact": 0.8,
                "dimension_agreement_share": 0.85,
                "line_class_accuracy": 0.72,
            },
            "recall_4px": 0.91,
            "precision_4px": 0.88,
            "dxf_roundtrip_ok": True,
            "build_status": "preview_review_required",
            "r1_independent_status": "preview_review_required",
            "elapsed_s": 120.0,
        },
        {
            "id": "synth_plate_2",
            "split": "holdout",
            "source": "synth-cad",
            "class_hint": "plate",
            "ok": True,
            "line_class_auto_truth": False,
            "metrics_2d": {
                "label_recall_exact": 0.95,
                "dimension_agreement_share": 0.98,
                "line_class_accuracy": 0.96,
            },
            "recall_4px": 0.99,
            "precision_4px": 0.98,
            "dxf_roundtrip_ok": True,
            "build_status": "built_verified",
            "r1_independent_status": "built_verified",
            "elapsed_s": 80.0,
        },
    ]
    agg_2d = aggregate_bench_records(recs_2d, mode="2d")
    assert agg_2d["auto_line_class_truth_count"] == 1
    assert agg_2d["mean_line_class_accuracy_confirmed"] == 0.96
    md_2d = render_summary_markdown(
        recs_2d, agg_2d, tag="r6_test_2d", method="flat_svg", split="holdout", mode="2d"
    )
    assert "72.0% (против автоматической разметки)" in md_2d
    assert "96.0% (против автоматической разметки)" not in md_2d


def test_r6_4_cad_kernel_compare_step_iou_has_coplanar_guard() -> None:
    """R6.4: infra/cad-kernel/server.py compare_step_iou guards against OCC 0.0 coplanar degeneracy."""
    kernel_srv = Path(__file__).resolve().parents[2] / "infra" / "cad-kernel" / "server.py"
    src = kernel_srv.read_text(encoding="utf-8")
    assert "def _robust_common_volume(" in src
    assert "1.1e-3, 1.3e-3, -1.7e-3" in src
