"""Tests for GOST drawing auto-orientation, material cleaning, interactive clarification,
passport-based equipment matching, and tech.* runtime boundary fixes."""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from PIL import Image, ImageDraw

from app.ai.drawing_preprocessor import (
    crop_gost_title_block_and_notes,
    normalize_gost_sheet_orientation,
)
from app.ai.tool_result import normalize_http_read_response
from app.db.models import Document, DocumentStatus, DocumentType, ManufacturingResource
from app.domain.drawing_process_planner import (
    DrawingVisionAnalysis,
    ExtractedSurface,
    build_clarification_assessment,
    clean_extracted_material,
)
from app.domain.technology import OperationCreate
from app.domain.tool_selection import classify_iso_material


def _make_synthetic_gost_sheet(width: int = 1600, height: int = 1130) -> Image.Image:
    """Create a synthetic upright A3 landscape GOST sheet with a dense 185x55 ruled title block."""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Outer frame
    draw.rectangle((40, 25, width - 25, height - 25), outline=(0, 0, 0), width=3)
    # GOST 2.104 Form 1 title block in bottom-right: 11 horizontal rows + vertical columns
    x0, y0, x1, y1 = int(width * 0.52), int(height * 0.78), width - 25, height - 25
    draw.rectangle((x0, y0, x1, y1), outline=(0, 0, 0), width=3)
    rows = 11
    for r in range(1, rows):
        y = y0 + int((y1 - y0) * r / rows)
        draw.line((x0, y, x1, y), fill=(0, 0, 0), width=2)
    for frac in (0.12, 0.25, 0.38, 0.50, 0.72, 0.82, 0.91):
        x = x0 + int((x1 - x0) * frac)
        draw.line((x, y0, x, y1), fill=(0, 0, 0), width=2)
    return img


def test_normalize_gost_sheet_orientation_detects_rotated_scans():
    upright = _make_synthetic_gost_sheet()
    _, rot0 = normalize_gost_sheet_orientation(upright)
    assert rot0 == "0"

    # Rotate 90 deg CCW (just like Screenshot_20261207_025456.jpg) -> must recover via 90_cw
    rotated_ccw = upright.transpose(Image.Transpose.ROTATE_90)
    fixed, rot_fix = normalize_gost_sheet_orientation(rotated_ccw)
    assert rot_fix == "90_cw"
    assert fixed.size == upright.size

    # Crop title block produces a high-res PNG >= 1800 px long edge
    stamp_png = crop_gost_title_block_and_notes(fixed, min_long_edge=1800)
    stamp_im = Image.open(io.BytesIO(stamp_png))
    assert max(stamp_im.size) >= 1800


def test_clean_extracted_material_and_cast_iron_iso_k():
    # Reject hallucinated fallback when VLM admits stamp is unreadable
    mat, conf, _ = clean_extracted_material("Сталь 45 (по ГОСТ 2590, марка нечитаема в штампе)")
    assert mat is None
    assert conf == "missing"

    # Fix cursive GOST OCR confusion С418-36 -> СЧ18-36
    mat2, conf2, _ = clean_extracted_material("С418-36 ГОСТ 1412-70")
    assert mat2 == "СЧ18-36 ГОСТ 1412-70"
    assert conf2 == "high"
    assert classify_iso_material(mat2).group == "K"

    # Combine split designation="С418-36" + material="ГОСТ 1412-70"
    mat3, conf3, desig3 = clean_extracted_material("ГОСТ 1412-70", raw_designation="С418-36")
    assert mat3 == "СЧ18-36 ГОСТ 1412-70"
    assert conf3 == "high"
    assert desig3 is None


def test_build_clarification_assessment_flags_missing_material():
    analysis = DrawingVisionAnalysis(
        part_name="Корпус",
        designation="КП.00.16.00.01",
        material=None,
        material_confidence="missing",
        mass_kg=2.2,
        part_class="prismatic",
        surfaces=[
            ExtractedSurface(name="Резьба M36x2", surface_type="thread_external", diameter_mm=36.0),
        ],
    )
    iso = classify_iso_material(None)
    assess = build_clarification_assessment(analysis, iso)
    assert assess["needs_clarification"] is True
    assert "material" in assess["missing_fields"]
    assert assess["equipment_selection_status"] == "provisional_missing_material"
    assert len(assess["clarification_questions"]) == 1
    assert len(assess["clarification_questions"][0]["options"]) >= 3


def test_operation_create_coerces_string_cutting_parameters():
    op = OperationCreate(
        sequence_no=10,
        name="Фрезерная с ЧПУ",
        cutting_parameters="Vc=120 м/мин, fz=0.06 мм/зуб",
    )
    assert op.cutting_parameters == {"summary": "Vc=120 м/мин, fz=0.06 мм/зуб"}


