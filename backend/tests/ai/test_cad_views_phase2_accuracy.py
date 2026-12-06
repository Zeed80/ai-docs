"""Phase 2 accuracy regression tests for cad_views (3D spatial callouts, stations, reprojection)."""

from __future__ import annotations

from types import SimpleNamespace

import cv2
import numpy as np

from app.ai.cad_recognize.spec_vectorize import EngineeringDrawingSpec
from app.ai.cad_views.detail_views import extract_fillets_and_grooves
from app.ai.cad_views.dimension_lines import stations_from_spans
from app.ai.cad_views.nominals import chamfer_ends
from app.ai.cad_views.pipeline import ViewsResult
from app.ai.cad_views.reprojection import evaluate_reprojection
from app.ai.cad_views.revolve_profile import HalfProfile, trim_silhouette_end_leaders
from app.ai.cad_views.to_spec import views_to_spec


def test_trim_silhouette_end_leaders_removes_false_right_tail():
    """External leader beyond the true right vertical end face must be trimmed cleanly."""
    h, w = 240, 420
    axis = 120
    line = 4.0
    thick = np.zeros((h, w), dtype=np.uint8)
    # Draw true shaft body from x=40..360 with radius 44 px (top=76, bot=164)
    cv2.rectangle(thick, (40, axis - 44), (360, axis + 44), 255, 5)
    # Outer profile mistakenly extended to x=382 at radius 22 px due to an external leader
    profile = HalfProfile(
        axis_y=float(axis),
        line_px=line,
        x0=40,
        x1=382,
        outer=[
            (40.0, 44.0),
            (360.0, 44.0),
            (368.0, 22.0),
            (382.0, 22.0),
        ],
    )
    trimmed = trim_silhouette_end_leaders(profile, thick, line)
    assert trimmed.x0 == 40
    assert trimmed.x1 == 360
    assert abs(trimmed.outer[-1][1] - 44.0) < 1e-3


def test_stations_from_spans_snaps_undercut_shoulders_and_right_datum():
    """Witness lines near undercut-split shoulders resolve exact bidirectional stations."""
    # Simulated z4-r4 stations (1 px = 0.5 mm -> 370 px = 185 mm) with undercut double vertices
    # True stations (mm): 0, 15, 34, 65, 95, 115, 133, 185 -> px: 0, 30, 68, 130, 190, 230, 266, 370
    stations = [0.0, 26.0, 30.0, 64.0, 68.0, 130.0, 190.0, 226.0, 230.0, 266.0, 370.0]
    primary = [0.0, 30.0, 68.0, 130.0, 190.0, 230.0, 266.0, 370.0]
    matched = [
        (0.0, 370.0, 185.0),  # overall
        (0.0, 31.0, 15.0),  # left chain
        (0.0, 69.0, 34.0),
        (265.0, 370.0, 52.0),  # right datum chain: 185 - 52 = 133
        (229.0, 370.0, 70.0),  # 185 - 70 = 115
        (131.0, 370.0, 120.0),  # 185 - 120 = 65
        (130.0, 190.0, 30.0),  # 65 + 30 = 95
    ]
    solved = stations_from_spans(
        stations,
        matched,
        tolerance=6.0,
        interpolate=False,
        primary_stations=primary,
        priority_spans=matched,
    )
    assert solved[0.0] == 0.0
    assert solved[30.0] == 15.0
    assert solved[68.0] == 34.0
    assert solved[130.0] == 65.0
    assert solved[190.0] == 95.0
    assert solved[230.0] == 115.0
    assert solved[266.0] == 133.0
    assert solved[370.0] == 185.0


def test_spatial_end_chamfer_map_applies_strict_sides():
    """Spatial end_chamfer_map must apply each chamfer strictly to its detected end."""
    outer = [
        {"r": 9.0, "z": 0.0},
        {"r": 9.0, "z": 15.0},
        {"r": 11.0, "z": 15.0},
        {"r": 11.0, "z": 185.0},
    ]
    # Only right chamfer detected spatially -> must NOT touch left_end even if left has thread
    out_r, applied_r, _note = chamfer_ends(outer, [3.0], [18.0], end_chamfer_map={"right": 3.0})
    assert len(applied_r) == 1
    assert applied_r[0]["location"] == "right_end"
    assert applied_r[0]["size_mm"] == 3.0
    assert out_r[0] == {"r": 9.0, "z": 0.0}
    assert out_r[-1] == {"r": 8.0, "z": 185.0}

    # Both ends detected spatially
    out_both, applied_both, _note2 = chamfer_ends(
        outer, [1.6, 3.0], [18.0], end_chamfer_map={"left": 1.6, "right": 3.0}
    )
    locs = {c["location"]: c["size_mm"] for c in applied_both}
    assert locs == {"left_end": 1.6, "right_end": 3.0}
    assert out_both[0] == {"r": 7.4, "z": 0.0}
    assert out_both[-1] == {"r": 8.0, "z": 185.0}


