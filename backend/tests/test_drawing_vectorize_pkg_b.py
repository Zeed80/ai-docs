"""Package B tests: native vector PDF inspection & CAD IR extraction (Variant 1),
scanned PDF detection (Variant 2 -> views), extended drawing parameters for
GOST ESTD tech-process & 3D model spec, and Document -> CAD vectorize bridge."""

from __future__ import annotations

import io
import math
import time
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.cad_ir.dxf_render import render_ir_to_dxf
from app.ai.cad_ir.svg_render import render_ir_to_svg
from app.ai.cad_recognize.pdf_vector_extractor import (
    extract_cad_ir_from_vector_pdf,
    inspect_pdf_vector_page,
)
from app.db.models import Document, ImageGeneration
from app.domain.drawing_process_planner import (
    AssemblyBomItem,
    DrawingVisionAnalysis,
    ExtractedSurface,
    build_cad_3d_spec_from_analysis,
)
from app.domain.tool_selection import classify_iso_material
from app.services.drawing_vectorize_bridge import parse_pdf_pages_spec
from app.tasks.extraction import _build_drawing_extraction_fields


def _build_synthetic_vector_cad_pdf() -> bytes:
    """Create a real A4 landscape vector PDF drawing with >= 35 vector lines, circle & GOST stamp."""
    import fitz

    doc = fitz.open()
    # A4 landscape in points (297 x 210 mm = 842 x 595 pt)
    page = doc.new_page(width=842, height=595)
    shape = page.new_shape()
    # Outer drawing border + title block grid lines
    shape.draw_rect(fitz.Rect(56, 14, 828, 581))
    shape.draw_rect(fitz.Rect(304, 425, 828, 581))
    # Stepped shaft contour + hatch/dimension lines (35+ vector primitives)
    for i in range(18):
        x0 = 120 + i * 20
        shape.draw_line(fitz.Point(x0, 180), fitz.Point(x0, 320))
    for j in range(12):
        y0 = 180 + j * 12
        shape.draw_line(fitz.Point(120, y0), fitz.Point(480, y0))
    # Circular bore / flange view
    shape.draw_circle(fitz.Point(620, 250), 65)
    shape.finish(color=(0, 0, 0), width=1.0)
    shape.commit()

    # GOST 2.104 title block text in bottom-right corner
    page.insert_text((520, 460), "АБВГ.711141.002", fontsize=12)
    page.insert_text((520, 500), "Вал ступенчатый", fontsize=12)
    page.insert_text((520, 545), "Сталь 45 ГОСТ 1050-2013", fontsize=10)
    page.insert_text((760, 500), "1:1", fontsize=10)
    page.insert_text((260, 165), "Ø40h6", fontsize=10)

    out = doc.tobytes()
    doc.close()
    return out


def _build_scanned_pdf() -> bytes:
    """Create a scanned PDF (full-page raster PNG with 0 vector primitives)."""
    import fitz
    from PIL import Image

    doc = fitz.open()
    page = doc.new_page(width=842, height=595)
    buf = io.BytesIO()
    Image.new("RGB", (1200, 850), color=(250, 250, 250)).save(buf, format="PNG")
    page.insert_image(page.rect, stream=buf.getvalue())
    out = doc.tobytes()
    doc.close()
    return out


def test_vector_pdf_inspection_and_lossless_cad_ir_export():
    pdf_bytes = _build_synthetic_vector_cad_pdf()
    t0 = time.monotonic()
    insp = inspect_pdf_vector_page(pdf_bytes, page_index=0)
    assert insp.is_vector_drawing is True
    assert insp.primitive_count >= 25
    assert insp.raster_area_ratio < 0.60

    ir, png_bytes, report = extract_cad_ir_from_vector_pdf(pdf_bytes, page_index=0, dpi=300)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert len(png_bytes) > 100
    assert math.isclose(ir.scale or 0.0, 25.4 / 300.0, rel_tol=1e-4)
    assert report["sheet_format"] == "A4"
    assert report["orientation"] == "landscape"
    assert report["segments"] >= 25
    assert report["texts"] >= 4
    assert report["stamp_hints"].get("scale") == "1:1"

    # Must render cleanly to DXF and SVG
    dxf_bytes = render_ir_to_dxf(ir)
    svg_bytes = render_ir_to_svg(ir)
    assert b"SECTION" in dxf_bytes
    assert b"<svg" in svg_bytes


def test_scanned_pdf_routes_to_views_variant_2():
    scanned = _build_scanned_pdf()
    insp = inspect_pdf_vector_page(scanned, page_index=0)
    assert insp.is_vector_drawing is False
    assert insp.raster_area_ratio >= 0.9


