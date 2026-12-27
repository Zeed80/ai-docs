"""Two-sided acceptance tests for R1.1–R1.4 honest CAD verification and arbiter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from app.ai.cad_agent.arbiter import (
    evaluate_2d_arbiter,
    evaluate_agent_outcome,
    evaluate_agent_outcome_async,
)
from app.ai.cad_agent.build_tools import _compile_cad_api_code
from app.ai.cad_agent.perception import detect_sheet_views, resolve_sheet_px_per_mm
from app.ai.cad_agent.verify_tools import run_verify_labels
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    DimensionEntity,
    Point,
    Segment,
    SourceInfo,
    TextEntity,
)
from app.ai.cad_views.labels import parse_label
from app.services import cad_kernel

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"


def _load_synth_dev_sheets() -> list[tuple[str, str, str, list[str]]]:
    if not MANIFEST_PATH.is_file():
        return []
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    out: list[tuple[str, str, str, list[str]]] = []
    for entry in data.get("entries") or []:
        if entry.get("split") != "dev":
            continue
        truth = entry.get("truth") or {}
        step_rel = truth.get("step")
        if step_rel:
            raw_labels = truth.get("labels") or []
            lbls = [
                str(x.get("text") if isinstance(x, dict) else x).strip()
                for x in raw_labels
                if str(x.get("text") if isinstance(x, dict) else x).strip()
            ]
            out.append((str(entry["id"]), str(entry["path"]), str(step_rel), lbls))
    return out


SYNTH_DEV_SHEETS: list[tuple[str, str, str, list[str]]] = _load_synth_dev_sheets()


def _make_verified_workspace(
    *,
    reproj_by_view: dict[str, dict[str, Any]] | None = None,
    label_ver: dict[str, Any] | None = None,
    envelope_ver: dict[str, Any] | None = None,
    open_issues: list[str] | None = None,
    views: list[ViewEntry] | None = None,
    det_score: float = 0.95,
) -> CadAgentWorkspace:
    ws = CadAgentWorkspace(generation_id="r1_test", sheet_width_px=2000, sheet_height_px=1400)
    ws.view_registry = views or [
        ViewEntry(view_id="V1", role="front", bbox_px=[100, 100, 800, 700], scale=5.0),
        ViewEntry(view_id="V2", role="left", bbox_px=[900, 100, 1400, 700], scale=5.0),
    ]
    rec = BuildRecord(
        build_id="B1",
        step_index=1,
        engine="cad_api",
        code="# test",
        ok=True,
        deterministic_score=det_score,
        kernel_summary={
            "solid_count": 1,
            "bounds_mm": [100.0, 60.0, 20.0],
            "volume_mm3": 120000.0,
            "reprojection_by_view": reproj_by_view
            if reproj_by_view is not None
            else {
                "V1": {
                    "ok": True,
                    "scale_verified": True,
                    "body_supported": 0.96,
                    "sheet_explained": 0.90,
                    "extent_ok": True,
                    "extent_rel_error": 0.005,
                    "f1": 0.93,
                    "px_per_mm": 5.0,
                },
                "V2": {
                    "ok": True,
                    "scale_verified": True,
                    "body_supported": 0.95,
                    "sheet_explained": 0.89,
                    "extent_ok": True,
                    "extent_rel_error": 0.006,
                    "f1": 0.92,
                    "px_per_mm": 5.0,
                },
            },
            "label_verification": label_ver
            if label_ver is not None
            else {
                "label_share": 1.0,
                "measurable_total": 3,
                "matched": [{"id": "L1"}, {"id": "L2"}, {"id": "L3"}],
                "missed": [],
                "non_measurable": [],
            },
            "envelope_verification": envelope_ver
            if envelope_ver is not None
            else {
                "ok": True,
                "critical_discrepancies": [],
                "warnings": [],
                "hard_discrepancies": [],
            },
        },
    )
    ws.builds.append(rec)
    ws.current_build_id = "B1"
    ws.best_build_id = "B1"
    ws.terminal_action = {
        "action": "finalize",
        "build_id": "B1",
        "summary": "ok",
        "open_issues": list(open_issues or []),
    }
    return ws


# ---------------------------------------------------------------------------
# R1.1 unit tests (no external kernel required)
# ---------------------------------------------------------------------------


def test_r1_1_missing_or_unaligned_view_blocks_verified() -> None:
    # V2 missing from reprojection_by_view -> REPROJECT_UNALIGNED
    ws = _make_verified_workspace(
        reproj_by_view={
            "V1": {
                "ok": True,
                "scale_verified": True,
                "body_supported": 0.98,
                "sheet_explained": 0.92,
                "extent_ok": True,
                "extent_rel_error": 0.004,
            },
        },
        det_score=0.99,
    )
    verdict = evaluate_agent_outcome(ws, stop_reason="finalize")
    assert verdict.build_status == "preview_review_required"
    assert any(b["code"] == "REPROJECT_UNALIGNED" for b in verdict.blockers)

    # V2 scale mismatch (+5% stretch) -> REPROJECT_SCALE_MISMATCH
    ws2 = _make_verified_workspace(
        reproj_by_view={
            "V1": {
                "ok": True,
                "scale_verified": True,
                "body_supported": 0.97,
                "sheet_explained": 0.91,
                "extent_ok": True,
                "extent_rel_error": 0.004,
            },
            "V2": {
                "ok": True,
                "scale_verified": True,
                "body_supported": 0.93,
                "sheet_explained": 0.88,
                "extent_ok": False,
                "extent_rel_error": 0.052,
            },
        },
        det_score=0.99,
    )
    verdict2 = evaluate_agent_outcome(ws2, stop_reason="finalize")
    assert verdict2.build_status == "preview_review_required"
    assert any(b["code"] == "REPROJECT_SCALE_MISMATCH" for b in verdict2.blockers)


def test_r1_1_all_views_aligned_passes() -> None:
    ws = _make_verified_workspace()
    verdict = evaluate_agent_outcome(ws, stop_reason="finalize")
    assert verdict.build_status == "built_verified"
    assert verdict.blockers == []


# ---------------------------------------------------------------------------
# R1.3 two-sided tests (blockers vs warnings)
# ---------------------------------------------------------------------------


def test_r1_3_warnings_do_not_block_verified() -> None:
    ws = _make_verified_workspace(
        envelope_ver={
            "ok": True,
            "critical_discrepancies": [],
            "warnings": ["ВНИМАНИЕ: небольшое расхождение фаски"],
            "hard_discrepancies": [],
        },
        open_issues=["Не удалось прочитать примечание в углу штампа"],
    )
    verdict = evaluate_agent_outcome(ws, stop_reason="time_budget_exceeded")
    assert verdict.build_status == "built_verified", verdict.review_reasons
    assert verdict.blockers == []
    assert len(verdict.warnings) >= 3


def test_r1_3_critical_and_bbox_open_issue_block() -> None:
    ws_crit = _make_verified_workspace(
        envelope_ver={
            "ok": False,
            "critical_discrepancies": ["КРИТИЧНО: габарит X отличается на 25%"],
            "warnings": [],
            "hard_discrepancies": ["КРИТИЧНО: габарит X отличается на 25%"],
        }
    )
    v_crit = evaluate_agent_outcome(ws_crit, stop_reason="finalize")
    assert v_crit.build_status == "preview_review_required"
    assert any(b["code"] == "HARD_DISCREPANCY" for b in v_crit.blockers)

    ws_bbox = _make_verified_workspace(
        open_issues=["Непроверенная зона контура [120, 240, 380, 460] на виде V1"],
    )
    v_bbox = evaluate_agent_outcome(ws_bbox, stop_reason="finalize")
    assert v_bbox.build_status == "preview_review_required"
    assert any(b["code"] == "OPEN_ISSUE_GEOMETRY" for b in v_bbox.blockers)

    # Early stop on unverified build MUST block
    ws_bad_stop = _make_verified_workspace(
        reproj_by_view={"V1": {"ok": False, "body_supported": 0.45}},
    )
    v_stop = evaluate_agent_outcome(ws_bad_stop, stop_reason="max_steps_exceeded")
    assert v_stop.build_status == "preview_review_required"
    assert any(b["code"] == "MAX_STEPS_EXCEEDED" for b in v_stop.blockers)


# ---------------------------------------------------------------------------
# R1.4 two-sided 2D arbiter tests
# ---------------------------------------------------------------------------


def _make_2d_workspace(
    *,
    scale_mm_per_px: float = 0.5,
    sheet_px_per_mm: float = 2.0,
    include_second_label: bool = True,
    dim_value_mm: float = 100.0,
    indep_registry: list[dict[str, Any]] | None = None,
) -> CadAgentWorkspace:
    ws = CadAgentWorkspace(
        generation_id="r1_4_test",
        mode="2d",
        sheet_width_px=600,
        sheet_height_px=400,
        sheet_px_per_mm=sheet_px_per_mm,
    )
    entities: list[Any] = [
        Segment(id="s1", p1=Point(x=100, y=100), p2=Point(x=300, y=100)),
        Segment(id="s2", p1=Point(x=300, y=100), p2=Point(x=300, y=200)),
        Segment(id="s3", p1=Point(x=300, y=200), p2=Point(x=100, y=200)),
        Segment(id="s4", p1=Point(x=100, y=200), p2=Point(x=100, y=100)),
        Circle(id="c1", center=Point(x=200, y=150), radius=20),
        DimensionEntity(
            id="d1",
            kind="linear",
            p1=Point(x=100, y=100),
            p2=Point(x=300, y=100),
            text=f"{int(dim_value_mm)}",
            value_mm=dim_value_mm,
            refs=["s1"],
        ),
        TextEntity(id="t1", position=Point(x=200, y=80), text="100", height=12),
    ]
    if include_second_label:
        entities.append(TextEntity(id="t2", position=Point(x=220, y=150), text="Ø20", height=12))
        entities.append(
            DimensionEntity(
                id="d2",
                kind="diameter",
                p1=Point(x=180, y=150),
                p2=Point(x=220, y=150),
                text="Ø20",
                value_mm=20.0,
                refs=["c1"],
            )
        )
    ws.working_ir = CadIR(
        source=SourceInfo(image_width=600, image_height=400),
        scale=scale_mm_per_px,
        entities=entities,
    )
    ws.independent_label_registry = (
        indep_registry
        if indep_registry is not None
        else [
            {
                "id": "L1",
                "text": "100",
                "kind": "linear",
                "value": 100.0,
                "origin": "label",
                "bbox_px": [180, 65, 220, 95],
            },
            {
                "id": "L2",
                "text": "Ø20",
                "kind": "diameter",
                "value": 20.0,
                "origin": "label",
                "bbox_px": [200, 135, 245, 165],
            },
        ]
    )
    ws.terminal_action = {"action": "finalize", "summary": "done"}
    return ws


def test_r1_4_2d_arbiter_two_sided() -> None:
    # Known-good -> built_verified
    ws_ok = _make_2d_workspace()
    v_ok = evaluate_2d_arbiter(ws_ok, stop_reason="finalize")
    assert v_ok.build_status == "built_verified", v_ok.review_reasons

    # Corrupted 1: deleted label Ø20 -> fails missing_2d_texts / DIM_COVERAGE_LOW_2D
    ws_del = _make_2d_workspace(include_second_label=False)
    v_del = evaluate_2d_arbiter(ws_del, stop_reason="finalize")
    assert v_del.build_status == "preview_review_required"
    assert any(b["code"] in ("missing_2d_texts", "DIM_COVERAGE_LOW_2D") for b in v_del.blockers)

    # Corrupted 2: +8% scale mismatch -> fails SCALE_MISMATCH_2D
    ws_scale = _make_2d_workspace(scale_mm_per_px=0.54, sheet_px_per_mm=2.0)
    v_scale = evaluate_2d_arbiter(ws_scale, stop_reason="finalize")
    assert v_scale.build_status == "preview_review_required"
    assert any(b["code"] == "SCALE_MISMATCH_2D" for b in v_scale.blockers)

    # Corrupted 3: +10% wrong dimension value -> fails dim_agreement_low
    ws_dim = _make_2d_workspace(dim_value_mm=110.0)
    v_dim = evaluate_2d_arbiter(ws_dim, stop_reason="finalize")
    assert v_dim.build_status == "preview_review_required"
    assert any(b["code"] == "dim_agreement_low" for b in v_dim.blockers)

    # Corrupted 4: stopped on step limit -> fails MAX_STEPS_EXCEEDED
    ws_lim = _make_2d_workspace()
    ws_lim.terminal_action = None
    v_lim = evaluate_2d_arbiter(ws_lim, stop_reason="max_steps_exceeded")
    assert v_lim.build_status == "preview_review_required"
    assert any(b["code"] == "MAX_STEPS_EXCEEDED" for b in v_lim.blockers)

    # Corrupted 5: missing independent Stage 1 label registry -> fails NO_INDEPENDENT_LABEL_REGISTRY
    ws_no_reg = _make_2d_workspace(indep_registry=[])
    v_no_reg = evaluate_2d_arbiter(ws_no_reg, stop_reason="finalize")
    assert v_no_reg.build_status == "preview_review_required"
    assert any(b["code"] == "NO_INDEPENDENT_LABEL_REGISTRY" for b in v_no_reg.blockers)


# ---------------------------------------------------------------------------
# R1.1 & R1.2 live cad-kernel two-sided tests (skip if cad-kernel unreachable)
# ---------------------------------------------------------------------------


def _kernel_url() -> str:
    return os.environ.get("CAD_KERNEL_URL") or "http://172.18.0.4:8092"


def _kernel_available() -> bool:
    import httpx

    try:
        r = httpx.get(f"{_kernel_url().rstrip('/')}/health", timeout=2.0)
        return r.status_code == 200
    except Exception:
        return False


@pytest.mark.asyncio
async def test_r1_2_geometric_place_catches_deleted_and_shifted_hole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _kernel_available():
        pytest.skip("cad-kernel not reachable")
    url = _kernel_url()
    monkeypatch.setenv("CAD_KERNEL_URL", url)
    monkeypatch.setattr(cad_kernel.settings, "cad_kernel_url", url)

    async def _compile_plate(hole_x: float | None) -> dict[str, Any]:
        # Box 100x60x10 centered at (50, 30, 5) in cad_api (origin 0..100, 0..60, 0..10)
        # Hole at center_x_mm = 50 + hole_x, center_y_mm = 30
        lines = ["cad.extrude_box(width_mm=100.0, height_mm=60.0, depth_mm=10.0)"]
        if hole_x is not None:
            lines.append(
                f"cad.hole(diameter_mm=20.0, center_x_mm={50.0 + hole_x}, center_y_mm=30.0, through=True)"
            )
        ok, err, rt = await _compile_cad_api_code("\n".join(lines))
        assert ok, err
        return rt

    # Synthetic 2D front view of the plate (100x60 mm at 5 px/mm -> 500x300 px)
    # Plate center at (500, 400): x in [250, 750], y in [250, 550];
    # Hole at dx=+30mm -> px=650, y=400, radius=50px (diameter=100px = 20mm * 5 px/mm)
    img = np.full((800, 1000), 255, dtype=np.uint8)
    cv2.rectangle(img, (250, 250), (750, 550), 0, 3)
    cv2.circle(img, (650, 400), 50, 0, 3)
    ok_enc, png_buf = cv2.imencode(".png", img)
    assert ok_enc
    png_bytes = png_buf.tobytes()

    async def _run_case(hole_x: float | None, *, bound: bool = True) -> dict[str, Any]:
        rt = await _compile_plate(hole_x)
        ws = CadAgentWorkspace(
            generation_id="r1_2_case",
            sheet_width_px=1000,
            sheet_height_px=800,
            prepared_png=png_bytes,
            sheet_px_per_mm=5.0,
        )
        ws.view_registry = [
            ViewEntry(
                view_id="V1",
                role="front",
                bbox_px=[240, 240, 760, 560],
                scale=5.0,
            )
        ]
        ws.label_registry = [
            {
                "id": "L1",
                "text": "Ø20",
                "kind": "diameter",
                "value": 20.0,
                "origin": "label",
                "view_id": "V1" if bound else None,
                "bbox_px": [600, 350, 700, 450] if bound else None,
            }
        ]
        rec = BuildRecord(
            build_id="B1",
            step_index=1,
            engine="cad_api",
            code="plate",
            ok=True,
            kernel_summary={
                "solid_count": 1,
                "reprojection_by_view": {
                    "V1": {
                        "ok": True,
                        "scale_verified": True,
                        "body_supported": 0.98,
                        "sheet_explained": 0.95,
                        "extent_ok": True,
                        "u_hat": [1.0, 0.0, 0.0],
                        "d_hat": [0.0, -1.0, 0.0],
                        "n_hat": [0.0, 0.0, 1.0],
                        "origin_xy": [500.0, 400.0],
                        "px_per_mm": 5.0,
                    }
                },
            },
        )
        ws.builds.append(rec)
        ws.current_build_id = "B1"
        ws.runtime_builds["B1"] = rt
        env = await run_verify_labels(ws, build_id="B1")
        return {"verify": env.data}

    # 1. Ideal hole at +30 mm -> matched at place
    res_ok = await _run_case(30.0, bound=True)
    assert len(res_ok["verify"]["matched"]) == 1, res_ok["verify"]
    assert len(res_ok["verify"]["missed"]) == 0

    # 2. Deleted hole -> missed at place
    res_del = await _run_case(None, bound=True)
    assert len(res_del["verify"]["matched"]) == 0
    assert len(res_del["verify"]["missed"]) == 1

    # 3. Shifted hole to -30 mm -> value_found STILL 1.0, but geometric-place FAILS!
    res_shift = await _run_case(-30.0, bound=True)
    assert res_shift["verify"]["labels_value_found_share"] == 1.0
    assert len(res_shift["verify"]["matched"]) == 0, res_shift["verify"]
    assert len(res_shift["verify"]["missed"]) == 1

    # 4. Unbound label -> non_measurable (NEVER matched)
    res_unbound = await _run_case(30.0, bound=False)
    assert len(res_unbound["verify"]["matched"]) == 0
    assert len(res_unbound["verify"]["non_measurable"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sheet_id,png_rel,step_rel,truth_labels", SYNTH_DEV_SHEETS)
async def test_r1_1_synthetic_dev_sheet_ideal_passes_and_5pct_stretch_fails(
    sheet_id: str,
    png_rel: str,
    step_rel: str,
    truth_labels: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _kernel_available():
        pytest.skip("cad-kernel not reachable")
    url = _kernel_url()
    monkeypatch.setenv("CAD_KERNEL_URL", url)
    monkeypatch.setattr(cad_kernel.settings, "cad_kernel_url", url)

    png_path = REPO_ROOT / png_rel
    step_path = REPO_ROOT / step_rel
    assert png_path.is_file(), f"missing {png_path}"
    assert step_path.is_file(), f"missing {step_path}"

    png_bytes = png_path.read_bytes()
    step_bytes = step_path.read_bytes()
    gray = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    h, w = gray.shape[:2]

    views = detect_sheet_views(gray)
    assert len(views) >= 1, f"{sheet_id}: no views detected"

    label_reg = []
    for idx, txt in enumerate(truth_labels, start=1):
        p = parse_label(txt)
        label_reg.append(
            {
                "id": f"L{idx}",
                "text": txt,
                "kind": p.kind,
                "value": p.value,
                "origin": "label",
            }
        )

    # Ideal STEP
    cand_ok, rep_ok = await cad_kernel.step_to_brep_candidate(step_bytes, label=f"{sheet_id}_ideal")
    ws_ok = CadAgentWorkspace(
        generation_id=f"{sheet_id}_ok",
        sheet_width_px=w,
        sheet_height_px=h,
        prepared_png=png_bytes,
        view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
        label_registry=[dict(e) for e in label_reg],
    )
    resolve_sheet_px_per_mm(ws_ok, gray)
    b_ok = BuildRecord(
        build_id="B1",
        step_index=1,
        engine="cad_api",
        code="truth",
        ok=True,
        kernel_summary={
            "solid_count": int(rep_ok.get("solid_count") or 1),
            "bounds_mm": rep_ok.get("bounds_mm"),
            "volume_mm3": float(rep_ok.get("volume_mm3") or 0.0),
        },
    )
    ws_ok.builds.append(b_ok)
    ws_ok.current_build_id = "B1"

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

    ws_ok.runtime_builds["B1"] = {
        "candidate": cand_ok,
        "kernel_report": rep_ok,
        "brep_summary": _make_brep_summary(rep_ok),
        "measurements": {},
    }
    ws_ok.terminal_action = {"action": "finalize", "build_id": "B1", "summary": "ideal"}

    v_ok = await evaluate_agent_outcome_async(ws_ok, stop_reason="finalize")
    assert v_ok.build_status == "built_verified", (
        f"{sheet_id} ideal should be built_verified, got {v_ok.build_status}: "
        f"{v_ok.review_reasons} metrics={v_ok.metrics}"
    )

    # Corrupted STEP: +5% stretch along X & Y
    cand_bad, rep_bad = await cad_kernel.step_to_brep_candidate(
        step_bytes, scale_xyz=(1.05, 1.05, 1.0), label=f"{sheet_id}_stretch5"
    )
    ws_bad = CadAgentWorkspace(
        generation_id=f"{sheet_id}_bad",
        sheet_width_px=w,
        sheet_height_px=h,
        prepared_png=png_bytes,
        view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
        label_registry=[dict(e) for e in label_reg],
        sheet_px_per_mm=ws_ok.sheet_px_per_mm,
    )
    b_bad = BuildRecord(
        build_id="B1",
        step_index=1,
        engine="cad_api",
        code="truth_stretched",
        ok=True,
        kernel_summary={
            "solid_count": int(rep_bad.get("solid_count") or 1),
            "bounds_mm": rep_bad.get("bounds_mm"),
            "volume_mm3": float(rep_bad.get("volume_mm3") or 0.0),
        },
    )
    ws_bad.builds.append(b_bad)
    ws_bad.current_build_id = "B1"
    ws_bad.runtime_builds["B1"] = {
        "candidate": cand_bad,
        "kernel_report": rep_bad,
        "brep_summary": _make_brep_summary(rep_bad),
        "measurements": {},
    }
    ws_bad.terminal_action = {"action": "finalize", "build_id": "B1", "summary": "stretched"}

    v_bad = await evaluate_agent_outcome_async(ws_bad, stop_reason="finalize")
    assert v_bad.build_status != "built_verified", (
        f"{sheet_id} +5% stretched MUST NOT be built_verified! metrics={v_bad.metrics}"
    )

    # Pure image-space reprojection check (no labels): on synth_shaft_0, +5% stretch
    # must STILL fail via counterfactual F1_sharp scale gain alone!
    if sheet_id == "synth_shaft_0":
        ws_nolbl = CadAgentWorkspace(
            generation_id=f"{sheet_id}_bad_nolbl",
            sheet_width_px=w,
            sheet_height_px=h,
            prepared_png=png_bytes,
            view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
            label_registry=[],
            sheet_px_per_mm=ws_ok.sheet_px_per_mm,
        )
        ws_nolbl.builds.append(
            BuildRecord(
                build_id="B1",
                step_index=1,
                engine="cad_api",
                code="truth_stretched_nolbl",
                ok=True,
                kernel_summary={"solid_count": 1},
            )
        )
        ws_nolbl.current_build_id = "B1"
        ws_nolbl.runtime_builds["B1"] = {
            "candidate": cand_bad,
            "kernel_report": rep_bad,
            "brep_summary": _make_brep_summary(rep_bad),
            "measurements": {},
        }
        ws_nolbl.terminal_action = {"action": "finalize", "build_id": "B1", "summary": "stretched"}
        v_nolbl = await evaluate_agent_outcome_async(ws_nolbl, stop_reason="finalize")
        assert v_nolbl.build_status != "built_verified", (
            f"{sheet_id} +5% stretched without labels MUST STILL fail reprojection! {v_nolbl}"
        )


@pytest.mark.asyncio
async def test_r1_1_plate_2_frame_lines_not_erased_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-R1g: rectangular plate outer contour colinear with GOST extension lines must not be erased."""
    if not _kernel_available():
        pytest.skip("cad-kernel not reachable")
    url = _kernel_url()
    monkeypatch.setenv("CAD_KERNEL_URL", url)
    monkeypatch.setattr(cad_kernel.settings, "cad_kernel_url", url)

    png_path = REPO_ROOT / "cad-dataset-out/digitization-bench/assets/png/synth_plate_2.png"
    step_path = REPO_ROOT / "cad-dataset-out/digitization-bench/assets/step/synth_plate_2.step"
    if not png_path.is_file() or not step_path.is_file():
        pytest.skip("synth_plate_2 fixture missing")

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    entry = next(e for e in manifest["entries"] if e["id"] == "synth_plate_2")
    truth_labels = [str(x["text"]).strip() for x in entry["truth"]["labels"] if x.get("text")]

    png_bytes = png_path.read_bytes()
    step_bytes = step_path.read_bytes()
    gray = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    h, w = gray.shape[:2]

    views = detect_sheet_views(gray)
    assert len(views) == 2, (
        f"expected 2 views on synth_plate_2, got {[(v.view_id, v.bbox_px) for v in views]}"
    )
    label_reg = [
        {
            "id": f"L{i}",
            "text": t,
            "kind": parse_label(t).kind,
            "value": parse_label(t).value,
            "origin": "label",
        }
        for i, t in enumerate(truth_labels, start=1)
    ]

    def _mk_ws(
        tag: str, cand: Any, rep: dict[str, Any], ppm: float | None = None
    ) -> CadAgentWorkspace:
        bm = rep.get("bounds_mm")
        b_list = (
            [float(bm["x"]), float(bm["y"]), float(bm["z"])]
            if isinstance(bm, dict)
            else list(bm or [])
        )
        ws = CadAgentWorkspace(
            generation_id=tag,
            sheet_width_px=w,
            sheet_height_px=h,
            prepared_png=png_bytes,
            view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
            label_registry=[dict(e) for e in label_reg],
            sheet_px_per_mm=ppm,
        )
        if ppm is None:
            resolve_sheet_px_per_mm(ws, gray)
        ws.builds.append(
            BuildRecord(
                build_id="B1",
                step_index=1,
                engine="cad_api",
                code=tag,
                ok=True,
                kernel_summary={
                    "solid_count": int(rep.get("solid_count") or 1),
                    "bounds_mm": bm,
                    "volume_mm3": float(rep.get("volume_mm3") or 0.0),
                },
            )
        )
        ws.current_build_id = "B1"
        ws.runtime_builds["B1"] = {
            "candidate": cand,
            "kernel_report": rep,
            "brep_summary": {
                "solid_count": 1,
                "volume_mm3": float(rep.get("volume_mm3") or 0.0),
                "bounds_mm": b_list,
            },
            "measurements": {},
        }
        ws.terminal_action = {"action": "finalize", "build_id": "B1", "summary": tag}
        return ws

    cand_ok, rep_ok = await cad_kernel.step_to_brep_candidate(step_bytes, label="plate2_ideal")
    ws_ok = _mk_ws("plate2_ok", cand_ok, rep_ok)
    assert ws_ok.sheet_px_per_mm is not None and abs(ws_ok.sheet_px_per_mm - 11.81) <= 0.25
    v_ok = await evaluate_agent_outcome_async(ws_ok, stop_reason="finalize")
    assert v_ok.build_status == "built_verified", v_ok.review_reasons

    cand_bad, rep_bad = await cad_kernel.step_to_brep_candidate(
        step_bytes, scale_xyz=(1.05, 1.05, 1.0), label="plate2_stretch5"
    )
    ws_bad = _mk_ws("plate2_bad", cand_bad, rep_bad, ppm=ws_ok.sheet_px_per_mm)
    v_bad = await evaluate_agent_outcome_async(ws_bad, stop_reason="finalize")
    assert v_bad.build_status != "built_verified"


