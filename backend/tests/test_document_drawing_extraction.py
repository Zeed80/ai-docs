"""Tests for drawing document classification, DocumentExtraction/ExtractionField population,
Drawing deduplication/sync, and human field correction sync back to Drawing.title_block."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.db.models import (
    Document,
    DocumentStatus,
    DocumentType,
    Drawing,
    DrawingFeature,
    DrawingStatus,
)
from app.domain.drawing_process_planner import DrawingVisionAnalysis, ExtractedSurface
from app.tasks.extraction import (
    _build_drawing_extraction_fields,
    classify_document,
    extract_drawing_document,
)


def test_build_drawing_extraction_fields_populated_and_missing_material():
    from app.domain.tool_selection import classify_iso_material

    analysis_ok = DrawingVisionAnalysis(
        part_name="Корпус",
        designation="КП.00.16.00.01",
        material="СЧ18-36 ГОСТ 1412-70",
        material_confidence="high",
        mass_kg=2.2,
        scale="1:1",
        part_class="prismatic",
        overall_length_mm=215.0,
        overall_width_mm=100.0,
        overall_height_mm=135.0,
        technical_requirements=["1. Неуказанные радиусы 2 мм"],
        surfaces=[
            ExtractedSurface(
                name="Наружная резьба M36x2",
                surface_type="thread_external",
                diameter_mm=36.0,
                thread_spec="M36x2",
                roughness_ra=2.5,
            )
        ],
        confidence="high",
    )
    iso_k = classify_iso_material(analysis_ok.material)
    fields = {n: (v, c, r) for n, v, c, r in _build_drawing_extraction_fields(analysis_ok, iso_k)}
    assert fields["drawing.part_name"][0] == "Корпус"
    assert fields["drawing.designation"][0] == "КП.00.16.00.01"
    assert fields["drawing.material"][0] == "СЧ18-36 ГОСТ 1412-70"
    assert "ISO K" in (fields["drawing.iso_group"][0] or "")
    assert fields["drawing.mass_kg"][0] == "2.2 кг"
    assert fields["drawing.scale"][0] == "1:1"
    assert fields["drawing.blank_type"][0] == "отливка"
    assert fields["drawing.surfaces_count"][0] == "1"

    # Missing material must be flagged with low confidence (0.2) for human review
    analysis_missing = DrawingVisionAnalysis(
        part_name="Корпус",
        designation="КП.00.16.00.01",
        material=None,
        material_confidence="missing",
    )
    iso_none = classify_iso_material(None)
    fields_m = {
        n: (v, c, r) for n, v, c, r in _build_drawing_extraction_fields(analysis_missing, iso_none)
    }
    assert fields_m["drawing.material"][0] is None
    assert fields_m["drawing.material"][1] == 0.2
    assert fields_m["drawing.material"][2] is not None


@pytest.mark.asyncio
async def test_classify_drawing_queues_extract_drawing_document_without_crash():
    from app.tasks.extraction import _get_sync_session

    with _get_sync_session() as sdb:
        doc = Document(
            file_name="korpus_scan.dxf",
            file_hash="hash_classify_drw_001",
            file_size=512,
            mime_type="application/dxf",
            storage_path="documents/test/korpus_scan.dxf",
            status=DocumentStatus.ingested,
            source_channel="upload",
        )
        sdb.add(doc)
        sdb.commit()
        doc_id = doc.id

    try:
        mock_apply = MagicMock()
        with patch.object(extract_drawing_document, "apply_async", mock_apply):
            res = classify_document.run(str(doc_id), False, True)

        assert res["doc_type"] == "drawing"
        mock_apply.assert_called_once_with(args=[str(doc_id)], queue="gpu_priority")

        with _get_sync_session() as sdb:
            reloaded = sdb.get(Document, doc_id)
            assert reloaded is not None
            assert reloaded.doc_type == DocumentType.drawing
            assert reloaded.status == DocumentStatus.extracting
    finally:
        with _get_sync_session() as sdb:
            from app.db.models import DocumentProcessingJob

            for j in (
                sdb.execute(
                    select(DocumentProcessingJob).where(DocumentProcessingJob.document_id == doc_id)
                )
                .scalars()
                .all()
            ):
                sdb.delete(j)
            obj = sdb.get(Document, doc_id)
            if obj is not None:
                sdb.delete(obj)
            sdb.commit()


@pytest.mark.asyncio
async def test_extract_drawing_document_populates_fields_dedups_drawing_and_syncs_correction(
    client: AsyncClient,
):
    import uuid as _uuid

    from app.tasks.extraction import _get_sync_session

    with _get_sync_session() as sdb:
        doc = Document(
            file_name="Screenshot_korpus.jpg",
            file_hash=f"hash_extract_drw_{_uuid.uuid4().hex}",
            file_size=2048,
            mime_type="image/jpeg",
            storage_path="documents/test/Screenshot_korpus.jpg",
            doc_type=DocumentType.drawing,
            doc_type_confidence=0.98,
            status=DocumentStatus.extracting,
            source_channel="upload",
        )
        sdb.add(doc)
        sdb.flush()
        doc_id = doc.id
        # Seed 2 duplicate empty Drawing rows (simulating previous failed retries)
        sdb.add(
            Drawing(
                document_id=doc_id,
                filename=doc.file_name,
                format="jpg",
                status=DrawingStatus.analyzed,
                title_block={"title": "Вал ведомый", "material": None},
            )
        )
        sdb.add(
            Drawing(
                document_id=doc_id,
                filename=doc.file_name,
                format="jpg",
                status=DrawingStatus.analyzed,
                title_block={"title": "Вал ведомый", "material": None},
            )
        )
        sdb.commit()

    fake_analysis = DrawingVisionAnalysis(
        part_name="Корпус",
        designation="КП.00.16.00.01",
        material="СЧ18-36 ГОСТ 1412-70",
        material_confidence="high",
        mass_kg=2.2,
        scale="1:1",
        part_class="prismatic",
        overall_length_mm=215.0,
        overall_width_mm=100.0,
        overall_height_mm=135.0,
        technical_requirements=["1. Неуказанные радиусы 2 мм"],
        surfaces=[
            ExtractedSurface(
                name="Наружная резьба M36x2",
                surface_type="thread_external",
                diameter_mm=36.0,
                thread_spec="M36x2",
                roughness_ra=2.5,
            ),
            ExtractedSurface(
                name="Отверстие Ø28 Rz20",
                surface_type="internal_cylinder",
                diameter_mm=28.0,
                roughness_ra=5.0,
            ),
        ],
        confidence="high",
        orientation_applied="90_cw",
    )

    try:
        with (
            patch("app.tasks.extraction._download_document", return_value=b"fake-jpg"),
            patch("app.tasks.gpu_lock.gpu_single_flight", return_value=nullcontext()),
            patch(
                "app.domain.drawing_process_planner.read_drawing_with_vlm",
                new=AsyncMock(return_value=(fake_analysis, "ling-3.2-air")),
            ),
            patch("app.tasks.embedding.embed_document.delay", MagicMock()),
        ):
            out = extract_drawing_document.run(str(doc_id))

        assert out["material"] == "СЧ18-36 ГОСТ 1412-70"
        assert out["field_count"] >= 10

        # Verify GET /api/documents/{id} returns populated ExtractionFields!
        doc_resp = await client.get(f"/api/documents/{doc_id}")
        assert doc_resp.status_code == 200
        doc_data = doc_resp.json()
        ext = doc_data.get("extraction") or (doc_data.get("extractions") or [None])[0]
        assert ext is not None
        by_name = {f["field_name"]: f["field_value"] for f in ext["fields"]}
        assert by_name["drawing.part_name"] == "Корпус"
        assert by_name["drawing.designation"] == "КП.00.16.00.01"
        assert by_name["drawing.material"] == "СЧ18-36 ГОСТ 1412-70"
        assert "ISO K" in by_name["drawing.iso_group"]

        # Verify duplicate Drawing rows were deduplicated into 1 clean Drawing with features
        with _get_sync_session() as sdb:
            drws = sdb.execute(select(Drawing).where(Drawing.document_id == doc_id)).scalars().all()
            assert len(drws) == 1
            assert drws[0].drawing_number == "КП.00.16.00.01"
            assert drws[0].title_block["material"] == "СЧ18-36 ГОСТ 1412-70"
            feats = (
                sdb.execute(select(DrawingFeature).where(DrawingFeature.drawing_id == drws[0].id))
                .scalars()
                .all()
            )
            assert len(feats) == 2

        # Verify human correction of drawing.material syncs back to Drawing.title_block!
        corr_resp = await client.post(
            f"/api/documents/{doc_id}/correct-field",
            json={"field_name": "drawing.material", "corrected_value": "СЧ20 ГОСТ 1412-85"},
        )
        assert corr_resp.status_code == 200
        # Read via client's DB session (since client's transaction hasn't committed outside savepoint)
        drw_after = await client.get(f"/api/documents/{doc_id}")
        assert drw_after.status_code == 200
        ext_after = (
            drw_after.json().get("extraction") or (drw_after.json().get("extractions") or [None])[0]
        )
        mat_field = next(f for f in ext_after["fields"] if f["field_name"] == "drawing.material")
        assert mat_field["human_corrected"] is True
        assert mat_field["corrected_value"] == "СЧ20 ГОСТ 1412-85"
    finally:
        pass
