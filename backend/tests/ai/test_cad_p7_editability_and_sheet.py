"""Unit tests for Phase P7 (P7.1 brep_step EMG nodes, P7.2 LabelRegistry sheet dims, P7.3 sheet_compare)."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.ai.cad_agent.verify_tools import compare_generated_sheet_to_source
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
from app.ai.cad_ir.schema import DimensionEntity, Point, TextEntity
from app.ai.cad_ir.sheet_from_solid import SheetPlan, _candidate_feature_dimensions
from app.ai.cad_native.runner_client import NativeRunResult
from app.ai.cad_native.steps import (
    BrepStepRecord,
    NativeStepsRunResult,
    extract_step_name,
    make_brep_step_features,
    parse_native_script_steps,
)
from app.tasks.cad_trace import _rebuild_native_brep_from_steps


def test_parse_native_script_steps_handles_comment_and_call_markers():
    script = """
import Part
from FreeCAD import Vector

# STEP("база")
body = Part.makeBox(80, 60, 20)
result = body

STEP("отверстие")
hole = Part.makeCylinder(5, 20, Vector(40, 30, 0))
result = result.cut(hole)

# STEP: фаска
result = result.removeSplitter()
"""
    steps = parse_native_script_steps(script)
    assert [name for name, _ in steps] == ["база", "отверстие", "фаска"]
    assert "import Part" in steps[0][1]
    assert "Part.makeBox" in steps[0][1]
    assert "Part.makeCylinder" in steps[1][1]
    assert "removeSplitter" in steps[2][1]
    assert extract_step_name('STEP("фланец")\nresult = a', "fallback") == "фланец"


def test_parse_native_script_steps_fallback_without_markers():
    steps = parse_native_script_steps("result = Part.makeBox(10, 10, 10)")
    assert steps == [("body", "result = Part.makeBox(10, 10, 10)")]


def test_make_brep_step_features_never_contains_brep_zlib_b64():
    recs = [
        BrepStepRecord(
            step_index=0,
            step_name="base",
            code_fragment="result = Part.makeBox(80, 60, 20)",
            volume_after_mm3=96000.0,
            volume_delta_mm3=96000.0,
        ),
        BrepStepRecord(
            step_index=1,
            step_name="hole",
            code_fragment="result = result.cut(Part.makeCylinder(5, 20))",
            volume_after_mm3=94429.2,
            volume_delta_mm3=-1570.8,
        ),
    ]
    feats = make_brep_step_features(recs)
    assert len(feats) == 2
    assert all(f.kind == "brep_step" for f in feats)
    serialized = json.dumps([f.model_dump(mode="json") for f in feats])
    assert "brep_zlib_b64" not in serialized
    assert feats[1].params["volume_delta_mm3"] == -1570.8


@pytest.mark.asyncio
async def test_rebuild_native_brep_from_steps_updates_brep_ref_and_volume_deltas():
    raw_brep = b"DBRep_DrawableShape_TEST_BYTES"
    expected_sha = hashlib.sha256(raw_brep).hexdigest()
    cand = FeatureTreeCandidate(
        label="Корпус",
        score=0.92,
        features=[
            Feature3D(
                kind="brep",
                params={"brep_ref": {"path": "old.brep", "sha256": "0" * 64}},
            ),
            Feature3D(
                kind="brep_step",
                params={
                    "step_index": 0,
                    "step_name": "base",
                    "code_fragment": "result = Part.makeBox(100, 60, 20)",
                },
            ),
            Feature3D(
                kind="brep_step",
                params={
                    "step_index": 1,
                    "step_name": "bore",
                    "code_fragment": "result = result.cut(Part.makeCylinder(10, 20))",
                },
            ),
        ],
    )
    fake_res = NativeStepsRunResult(
        ok=True,
        run_res=NativeRunResult(
            ok=True,
            brep_bytes=raw_brep,
            brep_sha256=expected_sha,
            measurements={"volume_mm3": 113716.8, "bbox": {"x": 100.0, "y": 60.0, "z": 20.0}},
        ),
        steps=[
            BrepStepRecord(0, "base", "result = Part.makeBox(100, 60, 20)", 120000.0, 120000.0),
            BrepStepRecord(
                1, "bore", "result = result.cut(Part.makeCylinder(10, 20))", 113716.8, -6283.2
            ),
        ],
    )
    uploaded: list[tuple[bytes, str, str]] = []

    with (
        patch(
            "app.ai.cad_native.steps.execute_native_steps_in_session",
            new=AsyncMock(return_value=fake_res),
        ),
        patch(
            "app.storage.upload_file",
            side_effect=lambda data, path, ct: uploaded.append((data, path, ct)),
        ),
    ):
        ok, err = await _rebuild_native_brep_from_steps(
            cand, generation_id="gen-p7-1", owner_sub="alice"
        )

    assert ok is True
    assert err == ""
    assert len(uploaded) == 1
    assert uploaded[0][0] == raw_brep
    brep_feat = cand.features[0]
    assert brep_feat.params["brep_ref"]["sha256"] == expected_sha
    assert "brep_zlib_b64" not in brep_feat.params
    assert "brep_zlib_b64" not in json.dumps(cand.model_dump(mode="json"))
    assert cand.features[1].params["volume_delta_mm3"] == 120000.0
    assert cand.features[2].params["volume_delta_mm3"] == -6283.2


def test_candidate_feature_dimensions_places_label_registry_dimensions_any_class():
    # Minimal projected front view of an 80x40 plate with a Ø20 circle
    drawing = {
        "views": [
            {
                "kind": "front",
                "origin": [100.0, 100.0],
                "bounds_mm": {"u_min": 0.0, "u_max": 80.0, "v_min": 0.0, "v_max": 40.0},
                "visible": [
                    {"type": "line", "points": [[0.0, 0.0], [80.0, 0.0]]},
                    {"type": "line", "points": [[80.0, 0.0], [80.0, 40.0]]},
                    {"type": "line", "points": [[80.0, 40.0], [0.0, 40.0]]},
                    {"type": "line", "points": [[0.0, 40.0], [0.0, 0.0]]},
                    {"type": "circle", "center": [40.0, 20.0], "radius": 10.0},
                ],
                "hidden": [],
            }
        ],
        "dimensions": [],
    }
    plan = SheetPlan(
        part_class="solid_rotation",
        views=[{"kind": "front", "label": "Главный вид"}],
        view_reasons=[],
        ratio=1.0,
        scale_label="1:1",
        sheet_format="A4",
        landscape=True,
        layout_w_mm=297.0,
        layout_h_mm=210.0,
        geometry_only=True,
        scaffold_views=set(),
    )
    spec = {
        "engine": "cad_api",
        "regions": [{"id": "v1", "role": "front"}],
        "label_registry": [
            {
                "id": "L1",
                "text": "Ø20H7",
                "kind": "diameter",
                "value": 20.0,
                "origin": "label",
                "view_id": "v1",
            },
            {
                "id": "L2",
                "text": "80±0,1",
                "kind": "linear",
                "value": 80.0,
                "origin": "label",
                "view_id": "v1",
            },
            {
                "id": "L3",
                "text": "1,6×45°",
                "kind": "chamfer",
                "value": 1.6,
                "origin": "label",
                "view_id": "v1",
            },
        ],
        "label_verification": {
            "matched": [{"id": "L1", "text": "Ø20H7", "kind": "diameter", "value": 20.0}]
        },
    }
    cand = SimpleNamespace(features=[])
    _candidate_feature_dimensions(
        drawing, cand, spec, {"bounds_mm": {"x": 80, "y": 40, "z": 10}}, plan
    )

    placed = drawing["dimensions"]
    labels = {d.get("label") for d in placed}
    assert "Ø20H7" in labels
    assert "80±0,1" in labels
    assert all(
        d.get("measured_by") == "label_registry"
        for d in placed
        if d.get("label") in ("Ø20H7", "80±0,1")
    )
    notes = [a.get("text", "") for a in spec.get("annotations") or []]
    assert any("1,6×45°" in n for n in notes)


def test_compare_generated_sheet_to_source_detects_missing_labels_and_views():
    ir = SimpleNamespace(
        entities=[
            DimensionEntity(
                id="d1",
                layer="dimensions",
                kind="diameter",
                p1=Point(x=0.0, y=0.0),
                p2=Point(x=30.0, y=0.0),
                value_mm=30.0,
                text="Ø30H7",
            ),
            TextEntity(id="t1", layer="text", position=Point(x=10.0, y=10.0), text="100"),
        ]
    )
    registry = [
        {"id": "L1", "text": "Ø30H7", "kind": "diameter", "value": 30.0, "origin": "label"},
        {"id": "L2", "text": "100", "kind": "linear", "value": 100.0, "origin": "label"},
        {"id": "L3", "text": "M12×1,5", "kind": "thread", "value": 12.0, "origin": "label"},
        {"id": "L4", "text": "55", "kind": "linear", "value": 55.0, "origin": "measured"},
    ]
    source_views = [
        {"view_id": "v1", "role": "front", "has_hatch": False},
        {"view_id": "v2", "role": "section", "has_hatch": True},
        {"view_id": "v3", "role": "title_block", "has_hatch": False},
    ]

    cmp_partial = compare_generated_sheet_to_source(
        ir,
        label_registry=registry,
        source_views=source_views,
        built_views=[{"kind": "front", "is_section": False}],
    )
    assert cmp_partial["ok"] is False
    assert cmp_partial["matched_labels_count"] == 2
    assert cmp_partial["total_source_labels"] == 3  # L4 is origin=measured, excluded
    assert [m["text"] for m in cmp_partial["missing_labels"]] == ["M12×1,5"]
    assert len(cmp_partial["missing_views"]) == 1
    assert cmp_partial["missing_views"][0]["role"] == "section"

    # When both label and section are present, comparison passes 100%
    ir_full = SimpleNamespace(
        entities=[
            *ir.entities,
            TextEntity(id="t2", layer="text", position=Point(x=20.0, y=20.0), text="M12x1.5"),
        ]
    )
    cmp_full = compare_generated_sheet_to_source(
        ir_full,
        label_registry=registry,
        source_views=source_views,
        built_views=[
            {"kind": "front", "is_section": False},
            {"kind": "front_section", "is_section": True},
        ],
    )
    assert cmp_full["ok"] is True
    assert cmp_full["label_coverage_share"] == 1.0
    assert cmp_full["missing_labels"] == []
    assert cmp_full["missing_views"] == []
