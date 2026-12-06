"""Accuracy regression tests for 3D views digitization on real shaft drawing z4-r4."""

from __future__ import annotations

from pathlib import Path

import cv2
import pytest

from app.ai.cad_views.nominals import chamfer_ends, nominal_revolve
from app.ai.cad_views.pipeline import ViewsResult, _unbreak_shaft
from app.ai.cad_views.to_spec import views_to_spec


def test_views_to_spec_formats_spaced_thread_designation_and_chamfers():
    """Spaced OCR thread strings like 'M 24×1,5-6g' must never collapse to 'M'."""
    result = ViewsResult(
        ok=True,
        profile={
            "outer": [
                {"z": 0.0, "r": 9.0},
                {"z": 15.0, "r": 9.0},
                {"z": 15.0, "r": 12.5},
                {"z": 34.0, "r": 12.5},
                {"z": 34.0, "r": 17.5},
                {"z": 65.0, "r": 17.5},
                {"z": 65.0, "r": 15.0},
                {"z": 95.0, "r": 15.0},
                {"z": 95.0, "r": 12.5},
                {"z": 115.0, "r": 12.5},
                {"z": 115.0, "r": 12.0},
                {"z": 133.0, "r": 12.0},
                {"z": 133.0, "r": 11.0},
                {"z": 185.0, "r": 11.0},
            ],
            "bore": [],
            "role": "view",
            "chamfers": [
                {"location": "left_end", "size_mm": 1.6, "angle_deg": 45.0},
                {"location": "right_end", "size_mm": 3.0, "angle_deg": 45.0},
            ],
        },
        features=[],
    )
    spec = views_to_spec(
        result,
        ["M 18×1,5-6g", "M 24×1,5-6g", "Ø25", "Ø35", "Ø30", "Ø22"],
        source_box=(232, 442, 3231, 1086),
    )
    assert spec is not None
    outer = spec["main_view"]["outer"]
    threads = [s["thread"] for s in outer if s.get("thread")]
    assert len(threads) == 2
    designations = {t["designation"] for t in threads}
    assert "M" not in designations
    assert any(d.startswith("M18x1.5") for d in designations)
    assert any(d.startswith("M24x1.5") for d in designations)
    chamfers = spec["main_view"].get("chamfers") or []
    assert len(chamfers) == 2
    assert {(c["location"], c["size_mm"]) for c in chamfers} == {
        ("left_end", 1.6),
        ("right_end", 3.0),
    }


def test_nominal_revolve_snaps_intermediate_threads_grooves_and_both_chamfers():
    """Verify M18 & M24 threads, undercut grooves (Ø15.7), and both end chamfers."""
    raw_outer = [
        {"z": 0.0, "r": 8.1},  # undersized M18 end thread
        {"z": 12.8, "r": 8.1},
        {"z": 13.0, "r": 7.6},  # undercut В (Ø15.7)
        {"z": 14.8, "r": 7.6},
        {"z": 15.0, "r": 12.5},  # Ø25
        {"z": 34.0, "r": 12.5},
        {"z": 34.0, "r": 17.5},  # Ø35
        {"z": 65.0, "r": 17.5},
        {"z": 65.0, "r": 15.0},  # Ø30
        {"z": 95.0, "r": 15.0},
        {"z": 95.0, "r": 12.5},  # Ø25
        {"z": 115.0, "r": 12.5},
        {"z": 115.0, "r": 11.4},  # undersized intermediate M24 thread
        {"z": 133.0, "r": 11.4},
        {"z": 133.0, "r": 11.0},  # Ø22
        {"z": 185.0, "r": 11.0},
    ]
    outer, _bore, _changed = nominal_revolve(
        raw_outer,
        [],
        [15.0, 34.0, 52.0, 70.0, 90.0, 120.0, 185.0, 3.0],
        [25.0, 35.0, 30.0, 22.0, 15.7, 24.5, 29.5, 21.7],
        [],
        tolerance=1.5,
        threads=[18.0, 24.0],
    )
    radii = {round(p["r"] * 2.0, 1) for p in outer}
    assert 18.0 in radii
    assert 24.0 in radii
    assert 15.7 in radii
    assert 35.0 in radii
    assert 22.0 in radii

    chamfered, applied, note = chamfer_ends(outer, [1.6, 3.0], [18.0, 24.0])
    assert note is not None
    assert len(applied) == 2
    assert {(c["location"], c["size_mm"]) for c in applied} == {
        ("left_end", 1.6),
        ("right_end", 3.0),
    }
    assert chamfered[0]["r"] == pytest.approx(9.0 - 1.6, abs=1e-3)
    assert chamfered[-1]["r"] == pytest.approx(11.0 - 3.0, abs=1e-3)


def test_unbreak_shaft_does_not_falsely_trigger_on_continuous_out_of_scale_z4_r4():
    """On an out-of-scale drawing with continuous outer contour (z4-r4),
    _unbreak_shaft must return None instead of stretching Ø35 by +48 mm."""
    z4_path = Path("cad-dataset-out/real-sheets/z4-r4.png")
    if not z4_path.exists():
        pytest.skip("z4-r4.png fixture not present on disk")
    gray = cv2.imread(str(z4_path), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    # Simulated radial-scaled outer profile (drawn ~137 mm vs overall 185 mm)
    outer = [
        {"z": 0.0, "r": 9.0},
        {"z": 12.5, "r": 9.0},
        {"z": 12.5, "r": 12.5},
        {"z": 28.0, "r": 12.5},
        {"z": 28.0, "r": 17.5},
        {"z": 54.0, "r": 17.5},
        {"z": 54.0, "r": 15.0},
        {"z": 78.0, "r": 15.0},
        {"z": 78.0, "r": 12.5},
        {"z": 95.0, "r": 12.5},
        {"z": 95.0, "r": 12.0},
        {"z": 110.0, "r": 12.0},
        {"z": 110.0, "r": 11.0},
        {"z": 137.0, "r": 11.0},
    ]
    # Non-broken spans contradict radial scale (out-of-scale sheet, not a GOST break)
    matched = [
        (0.0, 205.0, 15.0),
        (0.0, 460.0, 34.0),
        (1600.0, 2255.0, 52.0),
        (1200.0, 2255.0, 90.0),
    ]
    res = _unbreak_shaft(
        outer,
        [],
        [15.0, 34.0, 52.0, 70.0, 90.0, 120.0, 185.0],
        radial=0.06075,
        matched=matched,
    )
    assert res is None
