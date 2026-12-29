"""Unit tests for P3.1–P3.4 CAD agent perception tools on real drawing fixtures (VLM mocked)."""

from __future__ import annotations

import base64
import io
import re
from pathlib import Path

import pytest
from PIL import Image

from app.ai.cad_agent import (
    CadAgentWorkspace,
    build_default_core_registry,
)
from app.ai.schemas import AIRequest, AIResponse, AITask, ProviderKind

REPO_ROOT = Path(__file__).resolve().parents[3]
SHAFT_PNG = REPO_ROOT / "example-drawings" / "shaft_detail.png"
FLANGE_PNG = REPO_ROOT / "example-drawings" / "flange_detail.png"
HOUSING_PNG = REPO_ROOT / "example-drawings" / "bearing_housing_section.png"


def _decode_b64_png(b64_str: str | None) -> Image.Image:
    assert isinstance(b64_str, str) and len(b64_str) > 32
    raw = base64.b64decode(b64_str)
    assert raw.startswith(b"\x89PNG")
    return Image.open(io.BytesIO(raw))


class _MockLabelRouter:
    def __init__(self, json_reply: str) -> None:
        self._reply = json_reply
        self.calls: list[AIRequest] = []

    async def run(self, request: AIRequest) -> AIResponse:
        self.calls.append(request)
        return AIResponse(
            task=AITask.CAD_SPEC_READ,
            provider=ProviderKind.STRATA,
            model="mock-vlm",
            text=self._reply,
        )


def test_p3_registry_exposes_all_18_tools_with_valid_wire_names() -> None:
    reg = build_default_core_registry()
    names = {t.name for t in reg.list_tools()}
    expected = {
        "sheet.overview",
        "sheet.zoom",
        "views.detect",
        "views.set",
        "labels.read",
        "labels.list",
        "labels.bind",
        "measure.scale",
        "measure.distance",
        "measure.revolve_profile",
        "measure.contour",
        "measure.nominals",
        "methods.list",
        "methods.read",
        "note.assumption",
        "ask.operator",
        "finalize",
        "refuse",
    }
    assert expected.issubset(names)
    for spec in reg.to_tool_specs():
        assert re.match(r"^[a-zA-Z0-9_-]{1,64}$", spec.name), f"Invalid wire name {spec.name}"
        assert reg.resolve(spec.name) is not None


@pytest.mark.asyncio
async def test_p3_1_sheet_overview_and_zoom_with_coordinate_frame() -> None:
    ws = CadAgentWorkspace(
        generation_id="p3-1",
        prepared_png=SHAFT_PNG.read_bytes(),
        seed_passport={"scale": "1:1"},
    )
    reg = build_default_core_registry()

    name, ov = await reg.invoke("sheet.overview", {}, ws)
    assert name == "sheet.overview"
    assert ov.ok is True
    ov_img = _decode_b64_png(ov.image_b64)
    assert max(ov_img.size) <= 2048
    assert ws.sheet_width_px > 0 and ws.sheet_height_px > 0

    name, zm = await reg.invoke(
        "sheet.zoom",
        {"bbox": [40, 40, 440, 320], "scale": 2.0, "rotate": 90},
        ws,
    )
    assert name == "sheet.zoom"
    assert zm.ok is True
    assert zm.data["rotate"] == 90
    zm_img = _decode_b64_png(zm.image_b64)
    assert max(zm_img.size) <= 1024


@pytest.mark.asyncio
async def test_p3_2_views_detect_hatch_and_views_set_persistence() -> None:
    ws = CadAgentWorkspace(
        generation_id="p3-2",
        prepared_png=HOUSING_PNG.read_bytes(),
    )
    reg = build_default_core_registry()

    _n, det = await reg.invoke("views.detect", {}, ws)
    assert det.ok is True
    assert len(ws.view_registry) >= 1
    assert any(v.has_hatch for v in ws.view_registry)
    det_img = _decode_b64_png(det.image_b64)
    assert max(det_img.size) <= 1024

    first_vid = ws.view_registry[0].view_id
    _n, upd = await reg.invoke(
        "views.set",
        {"view_id": first_vid, "role": "section", "axis": "Z", "scale": 4.2},
        ws,
    )
    assert upd.ok is True
    assert ws.view_registry[0].role == "section"
    assert ws.view_registry[0].axis == "Z"
    assert ws.view_registry[0].scale == pytest.approx(4.2)

    # Round-trip through JSON checkpoint state
    restored = CadAgentWorkspace.from_state_dict(ws.to_state_dict())
    assert restored.view_registry[0].role == "section"
    assert restored.view_registry[0].scale == pytest.approx(4.2)


