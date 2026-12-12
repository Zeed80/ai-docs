"""Ветка метода `views` в cad_trace: результат пайплайна → ядро → параметры прогона."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from PIL import Image


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("L", (200, 100), 255).save(buffer, format="PNG")
    return buffer.getvalue()


def test_views_method_builds_and_stores_the_body(monkeypatch):
    import app.ai.cad_views.pipeline as pipeline
    import app.services.cad_kernel as kernel
    import app.storage as storage
    from app.ai.cad_views.pipeline import ViewsResult
    from app.tasks import cad_trace

    candidate = {
        "candidate": {
            "features": [
                {
                    "kind": "revolve",
                    "params": {"profile_points": [{"r": 5, "z": 0}, {"r": 5, "z": 10}]},
                    "confidence": 0.7,
                }
            ],
            "score": 0.7,
            "label": "втулка",
        }
    }
    reading = SimpleNamespace(sheet_kind="detail", main=1, regions=[], views=lambda: [])

    async def fake_digitize(gray, router=None):
        return (
            ViewsResult(True, candidate=candidate, profile={"role": "section", "main_view": "А-А"}),
            reading,
            ["Ø10"],
        )

    async def fake_compile(cand, confirm_assumptions, metadata):
        return SimpleNamespace(
            step=b"STEP",
            iges=None,
            stl=b"STL",
            report={"volume_mm3": 785.4, "bounds_mm": {"z": 10}},
        )

    uploaded = []
    monkeypatch.setattr(pipeline, "digitize", fake_digitize)
    monkeypatch.setattr(kernel, "compile_candidate", fake_compile)
    monkeypatch.setattr(storage, "upload_file", lambda data, path, ctype: uploaded.append(path))
    events = []

    async def record(stage, status, message, details=None):
        events.append((stage, status))

    out = asyncio.run(cad_trace._run_views_method(_png(), "g1", "owner", record))

    solid = out["solid_3d"]
    assert solid["built"] and solid["method"] == "views"
    assert set(solid["paths"]) == {"step", "stl"} and len(uploaded) == 2
    assert out["views_reading"]["labels"] == ["Ø10"]
    assert ("kernel.compile", "completed") in events


def test_views_method_reports_why_no_body():
    from app.ai.cad_views.pipeline import ViewsResult

    result = ViewsResult(False, "главное изображение не симметрично оси — не тело вращения")
    assert not result.ok and "не тело вращения" in result.reason


def test_propose_regions_does_not_collapse_wide_shaft_with_sections_and_tilted_frame() -> None:
    """Wide horizontal main shaft view must not snowball with narrow sections/title block,
    and slightly tilted / 3-sided sheet borders must still be stripped."""
    import cv2
    import numpy as np

    from app.ai.cad_views.sheet_reading import parse_reading, propose_regions

    h, w = 1000, 1400
    gray = np.full((h, w), 255, dtype=np.uint8)
    # 3-sided slightly tilted sheet border (missing bottom edge, 2 px vertical drift)
    cv2.line(gray, (30, 25), (1370, 27), 0, 3)
    cv2.line(gray, (30, 25), (32, 970), 0, 3)
    cv2.line(gray, (1370, 27), (1368, 970), 0, 3)
    # Wide stepped main horizontal shaft view in upper-middle area (steps + shoulders)
    cv2.rectangle(gray, (120, 260), (420, 400), 0, 4)
    cv2.rectangle(gray, (420, 210), (860, 450), 0, 4)
    cv2.rectangle(gray, (860, 250), (1240, 410), 0, 4)
    # Narrow cross-section below left
    cv2.rectangle(gray, (180, 560), (360, 820), 0, 4)
    # Narrow detail view below center
    cv2.rectangle(gray, (480, 560), (680, 820), 0, 4)
    # Title block in bottom-right
    cv2.rectangle(gray, (840, 700), (1340, 940), 0, 4)
    cv2.line(gray, (840, 780), (1340, 780), 0, 4)
    cv2.line(gray, (1040, 700), (1040, 940), 0, 4)

    boxes = propose_regions(gray)
    assert len(boxes) >= 3, f"Expected separate views, got {boxes}"
    for x0, y0, x1, y1 in boxes:
        assert (x1 - x0) * (y1 - y0) < 0.70 * w * h, f"Collapsed full-sheet box: {(x0, y0, x1, y1)}"

    # Fallback in parse_reading when VLM marks all regions as "other"
    reading = parse_reading(
        {
            "sheet_kind": "detail",
            "main": None,
            "regions": [{"n": i + 1, "role": "other"} for i in range(len(boxes))],
        },
        boxes,
    )
    assert reading.views(), "Fallback should promote largest non-stamp region to role='view'"
    assert reading.main is not None
