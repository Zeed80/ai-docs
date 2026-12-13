"""Unit tests for 3D reconstruction fixes: revolve vertical shoulders, blind &
opposing bores, prismatic/assembly views_to_spec, connected EMG views/mates,
and candidate-driven ESKD auto-dimensioning.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.ai.cad_emg_compat import feature_tree_from_graph, spec_feature_tree_as_graph
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
from app.ai.cad_ir.sheet_from_solid import SheetPlan, _candidate_feature_dimensions
from app.ai.cad_views.revolve_body import revolve_candidate, revolve_points
from app.ai.cad_views.revolve_profile import HalfProfile
from app.ai.cad_views.to_spec import views_to_spec


def test_revolve_points_preserves_vertical_shoulders_without_duplicates() -> None:
    profile = HalfProfile(
        outer=[(0.0, 10.0), (50.0, 10.0), (50.0, 20.0), (100.0, 20.0)],
        inner=[],
        axis_y=0.0,
        x0=0.0,
        x1=100.0,
        line_px=2.0,
    )
    outer, bore = revolve_points(profile, axial_mm_per_px=1.0, radial_mm_per_px=1.0)
    assert bore == []
    assert outer == [
        {"r": 10.0, "z": 0.0},
        {"r": 10.0, "z": 50.0},
        {"r": 20.0, "z": 50.0},
        {"r": 20.0, "z": 100.0},
    ]


def test_revolve_points_keeps_blind_bore_closed_and_splits_opposing_bores() -> None:
    # Part length 100 mm, blind bore from left end z=0..30 and opposing blind bore z=70..100
    profile = HalfProfile(
        outer=[(0.0, 25.0), (100.0, 25.0)],
        inner=[
            (0.0, 8.0),
            (30.0, 8.0),
            (31.0, 0.0),
            (69.0, 0.0),
            (70.0, 10.0),
            (100.0, 10.0),
        ],
        axis_y=0.0,
        x0=0.0,
        x1=100.0,
        line_px=1.0,
    )
    outer, bore = revolve_points(profile, axial_mm_per_px=1.0, radial_mm_per_px=1.0)
    assert outer[0]["z"] == 0.0 and outer[-1]["z"] == 100.0
    # Left opening extends to -0.05, right opening extends to 100.05,
    # inner blind bottoms stay at 30.0 and 70.0 (not punched through).
    cand = revolve_candidate(outer, bore, "opposing-bore-part")
    params = cand["candidate"]["features"][0]["params"]
    assert "bore_runs" in params
    assert len(params["bore_runs"]) == 2
    left_run, right_run = params["bore_runs"]
    assert left_run[0]["z"] < 0.0
    assert left_run[-1]["z"] == 30.0
    assert right_run[0]["z"] == 70.0
    assert right_run[-1]["z"] > 100.0


def test_views_to_spec_supports_prismatic_and_multi_views() -> None:
    result = SimpleNamespace(
        profile={
            "kind": "prismatic",
            "body_mm": [80.0, 50.0, 30.0],
            "bounds_mm": [80.0, 50.0, 30.0],
            "source_box": [10, 20, 400, 300],
        },
        features=[],
        candidate={
            "candidate": {
                "features": [
                    {
                        "kind": "extrude",
                        "params": {"width_mm": 80.0, "height_mm": 50.0, "depth_mm": 30.0},
                    },
                    {
                        "kind": "hole",
                        "params": {
                            "diameter_mm": 12.0,
                            "through": True,
                            "placement": {
                                "origin": [40.0, 25.0, 30.0],
                                "axis": [0.0, 0.0, -1.0],
                                "ref": [1.0, 0.0, 0.0],
                            },
                        },
                    },
                ]
            }
        },
    )
    reading = SimpleNamespace(
        regions=[
            SimpleNamespace(role="view", name="Главный вид", box=[10, 20, 400, 300]),
            SimpleNamespace(role="view", name="Вид сверху", box=[10, 340, 400, 540]),
            SimpleNamespace(role="section", name="Разрез А-А", box=[440, 20, 700, 300]),
        ]
    )
    spec = views_to_spec(
        result, ["80", "50", "30", "Ø12"], source_box=(10, 20, 400, 300), reading=reading
    )
    assert spec is not None
    assert spec["main_view"]["profile"]["width_mm"] == 80.0
    assert len(spec["main_view"]["placed_features"]) == 1
    assert [v["kind"] for v in spec["views"]] == ["front", "top", "section"]


def test_connected_emg_emits_views_and_assembly_components() -> None:
    spec = {
        "schema_version": 1,
        "part": "Узел",
        "title_block": {"name": "Узел", "material": "Сталь 45"},
        "main_view": {
            "type": "plate",
            "profile": {
                "shape": "rectangle",
                "width_mm": 60.0,
                "height_mm": 40.0,
                "thickness_mm": 10.0,
            },
        },
        "views": [],
        "unresolved": [],
    }
    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="extrude",
                body_index=0,
                params={"width_mm": 60.0, "height_mm": 40.0, "depth_mm": 10.0},
            ),
            Feature3D(
                kind="extrude",
                body_index=1,
                params={
                    "width_mm": 30.0,
                    "height_mm": 20.0,
                    "depth_mm": 10.0,
                    "placement": {
                        "position_mm": [0.0, 0.0, 10.0],
                        "axis": [0.0, 0.0, 1.0],
                        "angle_deg": 0.0,
                    },
                },
            ),
        ],
        score=0.9,
        label="two-body-assembly",
    )
    views_reading = {
        "regions": [
            {"role": "view", "name": "Главный вид", "box": [10, 10, 200, 200]},
            {"role": "section", "name": "Разрез А-А", "box": [220, 10, 420, 200]},
        ]
    }
    graph = spec_feature_tree_as_graph(
        spec,
        candidate,
        graph_id="test:assembly-views",
        views_reading=views_reading,
    )
    node_types = {n.id: n.type for n in graph.nodes}
    edge_types = {e.type for e in graph.edges}
    assert node_types.get("view:views:1") == "View"
    assert node_types.get("region:views:1") == "SourceRegion"
    assert node_types.get("component:body:0") == "Component"
    assert node_types.get("component:body:1") == "Component"
    assert {"represented_by", "same_object_across_views", "part_of", "mates_with"}.issubset(
        edge_types
    )
    recompiled = feature_tree_from_graph(graph, target_id="preview")
    assert len(recompiled.features) == 2
    assert [f.body_index for f in recompiled.features] == [0, 1]


def test_candidate_feature_dimensions_populates_envelope_and_mass() -> None:
    drawing = {
        "views": [
            {
                "kind": "front",
                "bounds_mm": {"u_min": 0.0, "u_max": 80.0, "v_min": 0.0, "v_max": 50.0},
            },
            {
                "kind": "top",
                "bounds_mm": {"u_min": 0.0, "u_max": 80.0, "v_min": 0.0, "v_max": 30.0},
            },
        ],
        "dimensions": [],
    }
    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="extrude", params={"width_mm": 80.0, "height_mm": 50.0, "depth_mm": 30.0}
            ),
            Feature3D(kind="hole", params={"diameter_mm": 10.0, "through": True}),
            Feature3D(kind="chamfer", params={"size_mm": 2.0, "edge_key": "edge-1234567890abcdef"}),
        ],
        score=0.9,
        label="test-part",
    )
    spec = {"title_block": {"name": "Корпус", "material": "Сталь 45"}}
    report = {"volume_mm3": 120_000.0}
    plan = SheetPlan(
        part_class="plate",
        sheet_format="A4",
        landscape=True,
        ratio=1.0,
        scale_label="1:1",
        views=[{"kind": "front"}, {"kind": "top"}],
        view_reasons={},
        layout_w_mm=297.0,
        layout_h_mm=210.0,
        geometry_only=False,
    )
    _candidate_feature_dimensions(drawing, candidate, spec, report, plan)
    dim_values = {d["value_mm"] for d in drawing["dimensions"]}
    assert {80.0, 50.0, 30.0, 10.0}.issubset(dim_values)
    assert spec["title_block"].get("mass") == "0.942 кг"
    assert any("2×45°" in a["text"] for a in spec.get("annotations") or [])