@pytest.mark.asyncio
async def test_p3_3_labels_read_list_and_bind_with_unrotation() -> None:
    mock_json = (
        '{"sheet_kind": "detail", "title_block_notes": "Вал", "views_notes": "Главный вид", '
        '"technical_requirements": [], "labels": ['
        '{"text": "Ø35", "bbox_in_zone": [100, 200, 220, 280], "view_hint": "front", "kind": "diameter"}, '
        '{"text": "185", "bbox_in_zone": [400, 500, 520, 560], "view_hint": "front", "kind": "linear"}'
        "]}"
    )
    router = _MockLabelRouter(mock_json)
    ws = CadAgentWorkspace(generation_id="p3-3", prepared_png=SHAFT_PNG.read_bytes())
    reg = build_default_core_registry(router=router)

    await reg.invoke("views.detect", {}, ws)
    _n, read_env = await reg.invoke("labels.read", {"rotate": 90}, ws)
    assert read_env.ok is True
    assert len(router.calls) == 1
    assert router.calls[0].confidential is True and router.calls[0].allow_cloud is False
    assert len(ws.label_registry) >= 2
    assert all(e["origin"] == "label" for e in ws.label_registry)
    _decode_b64_png(read_env.image_b64)

    _n, list_env = await reg.invoke("labels.list", {"kind": "diameter"}, ws)
    assert list_env.ok is True
    assert len(list_env.data["labels"]) >= 1

    lbl_id = ws.label_registry[0]["id"]
    _n, bind_env = await reg.invoke("labels.bind", {"label_id": lbl_id}, ws)
    assert bind_env.ok is True
    assert bind_env.data["origin"] == "measured"
    bind_img = _decode_b64_png(bind_env.image_b64)
    assert max(bind_img.size) <= 1024


@pytest.mark.asyncio
async def test_p3_4_all_measure_tools_return_overlays_and_measured_origin() -> None:
    # 1) Shaft fixture -> scale, distance, revolve_profile, nominals
    ws_shaft = CadAgentWorkspace(
        generation_id="p3-4-shaft",
        prepared_png=SHAFT_PNG.read_bytes(),
        seed_passport={"scale": "1:1"},
        label_registry=[
            {
                "id": "lbl_1",
                "text": "185",
                "bbox_px": [200.0, 100.0, 260.0, 130.0],
                "kind": "linear",
                "origin": "label",
                "parsed": {"kind": "linear", "value": 185.0},
            },
            {
                "id": "lbl_2",
                "text": "Ø35",
                "bbox_px": [120.0, 200.0, 170.0, 230.0],
                "kind": "diameter",
                "origin": "label",
                "parsed": {"kind": "diameter", "value": 35.0},
            },
        ],
    )
    reg = build_default_core_registry()
    await reg.invoke("views.detect", {}, ws_shaft)
    vid = ws_shaft.view_registry[0].view_id
    await reg.invoke("views.set", {"view_id": vid, "role": "front", "scale": 5.0}, ws_shaft)

    for tool_name, tool_args in (
        ("measure.scale", {"view_id": vid}),
        ("measure.distance", {"p1_px": [100, 100], "p2_px": [250, 100], "view_id": vid}),
        ("measure.revolve_profile", {"view_id": vid}),
        ("measure.nominals", {"view_id": vid, "axis": "horizontal"}),
    ):
        _n, env = await reg.invoke(tool_name, tool_args, ws_shaft)
        assert env.ok is True, f"{tool_name} failed: {env.summary}"
        assert env.data.get("origin") == "measured"
        ov = _decode_b64_png(env.image_b64)
        assert max(ov.size) <= 1024

    # 2) Flange fixture -> measure.contour
    ws_flange = CadAgentWorkspace(
        generation_id="p3-4-flange",
        prepared_png=FLANGE_PNG.read_bytes(),
    )
    await reg.invoke("views.detect", {}, ws_flange)
    fvid = ws_flange.view_registry[0].view_id
    _n, cont_env = await reg.invoke("measure.contour", {"view_id": fvid}, ws_flange)
    assert cont_env.ok is True
    assert cont_env.data.get("origin") == "measured"
    cont_img = _decode_b64_png(cont_env.image_b64)
    assert max(cont_img.size) <= 1024