def test_detail_view_fillets_exported_to_spec():
    """Fillets read from detail views export cleanly into EngineeringDrawingSpec."""
    reading = SimpleNamespace(
        regions=[
            SimpleNamespace(n=1, role="view"),
            SimpleNamespace(n=2, role="detail"),
        ]
    )
    meta = extract_fillets_and_grooves(["Ø22", "185"], {2: ["R0,8", "R1", "Ø15,7"]}, reading)
    radii = [f["radius_mm"] for f in meta["fillets"]]
    assert radii == [0.8, 1.0]

    res = ViewsResult(
        ok=True,
        profile={
            "outer": [
                {"r": 9.0, "z": 0.0},
                {"r": 9.0, "z": 30.0},
                {"r": 14.0, "z": 30.0},
                {"r": 14.0, "z": 100.0},
            ],
            "bore": [],
            "fillets": meta["fillets"],
        },
        features=[],
    )
    spec = views_to_spec(res, ["M18×1,5-6g", "R0,8", "R1"], source_box=(10, 10, 400, 200))
    assert spec is not None
    validated = EngineeringDrawingSpec.model_validate(spec)
    assert [f.radius_mm for f in validated.main_view.fillets] == [0.8, 1.0]


def test_prismatic_reprojection_returns_metrics_and_boxes():
    """Prismatic reprojection evaluates against sheet lines instead of returning skipped."""
    gray = np.full((300, 400), 255, dtype=np.uint8)
    # Draw thick black rectangle (100x60 mm at 2 px/mm -> 200x120 px)
    cv2.rectangle(gray, (80, 90), (280, 210), 0, 5)
    res = ViewsResult(
        ok=True,
        profile={
            "kind": "prismatic",
            "bounds_mm": [100.0, 40.0, 60.0],
            "source_box": [60, 70, 300, 230],
        },
        scales={"mm_per_px": 0.5},
        candidate={"candidate": {"features": []}},
    )
    rp = evaluate_reprojection(gray, res, render_overlay=False)
    assert rp["status"] in ("passed", "mismatch")
    assert rp["body_supported"] >= 0.85
    assert rp["sheet_explained"] >= 0.80
    assert isinstance(rp["red_boxes"], list)
    assert isinstance(rp["orange_boxes"], list)


def test_extrude_reprojection_supports_xy_scales_and_arc_flange():
    """Extrude reprojection reads x_mm_per_px/y_mm_per_px and draws circular arc sketches."""
    gray = np.full((320, 320), 255, dtype=np.uint8)
    # Draw thin centerlines (2px) and thick flange contour Ø120 mm + Ø32 hole (7px) at 2 px/mm
    cv2.line(gray, (20, 160), (300, 160), 0, 2)
    cv2.line(gray, (160, 20), (160, 300), 0, 2)
    cv2.circle(gray, (160, 160), 120, 0, 7)
    cv2.circle(gray, (160, 160), 32, 0, 7)
    res = ViewsResult(
        ok=True,
        profile={
            "kind": "extrude",
            "sketch": [
                {"kind": "arc", "to": [120.0, 0.0], "center": [60.0, 0.0], "clockwise": False},
                {"kind": "arc", "to": [0.0, 0.0], "center": [60.0, 0.0], "clockwise": False},
            ],
            "thickness_mm": 20.0,
            "source_box": [30, 30, 290, 290],
        },
        features=[
            {
                "kind": "hole",
                "params": {"center_x_mm": 60.0, "center_y_mm": 0.0, "diameter_mm": 32.0},
            }
        ],
        scales={"x_mm_per_px": 0.5, "y_mm_per_px": 0.5},
    )
    rp = evaluate_reprojection(gray, res, render_overlay=False)
    assert rp["status"] == "passed"
    assert rp["ok"] is True
    assert rp["body_supported"] >= 0.85
    assert rp["sheet_explained"] >= 0.80


def test_json_sanitize_handles_numpy_scalars():
    import json

    import numpy as np

    from app.tasks.cad_trace import _json_sanitize

    payload = {
        "ok": np.bool_(True),
        "flipped": np.bool_(False),
        "score": np.float64(0.95),
        "count": np.int64(4),
        "arr": np.array([1.0, 2.0]),
        "nested": [{"flag": np.bool_(True), "pair": (np.int32(3), np.float32(1.5))}],
    }
    clean = _json_sanitize(payload)
    encoded = json.dumps(clean)
    decoded = json.loads(encoded)
    assert decoded["ok"] is True
    assert decoded["flipped"] is False
    assert decoded["score"] == 0.95
    assert decoded["count"] == 4
    assert decoded["arr"] == [1.0, 2.0]
    assert decoded["nested"] == [{"flag": True, "pair": [3, 1.5]}]