@pytest.mark.asyncio
async def test_analyze_drawing_document_interactive_and_cast_iron_equipment(
    client: AsyncClient, db_session
):
    # Seed a document and two enterprise machines (CNC lathe + CNC VMC)
    doc = Document(
        file_name="korpus_test.jpg",
        file_hash="hash_korpus_test_001",
        file_size=1024,
        mime_type="image/jpeg",
        storage_path="documents/test/korpus_test.jpg",
        doc_type=DocumentType.drawing,
        status=DocumentStatus.needs_review,
        source_channel="chat",
    )
    lathe = ManufacturingResource(
        resource_type="machine",
        name="Токарный ОЦ с ЧПУ Haas ST-20Y",
        code="CNC-LATHE-01",
        status="active",
        machine_passport={
            "operation_types": ["turning"],
            "max_diameter_mm": 300,
            "max_length_mm": 500,
            "hourly_rate_rub": 3200,
        },
    )
    vmc = ManufacturingResource(
        resource_type="machine",
        name="Вертикально-фрезерный ОЦ Haas VF-2",
        code="CNC-VMC-01",
        status="active",
        machine_passport={
            "operation_types": ["milling", "drilling"],
            "work_x_mm": 760,
            "work_y_mm": 400,
            "work_z_mm": 500,
            "hourly_rate_rub": 3500,
        },
    )
    db_session.add_all([doc, lathe, vmc])
    await db_session.commit()

    # Case 1: Missing material -> needs_clarification=True, no fabricated Steel 45 regimes
    missing_mat_analysis = DrawingVisionAnalysis(
        part_name="Корпус",
        designation="КП.00.16.00.01",
        material=None,
        material_confidence="missing",
        mass_kg=2.2,
        part_class="prismatic",
        overall_length_mm=215.0,
        overall_width_mm=100.0,
        overall_height_mm=135.0,
        surfaces=[
            ExtractedSurface(name="Резьба M36x2", surface_type="thread_external", diameter_mm=36.0),
            ExtractedSurface(
                name="2 отв. Ø12", surface_type="through_hole", diameter_mm=12.0, quantity=2
            ),
        ],
    )
    with (
        patch("app.storage.download_file", return_value=b"fake-jpg-bytes"),
        patch(
            "app.domain.drawing_process_planner.read_drawing_with_vlm",
            new=AsyncMock(return_value=(missing_mat_analysis, "mock-vlm")),
        ),
    ):
        resp1 = await client.post(
            "/api/technology/process-plans/analyze-drawing-document",
            json={"document_id": str(doc.id), "web_fallback": False},
        )
    assert resp1.status_code == 200
    d1 = resp1.json()
    assert d1["needs_clarification"] is True
    assert "material" in d1["missing_fields"]
    assert d1["iso_material"] is None
    assert d1["operation_card"] == []
    assert len(d1["clarification_questions"]) == 1

    # Case 2: User answers with material="СЧ18-36 ГОСТ 1412-70" -> ISO K casting + matched machines!
    with (
        patch("app.storage.download_file", return_value=b"fake-jpg-bytes"),
        patch(
            "app.domain.drawing_process_planner.read_drawing_with_vlm",
            new=AsyncMock(return_value=(missing_mat_analysis.model_copy(deep=True), "mock-vlm")),
        ),
    ):
        resp2 = await client.post(
            "/api/technology/process-plans/analyze-drawing-document",
            json={
                "document_id": str(doc.id),
                "material": "СЧ18-36 ГОСТ 1412-70",
                "batch_size": 20,
                "web_fallback": False,
            },
        )
    assert resp2.status_code == 200
    d2 = resp2.json()
    assert d2["needs_clarification"] is False
    assert d2["iso_material"]["group"] == "K"
    assert d2["inferred_blank_type"] == "отливка"
    op_names = [r["operation"] for r in d2["route_card"]]
    assert any("отливки" in n.lower() for n in op_names)
    matched_ids = {
        r.get("machine_resource_id") for r in d2["route_card"] if r.get("machine_resource_id")
    }
    assert str(lathe.id) in matched_ids
    assert str(vmc.id) in matched_ids


@pytest.mark.asyncio
async def test_capability_router_process_plan_get_does_not_collide_with_tool_result_version(
    client: AsyncClient,
):
    create_resp = await client.post(
        "/api/technology/process-plans/create-manual",
        json={
            "product_name": "Корпус КП.00.16.00.01",
            "product_code": "КП.00.16.00.01",
            "material": "СЧ18-36 ГОСТ 1412-70",
            "blank_type": "отливка",
            "template_preset": "housing_mill",
        },
    )
    assert create_resp.status_code == 201
    plan_id = create_resp.json()["id"]

    plan_resp = await client.get(f"/api/technology/process-plans/{plan_id}")
    assert plan_resp.status_code == 200
    raw_plan = plan_resp.json()
    assert raw_plan["version"] == "1.0"

    with patch(
        "app.api.capability_router._proxy",
        new=AsyncMock(return_value=raw_plan),
    ):
        cap_resp = await client.post(
            "/api/agent/cap/tech",
            json={"action": "process_plan_get", "entity_id": plan_id},
        )
    assert cap_resp.status_code == 200
    payload = cap_resp.json()
    assert "process_plan" in payload
    assert payload["process_plan"]["id"] == plan_id
    # Must normalize cleanly as ToolResult v1 succeeded (not unknown_tool_result_version!)
    normalized = normalize_http_read_response(payload)
    assert normalized.status == "succeeded"
    assert normalized.error_code is None