@pytest.mark.asyncio
async def test_r1_1_undersized_housing_missing_ears_rejected_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-R1f: -12% undersized housing omitting outer ears must fail REPROJECT_SCALE_MISMATCH."""
    if not _kernel_available():
        pytest.skip("cad-kernel not reachable")
    url = _kernel_url()
    monkeypatch.setenv("CAD_KERNEL_URL", url)
    monkeypatch.setattr(cad_kernel.settings, "cad_kernel_url", url)

    png_path = REPO_ROOT / "cad-dataset-out/digitization-bench/assets/png/synth_housing_1.png"
    step_path = REPO_ROOT / "cad-dataset-out/digitization-bench/assets/step/synth_housing_1.step"
    if not png_path.is_file() or not step_path.is_file():
        pytest.skip("synth_housing_1 fixture missing")

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    entry = next(e for e in manifest["entries"] if e["id"] == "synth_housing_1")
    truth_labels = [str(x["text"]).strip() for x in entry["truth"]["labels"] if x.get("text")]

    png_bytes = png_path.read_bytes()
    step_bytes = step_path.read_bytes()
    gray = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    h, w = gray.shape[:2]
    views = detect_sheet_views(gray)
    label_reg = [
        {
            "id": f"L{i}",
            "text": t,
            "kind": parse_label(t).kind,
            "value": parse_label(t).value,
            "origin": "label",
        }
        for i, t in enumerate(truth_labels, start=1)
    ]

    async def _eval(scale_xyz: tuple[float, float, float], ppm: float | None = None):
        cand, rep = await cad_kernel.step_to_brep_candidate(
            step_bytes, scale_xyz=scale_xyz, label="h1"
        )
        bm = rep.get("bounds_mm")
        b_list = (
            [float(bm["x"]), float(bm["y"]), float(bm["z"])]
            if isinstance(bm, dict)
            else list(bm or [])
        )
        ws = CadAgentWorkspace(
            generation_id="h1",
            sheet_width_px=w,
            sheet_height_px=h,
            prepared_png=png_bytes,
            view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
            label_registry=[dict(e) for e in label_reg],
            sheet_px_per_mm=ppm,
        )
        if ppm is None:
            resolve_sheet_px_per_mm(ws, gray)
        ws.builds.append(
            BuildRecord(
                build_id="B1",
                step_index=1,
                engine="cad_api",
                code="h1",
                ok=True,
                kernel_summary={
                    "solid_count": int(rep.get("solid_count") or 1),
                    "bounds_mm": bm,
                    "volume_mm3": float(rep.get("volume_mm3") or 0.0),
                },
            )
        )
        ws.current_build_id = "B1"
        ws.runtime_builds["B1"] = {
            "candidate": cand,
            "kernel_report": rep,
            "brep_summary": {
                "solid_count": 1,
                "volume_mm3": float(rep.get("volume_mm3") or 0.0),
                "bounds_mm": b_list,
            },
            "measurements": {},
        }
        ws.terminal_action = {"action": "finalize", "build_id": "B1", "summary": "h1"}
        return await evaluate_agent_outcome_async(ws, stop_reason="finalize"), ws.sheet_px_per_mm

    v_ok, ppm = await _eval((1.0, 1.0, 1.0))
    assert v_ok.build_status == "built_verified", v_ok.review_reasons

    v_under, _ = await _eval((0.88, 0.88, 1.0), ppm=ppm)
    assert v_under.build_status != "built_verified"
    assert any(b.get("code") == "REPROJECT_SCALE_MISMATCH" for b in v_under.blockers), (
        v_under.blockers
    )


def test_r1_2_stage1_russian_view_id_exterior_labels_rebind() -> None:
    """D-R1h: Stage 1 Russian view_id and exterior GOST dimension-stack labels rebind cleanly."""
    png_path = REPO_ROOT / "cad-dataset-out/digitization-bench/assets/png/synth_housing_0.png"
    if not png_path.is_file():
        pytest.skip("synth_housing_0 fixture missing")
    gray = cv2.imread(str(png_path), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    h, w = gray.shape[:2]
    views = detect_sheet_views(gray)
    # Exterior GOST dimension-stack labels above v1 carrying bogus Stage 1 VLM view_id="Вид 4"
    stage1_labels = [
        {
            "id": "lbl_1",
            "text": "80",
            "kind": "linear",
            "value": 80.0,
            "view_id": "Вид 4",
            "bbox_px": [1541.8, 234.4, 1606.9, 273.1],
        },
        {
            "id": "lbl_2",
            "text": "69",
            "kind": "linear",
            "value": 69.0,
            "view_id": "Вид 4",
            "bbox_px": [1495.0, 315.3, 1556.0, 355.7],
        },
        {
            "id": "lbl_3",
            "text": "40",
            "kind": "linear",
            "value": 40.0,
            "view_id": "Вид 1",
            "bbox_px": [1407.5, 397.9, 1468.5, 438.4],
        },
        {
            "id": "lbl_4",
            "text": "11",
            "kind": "linear",
            "value": 11.0,
            "view_id": "Вид 1",
            "bbox_px": [1314.0, 477.1, 1370.9, 517.6],
        },
        {
            "id": "lbl_5",
            "text": "27",
            "kind": "linear",
            "value": 27.0,
            "view_id": "Вид 2",
            "bbox_px": [2115.0, 326.0, 2175.0, 365.0],
        },
        {
            "id": "lbl_6",
            "text": "23",
            "kind": "linear",
            "value": 23.0,
            "view_id": "Вид 2",
            "bbox_px": [2105.0, 408.0, 2165.0, 447.0],
        },
    ]
    ws = CadAgentWorkspace(
        generation_id="r1_2_rebind",
        sheet_width_px=w,
        sheet_height_px=h,
        view_registry=[ViewEntry.from_dict(v.to_dict()) for v in views],
        label_registry=stage1_labels,
    )
    res = resolve_sheet_px_per_mm(ws, gray)
    assert res["px_per_mm"] is not None
    assert abs(float(res["px_per_mm"]) - 5.906) <= 0.15, res
    valid_vids = {v.view_id for v in ws.view_registry}
    assert all(e["view_id"] in valid_vids for e in ws.label_registry), ws.label_registry
