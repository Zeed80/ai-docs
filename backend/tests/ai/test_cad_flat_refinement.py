"""Unit tests for flat 2D CAD refinement (batch VLM text + orthogonal centerline geometry)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import cv2
import numpy as np

from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster
from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
from app.ai.cad_ir.schema import CadIR, Point, Segment, SourceInfo, SourceRegion, TextEntity


def _encode_png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def test_flat_text_refine_uses_valid_airequest_and_batch_contact_sheet(monkeypatch):
    img = np.full((300, 500, 3), 255, dtype=np.uint8)
    cv2.putText(img, "VALVE 1", (40, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2)
    cv2.putText(img, "PIPE DN50", (40, 180), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2)

    ir = CadIR(
        source=SourceInfo(image_width=500, image_height=300, kind="scan"),
        entities=[
            TextEntity(
                text="VALVE I",
                position=Point(x=40.0, y=80.0),
                height=28.0,
                source_region=SourceRegion(x0=35.0, y0=50.0, x1=190.0, y1=90.0),
            ),
            TextEntity(
                text="PIPE DNSO",
                position=Point(x=40.0, y=180.0),
                height=28.0,
                source_region=SourceRegion(x0=35.0, y0=150.0, x1=230.0, y1=190.0),
            ),
        ],
    )

    seen_requests = []

    async def _fake_run(req):
        seen_requests.append(req)
        return SimpleNamespace(
            text='{"items": [{"n": 1, "text": "Клапан 1"}, {"n": 2, "text": "Труба DN50"}]}'
        )

    monkeypatch.setattr("app.ai.router.ai_router.run", _fake_run)

    updated = asyncio.run(refine_flat_texts_with_vlm(ir, _encode_png(img)))
    assert updated == 2
    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert req.thinking is False
    assert req.max_output_tokens >= 900
    assert (req.inference_params or {}).get("temperature") == 0.0
    texts = {e.text for e in ir.entities if isinstance(e, TextEntity)}
    assert texts == {"Клапан 1", "Труба DN50"}


def test_flat_geometry_refine_preserves_orthogonality_and_avoids_double_lines(monkeypatch):
    # Clean white sheet with one horizontal line at y=100 (thickness 4px) and one
    # uncovered vertical line at x=250 (thickness 4px).
    img = np.full((300, 400), 255, dtype=np.uint8)
    cv2.line(img, (40, 100), (340, 100), 0, 4)
    cv2.line(img, (250, 140), (250, 260), 0, 4)

    # Shifted horizontal segment at y=102.0 (off by 2 px)
    seg_h = Segment(p1=Point(x=40.0, y=102.0), p2=Point(x=340.0, y=102.0))
    ir = CadIR(
        source=SourceInfo(image_width=400, image_height=300, kind="scan"),
        entities=[seg_h],
    )

    # Disable remote technical-vectorizer so fallback skeleton CvRecognizer runs locally.
    monkeypatch.setattr(
        "app.ai.cad_recognize.technical_vectorizer.TechnicalVectorizerRecognizer.recognize",
        lambda self, _ink, exclusion_boxes=None: None,
    )

    report = refine_geometry_against_raster(ir, _encode_png(img))
    assert report.vertices_snapped >= 2
    # Horizontal line must remain strictly horizontal (p1.y == p2.y == ~100.0)
    assert seg_h.p1.y == seg_h.p2.y
    assert abs(seg_h.p1.y - 100.0) <= 0.6

    # Uncovered vertical line at x=250 must be recovered as a SINGLE centerline,
    # not two parallel double-edge LSD lines.
    added_verts = [
        e
        for e in ir.entities[1:]
        if isinstance(e, Segment) and abs(e.p1.x - e.p2.x) <= 3.0 and abs(e.p1.x - 250.0) <= 3.0
    ]
    assert len(added_verts) == 1
