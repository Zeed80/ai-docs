"""Unit tests for Engineer-Constructor 2D CAD digitization upgrades."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from app.ai.cad_flat.geometric_coordinator import coordinate_engineering_geometry
from app.ai.cad_flat.geometry_refine import _draw_existing_geometry_mask
from app.ai.cad_flat.pipeline import _clean_sheet_for_svg
from app.ai.cad_flat.svg_to_ir import svg_to_cad_ir
from app.ai.cad_ir.png_render import render_ir_to_png
from app.ai.cad_ir.schema import (
    CadIR,
    DimensionEntity,
    HatchRegion,
    Point,
    Segment,
    SourceInfo,
    TextEntity,
)
from app.ai.cad_ir.svg_render import render_ir_to_svg


def _png_bytes(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def test_clean_sheet_strips_checkerboard_and_preserves_ink():
    # Build a 256x256 synthetic checkerboard (204 gray vs 255 white, 8x8 tiles)
    # with a black horizontal pipe line across the middle.
    img = np.full((256, 256, 3), 255, dtype=np.uint8)
    for y in range(0, 256, 8):
        for x in range(0, 256, 8):
            if ((x // 8) + (y // 8)) % 2 == 1:
                img[y : y + 8, x : x + 8] = (204, 204, 204)
    cv2.line(img, (20, 128), (236, 128), (0, 0, 0), 3)

    cleaned = _clean_sheet_for_svg(img)
    out = cv2.imdecode(np.frombuffer(cleaned, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert out is not None
    # Background checkerboard should be flattened to pure white (>245)
    assert float((out[:100, :] >= 245).mean()) > 0.98
    # The black pipe at y=128 must survive intact
    assert float((out[127:130, 30:220] < 100).mean()) > 0.85


def test_svg_marker_preservation_and_dimension_promotion():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 400" width="600" height="400">
      <defs>
        <marker id="dimension-arrow" markerWidth="7" markerHeight="4"><path d="M0 0 7 2 0 4Z"/></marker>
        <marker id="section-arrow" markerWidth="15" markerHeight="7"><path d="M0 0 15 3 0 7Z"/></marker>
      </defs>
      <g id="dimension-extension-lines" stroke="#000" stroke-width="1">
        <line x1="100" y1="200" x2="100" y2="90"/>
        <line x1="400" y1="200" x2="400" y2="85"/>
      </g>
      <g id="longitudinal-dimensions" stroke="#000" marker-start="url(#dimension-arrow)" marker-end="url(#dimension-arrow)" stroke-width="1">
        <line x1="101" y1="100" x2="399" y2="100"/>
      </g>
      <g id="section-direction-indicators" stroke="#000" marker-end="url(#section-arrow)" stroke-width="1">
        <line x1="250" y1="50" x2="290" y2="50"/>
      </g>
      <g id="main-dimension-labels" fill="#000" font-size="14" text-anchor="middle">
        <text x="250" y="96">185</text>
      </g>
    </svg>"""
    ir = svg_to_cad_ir(svg, image_width=600, image_height=400)
    blank = _png_bytes(np.full((400, 600, 3), 255, dtype=np.uint8))

    rep = coordinate_engineering_geometry(ir, blank, sheet_class="mechanical_detail")
    assert rep.dimensions_promoted == 1
    assert rep.extension_lines_trimmed == 2
    assert rep.arrows_emitted == 1  # section arrow triangle emitted

    dims = [e for e in ir.entities if isinstance(e, DimensionEntity)]
    assert len(dims) == 1
    assert dims[0].text == "185"
    assert dims[0].value_mm == 185.0
    assert dims[0].p1.x == 100.0
    assert dims[0].p2.x == 400.0
    # Extension lines trimmed to exact ГОСТ +3.5px overhang above y_dim=100 -> y=96.5
    exts = [e for e in ir.entities if isinstance(e, Segment) and abs(e.p1.x - e.p2.x) < 1.0]
    assert all(min(e.p1.y, e.p2.y) == 96.5 for e in exts)