@pytest.mark.asyncio
async def test_r6_1_2_zoom_cache_union_coverage_and_resolution_two_sided() -> None:
    """R6.1.2 two-sided: union >=85% hits cache; <85% or higher-res close-up into wide crop misses."""
    import io

    from PIL import Image

    from app.ai.cad_agent.perception import compute_rect_union_coverage, register_perception_tools
    from app.ai.cad_agent.tools import CadToolRegistry
    from app.ai.cad_agent.workspace import CadAgentWorkspace

    # Exact union math: two 55% halves cover 100% of [0, 0, 200, 100]
    assert compute_rect_union_coverage(
        [0, 0, 200, 100], [[0, 0, 110, 100], [90, 0, 200, 100]]
    ) == pytest.approx(1.0)
    assert compute_rect_union_coverage([0, 0, 200, 100], [[0, 0, 80, 100]]) == pytest.approx(0.4)

    buf = io.BytesIO()
    Image.new("RGB", (2048, 2048), (255, 255, 255)).save(buf, format="PNG")
    ws = CadAgentWorkspace(generation_id="r6-1-2", mode="3d", prepared_png=buf.getvalue())
    reg = CadToolRegistry()
    register_perception_tools(reg)

    # Fetch two overlapping 55% halves of [0, 0, 200, 100]
    _, e1 = await reg.invoke("sheet.zoom", {"bbox": [0, 0, 110, 100], "scale": 1.0}, ws)
    _, e2 = await reg.invoke("sheet.zoom", {"bbox": [90, 0, 200, 100], "scale": 1.0}, ws)
    assert e1.data["cached"] is False and e1.image_b64 is not None
    assert e2.data["cached"] is False and e2.image_b64 is not None

    # Side 1: requesting [0, 0, 200, 100] is 100% covered by zoom_1 U zoom_2 -> cache hit!
    _, e_union = await reg.invoke("sheet.zoom", {"bbox": [0, 0, 200, 100], "scale": 1.0}, ws)
    assert e_union.data["cached"] is True
    assert e_union.image_b64 is None
    assert e_union.data["union_coverage"] >= 0.85
    assert "zoom_cache_hit" in e_union.warnings

    # Side 2A: genuinely uncovered region -> cache miss with real image
    _, e_new = await reg.invoke("sheet.zoom", {"bbox": [100, 0, 400, 100], "scale": 1.0}, ws)
    assert e_new.data["cached"] is False and e_new.image_b64 is not None

    # Side 2B: wide crop [0, 0, 2048, 2048] (eff_res=0.5) MUST NOT block sharp close-up [600, 600, 900, 900] (eff_res=1.0)
    _, e_wide = await reg.invoke("sheet.zoom", {"bbox": [0, 0, 2048, 2048], "scale": 1.0}, ws)
    assert e_wide.data["cached"] is False
    _, e_sharp = await reg.invoke("sheet.zoom", {"bbox": [600, 600, 900, 900], "scale": 1.0}, ws)
    assert e_sharp.data["cached"] is False and e_sharp.image_b64 is not None


def test_r6_4_1_resolve_sheet_px_per_mm_enlargement_vs_1to1_two_sided() -> None:
    """R6.4.1: GOST 2.302 4:1 enlargement sheet (~45.7 px/mm on 4800x3400 A3) must not be
    truncated by the old 25 px/mm cap, while 1:1 sheets (~11.4 px/mm) remain accurate."""
    import cv2
    import numpy as np

    from app.ai.cad_agent.perception import resolve_sheet_px_per_mm
    from app.ai.cad_agent.workspace import CadAgentWorkspace, ViewEntry

    # Side A: 4:1 enlargement on 4800x3400 A3 sheet -> 24 mm part spans ~1097 px (~45.7 px/mm)
    gray_4to1 = np.full((3400, 4800), 255, dtype=np.uint8)
    cv2.rectangle(gray_4to1, (500, 600), (1597, 1331), 0, 8)  # 1097x731 px (24x16 mm @ 45.7 px/mm)
    ws_4to1 = CadAgentWorkspace(
        generation_id="r6-4-1-4to1",
        sheet_width_px=4800,
        sheet_height_px=3400,
        seed_passport={"scale": "4:1", "sheet_format": "A3"},
        view_registry=[ViewEntry(view_id="v1", role="front", bbox_px=[460, 560, 1640, 1370])],
        label_registry=[
            {"id": "L1", "text": "24", "kind": "linear", "value": 24.0, "view_id": "v1"},
            {"id": "L2", "text": "Ø16", "kind": "diameter", "value": 16.0, "view_id": "v1"},
        ],
    )
    info_4to1 = resolve_sheet_px_per_mm(ws_4to1, gray_4to1)
    assert info_4to1["px_per_mm"] is not None
    assert info_4to1["px_per_mm"] == pytest.approx(45.71, rel=0.05)

    # Side B: 1:1 sheet on 3508x2480 A4 -> 100x60 mm part spans 1181x709 px (~11.81 px/mm)
    gray_1to1 = np.full((2480, 3508), 255, dtype=np.uint8)
    cv2.rectangle(gray_1to1, (400, 400), (1581, 1109), 0, 8)
    ws_1to1 = CadAgentWorkspace(
        generation_id="r6-4-1-1to1",
        sheet_width_px=3508,
        sheet_height_px=2480,
        seed_passport={"scale": "1:1", "sheet_format": "A4"},
        view_registry=[ViewEntry(view_id="v1", role="front", bbox_px=[360, 360, 1620, 1150])],
        label_registry=[
            {"id": "L1", "text": "100", "kind": "linear", "value": 100.0, "view_id": "v1"},
            {"id": "L2", "text": "60", "kind": "linear", "value": 60.0, "view_id": "v1"},
        ],
    )
    info_1to1 = resolve_sheet_px_per_mm(ws_1to1, gray_1to1)
    assert info_1to1["px_per_mm"] is not None
    assert info_1to1["px_per_mm"] == pytest.approx(11.81, rel=0.05)
