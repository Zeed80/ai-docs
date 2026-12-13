"""Parity & regression tests for Rust `aidocs_fastcore` CAD native core (Package R5-CAD)."""

from __future__ import annotations

import math

import aidocs_fastcore
import pytest

from app.ai.cad_ir.constraints import analyze_constraints, solve_constraints
from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    CadParameter,
    Circle,
    GeometricConstraint,
    Point,
    Segment,
    SketchPointRef,
)
from app.ai.cad_solid import _sketch_closure_error, sketch_contour_diagnostics
from app.ai.cad_views.nominals import snap_axis, snap_diameter


def test_rust_fastcore_exposes_cad_symbols():
    for sym in (
        "cad_snap_nominal_axis",
        "cad_snap_nominal_diameter",
        "cad_sketch_contour_metrics",
        "cad_solve_sketch_constraints",
        "cad_analyze_sketch_constraints",
    ):
        assert hasattr(aidocs_fastcore, sym), f"Missing {sym} on aidocs_fastcore"


def test_snap_axis_and_diameter_parity():
    stations = [0.12, 20.18, 50.1, 114.88]
    labels = [20.0, 30.0, 65.0, 115.0]
    res_chain = snap_axis(stations, labels, tolerance=0.5, overall=115.0, chain=True)
    assert res_chain[0.12] == 0.0
    assert res_chain[20.18] == 20.0
    assert res_chain[50.1] == 50.0
    assert res_chain[114.88] == 115.0

    res_plain = snap_axis([0.05, 89.75], [90.0], tolerance=0.5, overall=90.0, chain=False)
    assert res_plain[0.05] == 0.0
    assert res_plain[89.75] == 90.0

    # GOST 6636 whole-mm preference over groove bottom 49.5
    assert snap_diameter(49.8, [49.5, 50.0], share=0.03) == 50.0
    assert snap_diameter(12.3, [20.0, 30.0], share=0.03) == 12.3


def test_sketch_contour_metrics_and_closure():
    rect = [
        {"kind": "line", "to": [100.0, 0.0]},
        {"kind": "line", "to": [100.0, 40.0]},
        {"kind": "line", "to": [0.0, 40.0]},
        {"kind": "line", "to": [0.0, 0.0]},
    ]
    assert _sketch_closure_error(rect) == pytest.approx(0.0, abs=1e-9)
    diag = sketch_contour_diagnostics(rect)
    assert diag is not None
    assert diag["signed_area_mm2"] == pytest.approx(4000.0, rel=1e-6)
    assert diag["perimeter_mm"] == pytest.approx(280.0, rel=1e-6)
    assert diag["has_self_intersection"] is False

    bowtie = [
        {"kind": "line", "to": [20.0, 0.0]},
        {"kind": "line", "to": [0.0, 20.0]},
        {"kind": "line", "to": [20.0, 20.0]},
        {"kind": "line", "to": [0.0, 0.0]},
    ]
    diag_bowtie = sketch_contour_diagnostics(bowtie)
    assert diag_bowtie is not None
    assert diag_bowtie["has_self_intersection"] is True

    assert _sketch_closure_error([{"kind": "line", "to": ["bad"]}]) is None


def test_rust_constraint_solver_and_dof_analyzer():
    ir = CadIR(
        source={"image_width": 1000, "image_height": 1000},
        entities=[
            Segment(id="s1", p1=Point(x=0.0, y=0.0), p2=Point(x=98.2, y=1.8)),
            Circle(id="c1", center=Point(x=50.0, y=25.0), radius=9.4),
            Arc(
                id="a1",
                center=Point(x=51.0, y=24.0),
                radius=14.6,
                start_angle=0.0,
                end_angle=90.0,
            ),
        ],
        parameters=[CadParameter(name="L", value=100.0), CadParameter(name="D", value=20.0)],
        constraints=[
            GeometricConstraint(id="c_h", kind="horizontal", entity_ids=["s1"], tolerance=1e-3),
            GeometricConstraint(
                id="c_d",
                kind="distance",
                refs=[
                    SketchPointRef(entity_id="s1", point="p1"),
                    SketchPointRef(entity_id="s1", point="p2"),
                ],
                parameter="L",
                tolerance=1e-3,
            ),
            GeometricConstraint(
                id="c_dia",
                kind="diameter",
                entity_ids=["c1"],
                parameter="D",
                tolerance=1e-3,
            ),
            GeometricConstraint(
                id="c_conc",
                kind="concentric",
                entity_ids=["c1", "a1"],
                tolerance=1e-3,
            ),
            GeometricConstraint(
                id="c_rad",
                kind="radius",
                entity_ids=["a1"],
                value=15.0,
                tolerance=1e-3,
            ),
        ],
    )

    dof_before = analyze_constraints(ir)
    assert dof_before.unknowns == 10
    assert dof_before.equations == 6
    assert dof_before.rank == 6
    assert dof_before.dof == 4
    assert dof_before.state == "under_constrained"
    assert dof_before.conflict is True

    solved = solve_constraints(ir)
    assert solved.converged is True
    assert solved.residual < 1e-6
    assert "rust-lm" in solved.message

    s1 = ir.entity_by_id("s1")
    c1 = ir.entity_by_id("c1")
    a1 = ir.entity_by_id("a1")
    assert isinstance(s1, Segment)
    assert isinstance(c1, Circle)
    assert isinstance(a1, Arc)
    assert math.hypot(s1.p2.x - s1.p1.x, s1.p2.y - s1.p1.y) == pytest.approx(100.0, abs=1e-4)
    assert abs(s1.p2.y - s1.p1.y) < 1e-4
    assert c1.radius == pytest.approx(10.0, abs=1e-4)
    assert a1.radius == pytest.approx(15.0, abs=1e-4)
    assert math.hypot(c1.center.x - a1.center.x, c1.center.y - a1.center.y) < 1e-4
    # Arc sweep angles remain untouched
    assert a1.start_angle == 0.0
    assert a1.end_angle == 90.0

    dof_after = analyze_constraints(ir)
    assert dof_after.conflict is False
    assert dof_after.rank == 6