def test_extended_drawing_parameters_for_tech_process_and_3d_model():
    shaft = DrawingVisionAnalysis(
        drawing_kind="part",
        part_name="Вал-фланец",
        designation="АБВГ.711141.005",
        material="40Х ГОСТ 4543-2016",
        material_confidence="high",
        mass_kg=3.4,
        scale="1:1",
        hardness_hrc=44.0,
        heat_treatment="Закалка ТВЧ 42...46 HRC",
        coating="Хим.Окс.прм",
        general_tolerance_class="H14, h14, ±IT14/2 (ГОСТ 30893.1-m)",
        datum_bases=["А", "Б"],
        part_class="rotational",
        overall_length_mm=140.0,
        overall_diameter_mm=120.0,
        general_roughness_ra=3.2,
        surfaces=[
            ExtractedSurface(
                name="Фланец Ø120",
                surface_type="external_cylinder",
                diameter_mm=120.0,
                length_mm=20.0,
                axial_z_mm=0.0,
                roughness_ra=1.6,
                tolerance="h7",
            ),
            ExtractedSurface(
                name="Шейка с резьбой M24x1.5",
                surface_type="thread_external",
                diameter_mm=24.0,
                length_mm=40.0,
                axial_z_mm=100.0,
                thread_spec="M24x1.5",
                chamfer_mm=2.0,
            ),
            ExtractedSurface(
                name="4 отв. Ø12 на Ø90",
                surface_type="through_hole",
                diameter_mm=12.0,
                pcd_mm=90.0,
                quantity=4,
                through=True,
            ),
        ],
    )

    spec = build_cad_3d_spec_from_analysis(shaft)
    assert spec["model_3d_ready"] is True
    assert spec["tech_process_ready"] is True
    assert len(spec["main_view"]["outer"]) == 2
    assert spec["main_view"]["outer"][1]["thread"]["designation"] == "M24x1.5"
    assert len(spec["main_view"]["bolt_circle_holes"]) == 4
    assert spec["manufacturing_process_inputs"]["requires_thermal_op"] is True
    assert spec["manufacturing_process_inputs"]["requires_coating_op"] is True
    assert spec["manufacturing_process_inputs"]["datum_bases"] == ["А", "Б"]

    iso = classify_iso_material(shaft.material, shaft.hardness_hrc)
    fields = dict((f[0], f[1]) for f in _build_drawing_extraction_fields(shaft, iso))
    assert fields["drawing.drawing_kind"] == "Деталь"
    assert "42...46 HRC" in (fields["drawing.heat_treatment"] or "")
    assert fields["drawing.coating"] == "Хим.Окс.прм"
    assert "А, Б" == fields["drawing.datum_bases"]

    # Assembly drawing with BOM and weld joints
    asm = DrawingVisionAnalysis(
        drawing_kind="weldment",
        part_name="Рама сварная",
        designation="АБВГ.301111.001 СБ",
        material="Ст3сп ГОСТ 380-2005",
        weld_joints=["ГОСТ 5264-80-Т1-Δ5"],
        bom_items=[
            AssemblyBomItem(position=1, designation="АБВГ.741121.001", name="Плита", quantity=1),
            AssemblyBomItem(position=2, designation="АБВГ.741121.002", name="Ребро", quantity=4),
        ],
    )
    asm_spec = build_cad_3d_spec_from_analysis(asm)
    assert asm_spec["model_3d_ready"] is True
    assert asm_spec["manufacturing_process_inputs"]["requires_welding_op"] is True
    assert len(asm_spec["assembly"]["bom_items"]) == 2


def test_parse_pdf_pages_spec():
    assert parse_pdf_pages_spec(None, total_pages=5) == [0]
    assert parse_pdf_pages_spec("all", total_pages=4) == [0, 1, 2, 3]
    assert parse_pdf_pages_spec("1-3,5", total_pages=6) == [0, 1, 2, 4]


@pytest.mark.asyncio
async def test_ingest_drawing_with_vectorize_creates_linked_cad_generation(
    client: AsyncClient,
    db_session: AsyncSession,
):
    pdf_bytes = _build_synthetic_vector_cad_pdf()
    resp = await client.post(
        "/api/documents/ingest"
        "?requested_doc_type=drawing"
        "&manual_doc_type_override=true"
        "&vectorize_drawing=true"
        "&vectorize_method=auto"
        "&pdf_dpi=300"
        "&auto_process=false",
        files={"file": ("АБВГ.711141.002.pdf", pdf_bytes, "application/pdf")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["detected_type"] == "drawing"
    assert data["detected_type_source"] == "manual"
    assert data["cad_generation_id"] is not None

    gen = await db_session.get(ImageGeneration, uuid.UUID(data["cad_generation_id"]))
    assert gen is not None
    assert gen.operation == "vectorize"
    assert str(gen.source_document_id) == data["id"]
    assert gen.params["vectorize_method"] == "auto"

    doc = await db_session.get(Document, uuid.UUID(data["id"]))
    assert doc is not None
    assert (doc.metadata_ or {}).get("cad_generation_id") == data["cad_generation_id"]
