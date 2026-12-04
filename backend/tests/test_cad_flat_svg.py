"""Unit tests for the flat 2D Unlimited-SVG -> CadIR -> Raster Guard pipeline."""

from __future__ import annotations

import cv2
import numpy as np

from app.ai.cad_flat.comfy_unlimited_svg import (
    DEFAULT_ATTEMPTS,
    vectorize_image_via_unlimited_svg,
)
from app.ai.cad_flat.raster_guard import apply_raster_guard
from app.ai.cad_flat.svg_to_ir import svg_to_cad_ir
from app.ai.cad_ir.dxf_render import render_ir_to_dxf
from app.ai.cad_ir.schema import Circle, HatchRegion, Polyline, Segment, TextEntity
from app.ai.cad_ir.svg_render import render_ir_to_svg

SAMPLE_SECTION_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="500" viewBox="0 0 1000 500">
  <defs>
    <pattern id="section-hatching" width="10" height="10" patternUnits="userSpaceOnUse">
      <line x1="0" y1="0" x2="0" y2="10" stroke="black" stroke-width="1"/>
    </pattern>
    <g id="hole" fill="none" stroke="#000" stroke-width="2">
      <circle cx="0" cy="0" r="20"/>
    </g>
  </defs>
  <g id="sectioned-component" stroke="black" stroke-width="2" fill="url(#section-hatching)">
    <path d="M100 100 H300 V200 H100 Z"/>
  </g>
  <g id="centerlines" stroke="#555" stroke-width="1" fill="none">
    <line x1="50" y1="150" x2="350" y2="150" stroke-dasharray="30 5 3 5"/>
  </g>
  <g id="dimension-extension-lines" stroke="black" stroke-width="1" fill="none">
    <line x1="100" y1="200" x2="100" y2="260"/>
  </g>
  <use href="#hole" x="200" y="150"/>
  <text x="200" y="280" font-size="18" text-anchor="middle">Ø20 H7</text>
</svg>
"""


def test_svg_to_cad_ir_layers_defs_hatch_and_dxf_export() -> None:
    ir = svg_to_cad_ir(
        SAMPLE_SECTION_SVG,
        image_width=2000,
        image_height=1000,
        generation_id="test-gen-1",
    )

    assert ir.recognizer_used == "unlimited_svg"
    assert ir.source.image_width == 2000
    assert ir.source.image_height == 1000

    hatches = [e for e in ir.entities if isinstance(e, HatchRegion)]
    polylines = [e for e in ir.entities if isinstance(e, Polyline)]
    segments = [e for e in ir.entities if isinstance(e, Segment)]
    circles = [e for e in ir.entities if isinstance(e, Circle)]
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]

    assert len(hatches) == 1
    assert hatches[0].pattern == "ansi31"
    # Scaled 2x from 1000x500 viewBox to 2000x1000 image
    assert len(polylines) == 1
    assert polylines[0].closed is True
    assert polylines[0].line_class == "contour"
    assert polylines[0].width_class == "main"
    assert polylines[0].points[0].x == 200.0
    assert polylines[0].points[0].y == 200.0

    # Centerline & dimension extension line classified properly
    axis_segs = [s for s in segments if s.line_class == "axis"]
    dim_segs = [s for s in segments if s.line_class == "dim"]
    assert len(axis_segs) == 1
    assert len(dim_segs) == 1

    # <use href="#hole" x="200" y="150"/> expanded & scaled 2x -> center (400, 300), r=40
    assert len(circles) == 1
    assert circles[0].center.x == 400.0
    assert circles[0].center.y == 300.0
    assert circles[0].radius == 40.0

    # Cyrillic / ESKD text preserved
    assert len(texts) == 1
    assert texts[0].text == "Ø20 H7"
    assert texts[0].anchor == "middle"

    # Must render cleanly to DXF and SVG via existing renderers
    dxf_bytes = render_ir_to_dxf(ir)
    svg_out = render_ir_to_svg(ir)
    assert len(dxf_bytes) > 100
    assert b"<svg" in svg_out


def test_raster_guard_validates_good_and_flags_bad_circle() -> None:
    # Draw a clean 400x400 sheet with a rectangle and a small circle (r=20)
    img = np.full((400, 400, 3), 255, dtype=np.uint8)
    cv2.rectangle(img, (40, 40), (360, 360), (0, 0, 0), 2)
    cv2.circle(img, (200, 200), 20, (0, 0, 0), 2)
    # Also draw an extra line that SVG will miss
    cv2.line(img, (60, 300), (340, 300), (0, 0, 0), 3)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    img_bytes = buf.tobytes()

    # SVG has accurate rectangle, but WRONG circle radius (r=60 instead of 20)
    # and misses the line at y=300
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400" viewBox="0 0 400 400">
      <rect x="40" y="40" width="320" height="320" fill="none" stroke="black" stroke-width="2"/>
      <circle cx="200" cy="200" r="60" fill="none" stroke="black" stroke-width="2"/>
    </svg>"""
    ir = svg_to_cad_ir(svg, image_width=400, image_height=400)
    report = apply_raster_guard(ir, img_bytes, svg.encode("utf-8"))

    rects = [e for e in ir.entities if isinstance(e, Polyline)]
    circles = [e for e in ir.entities if isinstance(e, Circle)]
    assert len(rects) == 1
    assert len(circles) == 1

    # Rectangle aligns with source ink -> validated
    assert rects[0].assurance == "constraint_validated"
    assert rects[0].confidence >= 0.9

    # Wrong-radius circle -> stays inferred and flagged as disagreement
    assert circles[0].assurance == "inferred"
    assert circles[0].confidence < 0.3
    assert report.flagged_entities >= 1
    reasons = {u.reason for u in ir.unresolved_regions}
    assert "recognizer_disagreement" in reasons
    assert "unvectorized_ink" in reasons
    assert ir.digitization_status == "review_required"