def test_coaxial_shaft_symmetry_and_shoulder_coordination():
    # Horizontal axis at y=200; slightly asymmetric shaft steps (top dy=42, bot dy=38)
    # and a vertical shoulder that overshoots by 5px.
    ir = CadIR(
        source=SourceInfo(image_width=600, image_height=400),
        entities=[
            Segment(
                p1=Point(x=40, y=200), p2=Point(x=560, y=200), line_class="axis", width_class="thin"
            ),
            Segment(
                p1=Point(x=100, y=158),
                p2=Point(x=300, y=158),
                line_class="contour",
                width_class="main",
            ),
            Segment(
                p1=Point(x=100, y=238),
                p2=Point(x=300, y=238),
                line_class="contour",
                width_class="main",
            ),
            Segment(
                p1=Point(x=101, y=153),
                p2=Point(x=101, y=245),
                line_class="contour",
                width_class="main",
            ),
        ],
    )
    blank = _png_bytes(np.full((400, 600, 3), 255, dtype=np.uint8))
    rep = coordinate_engineering_geometry(ir, blank, sheet_class="mechanical_detail")
    assert rep.symmetric_steps == 1
    assert rep.shoulders_coordinated == 1

    contours = [e for e in ir.entities if isinstance(e, Segment) and e.line_class == "contour"]
    h_ys = sorted({e.p1.y for e in contours if abs(e.p1.y - e.p2.y) < 1.0})
    assert h_ys == [160.0, 240.0]  # symmetric R=40 around y=200
    v_seg = next(e for e in contours if abs(e.p1.x - e.p2.x) < 1.0)
    assert v_seg.p1.x == 100.0
    assert (v_seg.p1.y, v_seg.p2.y) == (160.0, 240.0)


def test_hatch_region_masked_in_existing_geometry_mask():
    ir = CadIR(
        source=SourceInfo(image_width=200, image_height=200),
        entities=[
            HatchRegion(
                boundary=[
                    Point(x=40, y=40),
                    Point(x=140, y=40),
                    Point(x=140, y=140),
                    Point(x=40, y=140),
                ],
                holes=[
                    [Point(x=70, y=70), Point(x=110, y=70), Point(x=110, y=110), Point(x=70, y=110)]
                ],
            )
        ],
    )
    mask = _draw_existing_geometry_mask(ir, 200, 200, thickness=5)
    assert bool(mask[55, 55]) is True  # inside hatched material -> covered (no double hatch!)
    assert bool(mask[90, 90]) is False  # inside unhatched hole -> not covered


def test_collinear_pipe_gap_bridging_with_ink_support():
    img = np.full((200, 400, 3), 255, dtype=np.uint8)
    cv2.line(img, (40, 100), (320, 100), (0, 0, 0), 2)
    ir = CadIR(
        source=SourceInfo(image_width=400, image_height=200),
        entities=[
            Segment(
                p1=Point(x=40, y=100),
                p2=Point(x=170, y=100),
                line_class="contour",
                width_class="main",
            ),
            Segment(
                p1=Point(x=180, y=101),
                p2=Point(x=320, y=101),
                line_class="contour",
                width_class="main",
            ),
        ],
    )
    rep = coordinate_engineering_geometry(ir, _png_bytes(img), sheet_class="piping_scheme")
    assert rep.collinear_pipes_bridged == 1
    segs = [e for e in ir.entities if isinstance(e, Segment)]
    assert len(segs) == 1
    assert segs[0].p1.x == 40.0 and segs[0].p2.x == 320.0


