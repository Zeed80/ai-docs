"""Unit tests for Phase P8 (cad_agent_2d: associative DimensionEntity.refs, shared patch_ir, 2D tools & arbiter)."""

from __future__ import annotations

import pytest

from app.ai.cad_agent.arbiter import evaluate_2d_arbiter
from app.ai.cad_agent.ir_2d_tools import evaluate_2d_dimensions, evaluate_2d_texts
from app.ai.cad_agent.tools import build_default_2d_registry
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.cad_ir.dim_render import (
    compute_dimension_points_from_refs,
    resolve_dimension_endpoints,
    sync_associative_dimensions,
)
from app.ai.cad_ir.dxf_render import render_ir_to_dxf
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    DimensionEntity,
    Point,
    Segment,
    SourceInfo,
    TextEntity,
)
from app.ai.cad_ir.svg_render import render_ir_to_svg
from app.services.cad_ir_patch import IrPatchApplyError, apply_ir_patch_ops


def _sample_ir() -> CadIR:
    return CadIR(
        source=SourceInfo(generation_id="p8-test", image_width=400, image_height=300),
        scale=0.5,
        entities=[
            Segment(
                id="s1",
                p1=Point(x=20.0, y=50.0),
                p2=Point(x=220.0, y=50.0),
                line_class="contour",
            ),
            Segment(
                id="s2",
                p1=Point(x=20.0, y=150.0),
                p2=Point(x=220.0, y=150.0),
                line_class="contour",
            ),
            Circle(
                id="c1",
                center=Point(x=120.0, y=100.0),
                radius=20.0,
                line_class="contour",
            ),
            TextEntity(id="t1", position=Point(x=10.0, y=20.0), text="Ra 1,6"),
        ],
    )


def test_dimension_entity_refs_backward_compat_and_associative_sync():
    # Legacy JSON without `refs` deserializes cleanly to []
    legacy = DimensionEntity.model_validate(
        {
            "type": "dimension",
            "kind": "linear",
            "p1": {"x": 0.0, "y": 0.0},
            "p2": {"x": 100.0, "y": 0.0},
            "text": "50",
            "value_mm": 50.0,
        }
    )
    assert legacy.refs == []

    ir = _sample_ir()
    # Parallel segments distance (y=50 to y=150 -> 100 px -> 50 mm at scale=0.5)
    pts_par = compute_dimension_points_from_refs(ir, "linear", ["s1", "s2"])
    assert pts_par is not None
    assert abs(pts_par[1].y - pts_par[0].y) == pytest.approx(100.0, abs=1e-3)

    # Circle diameter (r=20 -> 40 px -> 20 mm)
    pts_dia = compute_dimension_points_from_refs(ir, "diameter", ["c1"])
    assert pts_dia is not None
    assert abs(pts_dia[1].x - pts_dia[0].x) == pytest.approx(40.0, abs=1e-3)

    dim = DimensionEntity(
        id="d1",
        kind="linear",
        p1=pts_par[0],
        p2=pts_par[1],
        text="50",
        value_mm=50.0,
        refs=["s1", "s2"],
    )
    ir.entities.append(dim)

    # Moving s2 by dy=+40 via apply_ir_patch_ops automatically updates dim.p2!
    apply_ir_patch_ops(
        ir, [{"op": "move", "entity_id": "s2", "dx": 0.0, "dy": 40.0}], actor="human"
    )
    dp1, dp2 = resolve_dimension_endpoints(ir, dim)
    assert abs(dp2.y - dp1.y) == pytest.approx(140.0, abs=1e-3)
    assert sync_associative_dimensions(ir) == 1

    # SVG and DXF renderers succeed with associative DimensionEntity.refs
    svg = render_ir_to_svg(ir)
    assert b"50" in svg
    dxf_bytes = render_ir_to_dxf(ir)
    assert len(dxf_bytes) > 100


def test_apply_ir_patch_ops_is_atomic_on_error():
    ir = _sample_ir()
    orig_count = len(ir.entities)
    with pytest.raises(IrPatchApplyError):
        apply_ir_patch_ops(
            ir,
            [
                {"op": "delete", "entity_id": "t1"},
                {"op": "delete", "entity_id": "does_not_exist"},
            ],
            actor="human",
        )
    # Original IR is completely untouched
    assert len(ir.entities) == orig_count
    assert ir.entity_by_id("t1") is not None