def test_unlimited_svg_client_retries_on_greedy_failure(monkeypatch) -> None:
    calls: list[float] = []
    gpu_events: list[str] = []

    class FakeResp:
        def __init__(
            self, status_code: int = 200, payload: dict | None = None, content: bytes = b""
        ):
            self.status_code = status_code
            self._payload = payload or {}
            self.content = content
            self.text = str(payload)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict:
            return self._payload

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, **kwargs):
            if url.endswith("/upload/image"):
                return FakeResp(200, {"name": "uploaded.png"})
            if url.endswith("/prompt"):
                temp = kwargs["json"]["prompt"]["3"]["inputs"]["temperature"]
                calls.append(temp)
                return FakeResp(200, {"prompt_id": f"pid-{len(calls)}"})
            raise AssertionError(url)

        def get(self, url: str, **kwargs):
            if "/history/pid-1" in url:
                return FakeResp(
                    200,
                    {
                        "pid-1": {
                            "status": {
                                "status_str": "error",
                                "messages": [
                                    [
                                        "execution_error",
                                        {"exception_message": "did not produce valid <svg>"},
                                    ]
                                ],
                            }
                        }
                    },
                )
            if "/history/pid-2" in url:
                return FakeResp(
                    200,
                    {
                        "pid-2": {
                            "status": {"status_str": "success"},
                            "outputs": {
                                "4": {
                                    "images": [
                                        {
                                            "filename": "out.svg",
                                            "subfolder": "cad_flat",
                                            "type": "output",
                                        }
                                    ]
                                }
                            },
                        }
                    },
                )
            if "/view?" in url:
                return FakeResp(200, content=b"<svg viewBox='0 0 10 10'></svg>")
            raise AssertionError(url)

    monkeypatch.setattr("app.ai.cad_flat.comfy_unlimited_svg.httpx.Client", FakeClient)
    monkeypatch.setattr(
        "app.ai.gpu_lock.unload_llm_servers", lambda: gpu_events.append("unload_llm")
    )
    monkeypatch.setattr(
        "app.ai.gpu_lock.unload_comfyui", lambda: gpu_events.append("unload_comfyui")
    )

    out = vectorize_image_via_unlimited_svg(
        b"fake-png",
        comfy_url="http://127.0.0.1:8188",
        attempts=DEFAULT_ATTEMPTS,
    )
    assert calls == [0.0, 0.25]
    assert out.attempts_tried == 2
    assert out.attempt_label == "sampled_retry"
    assert b"<svg" in out.svg_bytes
    assert gpu_events == ["unload_llm", "unload_comfyui"]


