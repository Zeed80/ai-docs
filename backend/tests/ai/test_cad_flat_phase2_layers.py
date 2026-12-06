"""Phase 2 tests for 2D layer separation, sheet structure, topology & DXF block export."""

from __future__ import annotations

import cv2
import ezdxf
import numpy as np

from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster
from app.ai.cad_flat.layer_separation import (
    detect_raster_text_regions,
    erase_text_ink_from_raster,
    purge_vector_glyph_scribbles,
)
from app.ai.cad_flat.sheet_structure import reconstruct_sheet_structure
from app.ai.cad_ir.dxf_render import render_ir_to_dxf, verify_dxf_roundtrip
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    Point,
    Segment,
    SourceInfo,
    SourceRegion,
    TextEntity,
)


def _encode_png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def test_detect_and_erase_text_preserves_crossing_frame_lines():
    """Text ink erasure removes glyphs cleanly while keeping continuous frame borders intact."""
    img = np.full((320, 520, 3), 255, dtype=np.uint8)
    # Outer drawing frame
    cv2.rectangle(img, (20, 20), (500, 300), (0, 0, 0), 3)
    # Text inside frame
    cv2.putText(img, "VALVE DN50", (120, 150), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 2)
    png = _encode_png(img)

    detected = detect_raster_text_regions(png, [])
    assert len(detected) >= 1
    # Simulate VLM confirming the text
    for t in detected:
        t.text = "VALVE DN50"
        t.evidence = []

    erased_png = erase_text_ink_from_raster(png, detected)
    erased = cv2.imdecode(np.frombuffer(erased_png, np.uint8), cv2.IMREAD_GRAYSCALE)
    assert erased is not None
    # Text interior is now mostly white (>97% white)
    assert float((erased[120:165, 115:315] > 230).mean()) > 0.97
    # Frame border is completely preserved
    assert float((erased[19:22, 40:480] < 100).mean()) > 0.95
    assert float((erased[299:302, 40:480] < 100).mean()) > 0.95


def test_purge_vector_glyph_scribbles_keeps_long_leaders():
    """Short scribbles inside a confirmed TextEntity box are purged; long crossing lines stay."""
    ir = CadIR(
        source=SourceInfo(image_width=400, image_height=300),
        entities=[
            TextEntity(
                position=Point(x=100, y=100),
                text="Ø24",
                height=16.0,
                source_region=SourceRegion(x0=96, y0=80, x1=150, y1=106),
            ),
            # Short glyph scribble inside text box
            Segment(p1=Point(x=104, y=88), p2=Point(x=114, y=98)),
            # Long dimension leader passing through the text box
            Segment(p1=Point(x=40, y=104), p2=Point(x=240, y=104)),
        ],
    )
    purged = purge_vector_glyph_scribbles(ir)
    assert purged == 1
    segs = [e for e in ir.entities if isinstance(e, Segment)]
    assert len(segs) == 1
    assert segs[0].p1.x == 40 and segs[0].p2.x == 240


def test_reconstruct_sheet_structure_detects_frame_and_gost_title_block():
    """Outer frame & bottom-right ГОСТ 2.104 stamp (aspect ~3.36) are detected and snapped."""
    h, w = 600, 900
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    # Outer frame: (40, 20) .. (880, 580)
    cv2.rectangle(img, (40, 20), (880, 580), (0, 0, 0), 3)
    # ГОСТ 2.104 stamp in bottom-right: 370 x 110 px (aspect = 3.36) -> (510, 470) .. (880, 580)
    cv2.rectangle(img, (510, 470), (880, 580), (0, 0, 0), 3)
    png = _encode_png(img)

    ir = CadIR(
        source=SourceInfo(image_width=w, image_height=h),
        entities=[
            # Slightly drifted horizontal top stamp border (y=472 instead of 470)
            Segment(p1=Point(x=512, y=472), p2=Point(x=879, y=471)),
        ],
    )
    info = reconstruct_sheet_structure(ir, png)
    assert info["frame_detected"] is True
    assert info["title_block_detected"] is True
    assert info["snapped_grid"] == 1
    tb = (ir.sheet.title_block or {}).get("region")
    assert tb is not None
    assert abs(tb["x0"] - 510.0) <= 3.0
    assert abs(tb["y0"] - 470.0) <= 3.0


def test_refine_geometry_consolidates_dash_axis_hatches_and_dxf_blocks():
    """Full 2D refinement consolidates dash-dot axis, tags hatches, defines blocks & exports valid DXF."""
    h, w = 400, 600
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    # Draw thick contour rectangle
    cv2.rectangle(img, (60, 80), (300, 260), (0, 0, 0), 5)
    png = _encode_png(img)

    ir = CadIR(
        source=SourceInfo(image_width=w, image_height=h),
        entities=[
            # L-corner with 3px gap -> should snap closed
            Segment(p1=Point(x=60, y=80), p2=Point(x=300, y=80)),
            Segment(p1=Point(x=302, y=82), p2=Point(x=300, y=260)),
            # Dash-dot axis centerline (long-short-long-short-long)
            Segment(p1=Point(x=40, y=170), p2=Point(x=100, y=170)),
            Segment(p1=Point(x=112, y=170), p2=Point(x=120, y=170)),
            Segment(p1=Point(x=132, y=170), p2=Point(x=192, y=170)),
            Segment(p1=Point(x=204, y=170), p2=Point(x=212, y=170)),
            Segment(p1=Point(x=224, y=170), p2=Point(x=284, y=170)),
            # 5 parallel 45° thin hatch strokes
            *[
                Segment(p1=Point(x=80 + 14 * k, y=100), p2=Point(x=130 + 14 * k, y=150))
                for k in range(5)
            ],
            # 3 identical small schematic valve/node circles -> BlockDef
            Circle(center=Point(x=400, y=120), radius=6.0),
            Circle(center=Point(x=450, y=120), radius=6.0),
            Circle(center=Point(x=500, y=120), radius=6.0),
        ],
    )

    report = refine_geometry_against_raster(ir, png, max_added_segments=0, max_added_circles=0)
    assert report.dash_lines >= 1
    assert report.hatch_lines >= 4
    assert report.blocks_defined >= 1
    assert any(isinstance(e, Segment) and e.line_class == "axis" for e in ir.entities)
    assert any(isinstance(e, Segment) and e.line_class == "hatch" for e in ir.entities)

    dxf_bytes = render_ir_to_dxf(ir)
    roundtrip = verify_dxf_roundtrip(ir)
    assert roundtrip["ok"] is True
    assert roundtrip["reopens"] is True
    import io

    doc = ezdxf.read(io.StringIO(dxf_bytes.decode("utf-8")))
    assert "SYM_NODE_R6" in doc.blocks