def test_png_and_svg_render_dimensions_arrows_hatch_and_preserve_default_draw_text_false():
    ir = CadIR(
        source=SourceInfo(image_width=400, image_height=300),
        entities=[
            TextEntity(position=Point(x=60, y=60), text="Вал", height=20),
            DimensionEntity(
                p1=Point(x=50, y=100), p2=Point(x=50, y=240), text="Ø35", kind="diameter"
            ),
            HatchRegion(
                boundary=[
                    Point(x=200, y=100),
                    Point(x=280, y=100),
                    Point(x=280, y=180),
                    Point(x=200, y=180),
                ]
            ),
        ],
    )
    # Default draw_text=False keeps TextEntity unrendered (required by corpus/verifier tests)
    ir_text_only = CadIR(
        source=SourceInfo(image_width=200, image_height=100),
        entities=[TextEntity(position=Point(x=40, y=60), text="M20", height=24)],
    )
    png_no_text = cv2.imdecode(
        np.frombuffer(render_ir_to_png(ir_text_only), dtype=np.uint8), cv2.IMREAD_GRAYSCALE
    )
    assert int((png_no_text < 128).sum()) == 0

    # draw_text=True renders TextEntity + DimensionEntity arrowheads + rotated vertical label
    png_with_text = cv2.imdecode(
        np.frombuffer(render_ir_to_png(ir, draw_text=True), dtype=np.uint8), cv2.IMREAD_GRAYSCALE
    )
    assert int((png_with_text < 128).sum()) > 100

    # SVG includes ГОСТ 45° hatch pattern and rotated vertical dimension label
    svg = render_ir_to_svg(ir).decode("utf-8")
    assert 'id="gost-hatch-45"' in svg
    assert 'fill="url(#gost-hatch-45)"' in svg
    assert "rotate(-90 " in svg