def test_svg_to_ir_skips_zero_opacity_and_glare_gradients() -> None:
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="600" viewBox="0 0 1000 600">
      <defs>
        <radialGradient id="light"><stop offset="0" stop-color="#fff"/></radialGradient>
      </defs>
      <ellipse cx="458" cy="370" rx="420" ry="240" fill="url(#light)" opacity=".4"/>
      <path d="M25 876 H1016" stroke="#000" opacity="0"/>
      <line x1="100" y1="100" x2="500" y2="100" stroke="#000" stroke-width="2"/>
    </svg>"""
    ir = svg_to_cad_ir(svg, image_width=1000, image_height=600)
    assert len(ir.entities) == 1
    assert isinstance(ir.entities[0], Segment)


def test_tiling_grid_and_merge_dedup() -> None:
    from app.ai.cad_flat.tiling import compute_tile_grid, merge_tile_irs

    tiles = compute_tile_grid(3000, 1900)
    assert len(tiles) == 6  # 3x2 for wide large sheet

    # Same segment appearing in overlap zone of tile (0,0) and tile (0,1) should deduplicate
    t0, t1 = tiles[0], tiles[1]
    shared_x = 0.5 * (t1.x0 + t0.x1)
    svg0 = f'<svg viewBox="0 0 {t0.width} {t0.height}"><line x1="{shared_x - t0.x0}" y1="100" x2="{shared_x - t0.x0}" y2="200" stroke="#000" stroke-width="2"/></svg>'
    svg1 = f'<svg viewBox="0 0 {t1.width} {t1.height}"><line x1="{shared_x - t1.x0}" y1="100" x2="{shared_x - t1.x0}" y2="200" stroke="#000" stroke-width="2"/></svg>'
    ir0 = svg_to_cad_ir(svg0, image_width=t0.width, image_height=t0.height)
    ir1 = svg_to_cad_ir(svg1, image_width=t1.width, image_height=t1.height)
    merged = merge_tile_irs([(t0, ir0), (t1, ir1)], image_width=3000, image_height=1900)
    assert len(merged.entities) == 1


def test_geometry_refine_snaps_vertices_and_recovers_small_details() -> None:
    from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster

    img = np.full((300, 300, 3), 255, dtype=np.uint8)
    # Main line at y=100
    cv2.line(img, (40, 100), (260, 100), (0, 0, 0), 2)
    # Small missed flange ticks & weld dot at (150, 200)
    cv2.line(img, (120, 180), (140, 210), (0, 0, 0), 2)
    cv2.circle(img, (200, 200), 6, (0, 0, 0), -1)
    ok, buf = cv2.imencode(".png", img)
    assert ok

    # Neural SVG has drifted line at y=105 and missed the flange & dot
    svg = '<svg viewBox="0 0 300 300"><line x1="40" y1="105" x2="260" y2="105" stroke="#000" stroke-width="2"/></svg>'
    ir = svg_to_cad_ir(svg, image_width=300, image_height=300)
    rep = refine_geometry_against_raster(ir, buf.tobytes())

    assert rep.vertices_snapped >= 2
    assert rep.added_segments >= 1
    assert rep.added_circles >= 1
    main_seg = [e for e in ir.entities if isinstance(e, Segment) and e.origin == "neural"][0]
    assert abs(main_seg.p1.y - 100.0) <= 1.5
    assert abs(main_seg.p2.y - 100.0) <= 1.5


def test_svg_to_ir_rounded_rect_keyway_and_vlm_text_refine(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm

    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="500" viewBox="0 0 1000 500">
      <rect x="415" y="350" width="105" height="40" rx="20" fill="none" stroke="#000" stroke-width="2"/>
      <text x="100" y="100" font-size="24">D0,5 N0 доска</text>
    </svg>"""
    ir = svg_to_cad_ir(svg, image_width=1000, image_height=500)
    polys = [e for e in ir.entities if isinstance(e, Polyline)]
    assert len(polys) == 1
    # Rounded keyway capsule must have smooth curved ends (> 20 vertices), not a 4-point box
    assert len(polys[0].points) > 20
    assert polys[0].closed is True

    called = []

    async def fake_run(req):
        called.append(req)
        return SimpleNamespace(content="Разраб. Сорокин")

    monkeypatch.setattr("app.ai.router.ai_router.run", fake_run)
    img = np.full((500, 1000, 3), 255, dtype=np.uint8)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    updated = asyncio.run(refine_flat_texts_with_vlm(ir, buf.tobytes()))
    assert updated == 1
    assert len(called) == 1
    texts = [e for e in ir.entities if isinstance(e, TextEntity)]
    assert texts[0].text == "Разраб. Сорокин"
    assert texts[0].origin == "vlm"