@pytest.mark.asyncio
async def test_2d_tools_and_deterministic_arbiter():
    reg = build_default_2d_registry()
    tool_names = {t.name for t in reg.list_tools()}
    for required in (
        "ir.candidates",
        "ir.accept",
        "ir.add",
        "ir.update",
        "ir.delete",
        "ir.set_scale",
        "ir.add_dimension",
        "ir.add_hatch",
        "ir.add_text",
        "ir.title_block.set",
        "ir.snap",
        "ir.solve_constraints",
        "verify.overlay",
        "verify.dimensions",
        "verify.texts",
    ):
        assert required in tool_names

    ir = _sample_ir()
    ws = CadAgentWorkspace(
        generation_id="p8-ws",
        mode="2d",
        sheet_width_px=400,
        sheet_height_px=300,
        candidate_ir=ir.model_copy(deep=True),
        working_ir=ir.model_copy(deep=True),
        label_registry=[
            {"id": "L1", "text": "50", "kind": "linear", "value": 50.0, "origin": "label"},
            {"id": "L2", "text": "Ø20", "kind": "diameter", "value": 20.0, "origin": "label"},
            {"id": "L3", "text": "Ra 1,6", "kind": "roughness", "value": 1.6, "origin": "label"},
        ],
        independent_label_registry=[
            {"id": "L1", "text": "50", "kind": "linear", "value": 50.0, "origin": "label"},
            {"id": "L2", "text": "Ø20", "kind": "diameter", "value": 20.0, "origin": "label"},
            {"id": "L3", "text": "Ra 1,6", "kind": "roughness", "value": 1.6, "origin": "label"},
        ],
    )

    # Add two associative dimensions via 2D tool
    _, env1 = await reg.invoke(
        "ir.add_dimension",
        {"kind": "linear", "entity_a": "s1", "entity_b": "s2", "text": "50", "value_mm": 50.0},
        ws,
    )
    assert env1.ok is True
    _, env2 = await reg.invoke(
        "ir.add_dimension",
        {"kind": "diameter", "entity_a": "c1", "text": "Ø20", "value_mm": 20.0},
        ws,
    )
    assert env2.ok is True

    dims_res = evaluate_2d_dimensions(ws.working_ir)
    assert dims_res["ok"] is True
    assert dims_res["consistent_count"] == 2
    assert dims_res["agreement_share"] == 1.0

    texts_res = evaluate_2d_texts(ws.working_ir, ws.label_registry)
    assert texts_res["ok"] is True
    assert texts_res["exact_share"] == 1.0

    # Arbiter accepts complete 2D IR
    ws.terminal_action = {"action": "finalize", "summary": "VERIFIED"}
    verdict_ok = evaluate_2d_arbiter(ws)
    assert verdict_ok.build_status == "built_verified"
    assert verdict_ok.degraded is False

    # Model claiming VERIFIED cannot override missing texts or wrong scale
    ws.working_ir.scale = 5.0  # breaks dimension agreement!
    verdict_bad = evaluate_2d_arbiter(ws)
    assert verdict_bad.build_status == "preview_review_required"
    assert verdict_bad.degraded is True
    assert any("Размеры 2D" in r for r in verdict_bad.review_reasons)


@pytest.mark.asyncio
async def test_ir_snap_binds_witness_offset_dimension_to_contour_and_calibrates_scale():
    reg = build_default_2d_registry()
    # Two vertical contour edges at x=50 and x=250 (200 px apart), and an offset
    # horizontal dimension line at y=20 with value_mm=100 (implies scale=0.5 mm/px)
    ir = CadIR(
        source=SourceInfo(generation_id="p8-snap", image_width=400, image_height=300),
        scale=None,
        entities=[
            Segment(
                id="v_left",
                p1=Point(x=50.0, y=60.0),
                p2=Point(x=50.0, y=180.0),
                line_class="contour",
            ),
            Segment(
                id="v_right",
                p1=Point(x=250.0, y=60.0),
                p2=Point(x=250.0, y=180.0),
                line_class="contour",
            ),
            DimensionEntity(
                id="d_off",
                kind="linear",
                p1=Point(x=50.0, y=20.0),
                p2=Point(x=250.0, y=20.0),
                text="100",
                value_mm=100.0,
            ),
        ],
    )
    ws = CadAgentWorkspace(
        generation_id="p8-snap",
        mode="2d",
        sheet_width_px=400,
        sheet_height_px=300,
        working_ir=ir,
    )
    _, env = await reg.invoke("ir.snap", {"ops": ["dimensions"]}, ws)
    assert env.ok is True
    assert env.data["dimensions_bound"] == 1
    dim = ws.working_ir.entity_by_id("d_off")
    assert isinstance(dim, DimensionEntity)
    assert set(dim.refs) == {"v_left", "v_right"}
    assert ws.working_ir.scale == pytest.approx(0.5, abs=1e-4)
    chk = evaluate_2d_dimensions(ws.working_ir)
    assert chk["ok"] is True
    assert chk["consistent_count"] == 1