def test_clean_sheet_strips_jpeg_ringed_checkerboard_corners():
    # Simulate JPEG-ringed checkerboard corners down to gray=152 alongside black pipe (gray=10).
    img = np.full((256, 256, 3), 255, dtype=np.uint8)
    for y in range(0, 256, 8):
        for x in range(0, 256, 8):
            if ((x // 8) + (y // 8)) % 2 == 1:
                img[y : y + 8, x : x + 8] = (188, 188, 188)
                img[y, x] = (152, 152, 152)
    cv2.line(img, (20, 128), (236, 128), (10, 10, 10), 3)

    cleaned = _clean_sheet_for_svg(img)
    out = cv2.imdecode(np.frombuffer(cleaned, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert out is not None
    assert int((out[:100, :] < 205).sum()) == 0
    assert float((out[127:130, 30:220] < 100).mean()) > 0.85


def test_detect_raster_text_rejects_oversized_swallowing_box_and_caps_height():
    from app.ai.cad_flat.layer_separation import detect_raster_text_regions

    img = np.full((200, 300, 3), 255, dtype=np.uint8)
    cv2.putText(img, "Ra 3.2", (80, 100), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)
    png = _png_bytes(img)
    existing = [TextEntity(position=Point(x=80, y=100), text="Ra 3,2", height=12)]
    cands = detect_raster_text_regions(png, existing)
    assert cands == []


def test_merge_split_text_lines_respects_vertical_table_borders():
    from app.ai.cad_flat.text_refine import merge_split_text_lines

    ir = CadIR(
        source=SourceInfo(image_width=500, image_height=200),
        entities=[
            Segment(p1=Point(x=140, y=50), p2=Point(x=140, y=150), line_class="thin"),
            TextEntity(position=Point(x=80, y=100), text="Разраб.", height=11),
            TextEntity(position=Point(x=150, y=100), text="Горохин", height=11),
        ],
    )
    merges = merge_split_text_lines(ir)
    assert merges == 0


@pytest.mark.asyncio
async def test_p1_audit_schema_strict_and_problem_zones_mapping(monkeypatch):
    """P1.5: 2D audit schema is strict (no defaults) and maps normalized problem_zones to px."""
    from types import SimpleNamespace

    from app.ai import router as ai_router_mod
    from app.ai.cad_flat import engineer_constructor as ec

    def _check_strict(node: dict) -> None:
        assert "default" not in node
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            assert set(node["properties"].keys()) == set(node["required"])
            for v in node["properties"].values():
                _check_strict(v)
        elif node.get("type") == "array" and isinstance(node.get("items"), dict):
            _check_strict(node["items"])

    _check_strict(ec._AUDIT_SCHEMA)

    async def _fake_run(_req):
        return SimpleNamespace(
            text=(
                '{"quality_score": 5, "geometry_coherent": false, "labels_complete": false, '
                '"summary_ru": "Пропущена зона размеров", '
                '"problem_zones": [{"bbox": [100, 200, 500, 600], "issue": "нет размеров"}]}'
            )
        )

    monkeypatch.setattr(ai_router_mod.ai_router, "run", _fake_run)
    src_png = _png_bytes(np.full((400, 800, 3), 255, dtype=np.uint8))
    ren_png = _png_bytes(np.full((400, 800, 3), 255, dtype=np.uint8))

    out = await ec.audit_redrawn_sheet(src_png, ren_png, ec.SheetBlueprint(title="Тест"))
    assert out["quality_score"] == 5
    assert len(out["problem_zones"]) == 1
    assert out["problem_zones"][0]["bbox_px"] == [80, 80, 400, 240]
    assert out["problem_zones"][0]["issue"] == "нет размеров"


@pytest.mark.asyncio
async def test_p1_audit_driven_recovery_triggers_once_when_score_low(monkeypatch):
    """P1.5: quality_score <= 6 triggers targeted recovery once; score > 6 skips it."""
    from app.ai.cad_flat import engineer_constructor as ec

    ir = CadIR(source=SourceInfo(image_width=400, image_height=300), entities=[])
    png = _png_bytes(np.full((300, 400, 3), 255, dtype=np.uint8))
    bp = ec.SheetBlueprint(sheet_class="mechanical_detail")

    called_with: list[dict] = []

    async def _fake_recover(_ir, _png, _bp, *, max_zones=4, target_zones=None):
        called_with.append({"max_zones": max_zones, "target_zones": target_zones})
        return {"zones_recovered": 1, "zone_entities_added": 0, "zone_texts_added": 2}

    monkeypatch.setattr(ec, "recover_missed_zones_and_labels", _fake_recover)

    # High score -> skipped
    r_high = await ec.run_audit_driven_recovery_if_needed(
        ir, png, bp, {"quality_score": 8, "problem_zones": [{"bbox_px": [10, 10, 100, 100]}]}
    )
    assert r_high["triggered"] is False
    assert called_with == []

    # Low score -> triggered once with problem_zones
    r_low = await ec.run_audit_driven_recovery_if_needed(
        ir, png, bp, {"quality_score": 6, "problem_zones": [{"bbox_px": [10, 10, 100, 100]}]}
    )
    assert r_low["triggered"] is True
    assert r_low["used_problem_zones"] is True
    assert r_low["zones_recovered"] == 1
    assert len(called_with) == 1
    assert called_with[0]["target_zones"] == [{"bbox_px": [10, 10, 100, 100]}]


@pytest.mark.asyncio
async def test_p1_recover_missed_zones_accepts_explicit_target_zones():
    """Regression guard: target_zones path must initialize `covered` mask without UnboundLocalError."""
    from app.ai.cad_flat import engineer_constructor as ec

    img = np.full((240, 320, 3), 255, dtype=np.uint8)
    cv2.rectangle(img, (40, 40), (140, 120), (0, 0, 0), 2)
    ir = CadIR(source=SourceInfo(image_width=320, image_height=240), entities=[])
    bp = ec.SheetBlueprint(sheet_class="mechanical_detail")

    stats = await ec.recover_missed_zones_and_labels(
        ir,
        _png_bytes(img),
        bp,
        target_zones=[{"bbox_px": [20, 20, 160, 140], "issue": "missed rectangle"}],
    )
    assert isinstance(stats, dict)
    assert stats["zones_recovered"] >= 0
