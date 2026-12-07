"""Tests for 1-step VLM + LLM AI TechProcess synthesis from drawings."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.schemas import AIResponse, AITask
from app.db.models import (
    Drawing,
    DrawingFeature,
    DrawingFeatureType,
    DrawingStatus,
    ManufacturingResource,
)
from app.domain.drawing_process_planner import (
    AISynthesizedOperation,
    AISynthesizedTransition,
    AITechProcessSynthesisSchema,
    DrawingVisionAnalysis,
    ExtractedSurface,
)


def _sample_llm_synthesis(machine_code: str) -> AITechProcessSynthesisSchema:
    return AITechProcessSynthesisSchema(
        product_name="Корпус",
        product_code="КП.00.16.00.01",
        part_class="prismatic",
        blank_type="отливка",
        blank_standard_gost="ГОСТ 26645",
        blank_dimensions_text="Отливка 220x110x140 мм, припуск 3 мм",
        blank_mass_kg=2.9,
        technologist_notes="Для чугуна СЧ18-36 выбрана отливка ГОСТ 26645 с фрезерной обработкой на ОЦ.",
        operations=[
            AISynthesizedOperation(
                op_number="005",
                name="Заготовительная (входной контроль отливки)",
                operation_type="blank_preparation",
                gost_operation_code="0210",
                department_code="Ц01",
                worker_grade=3,
                machine_code="",
                fixture_hint="Призмы разметочные",
                measuring_hint="Штангенциркуль",
                basing_description="Установка отливки на поверочную плиту",
                deprived_dof_scheme="3-2-1",
                to_minutes=3.0,
                tv_minutes=1.0,
                tpz_minutes=10.0,
                transitions=[
                    AISynthesizedTransition(
                        transition_no=1,
                        text="Проверить отливку СЧ18-36 на отсутствие раковин и припуски 3 мм",
                        operational_dimension_text="220x110x140",
                        allowance_mm=3.0,
                        vc_m_min=0.0,
                        spindle_rpm=0,
                        feed_mm_rev_or_tooth=0.0,
                        depth_mm=0.0,
                        cutting_tool_hint="",
                        to_minutes=3.0,
                    )
                ],
            ),
            AISynthesizedOperation(
                op_number="010",
                name="Фрезерная с ЧПУ (основная обработка)",
                operation_type="milling",
                gost_operation_code="4130",
                department_code="Ц02",
                worker_grade=5,
                machine_code=machine_code,
                fixture_hint="Тиски прецизионные",
                measuring_hint="Нутромер",
                basing_description="Базирование по плоскости основания и двум упорам (ГОСТ 21495)",
                deprived_dof_scheme="3-2-1",
                to_minutes=18.5,
                tv_minutes=4.0,
                tpz_minutes=25.0,
                transitions=[
                    AISynthesizedTransition(
                        transition_no=1,
                        text="Фрезеровать базовую плоскость корпуса в размер 135 мм",
                        operational_dimension_text="135 ±0.2, Ra 3.2",
                        allowance_mm=3.0,
                        vc_m_min=150.0,
                        spindle_rpm=950,
                        feed_mm_rev_or_tooth=0.12,
                        depth_mm=2.0,
                        cutting_tool_hint="Торцевая фреза Ø50 со сменными пластинами ISO K",
                        to_minutes=6.5,
                    ),
                    AISynthesizedTransition(
                        transition_no=2,
                        text="Расточить отверстие Ø28 Rz20 и нарезать резьбу M36x2",
                        operational_dimension_text="Ø28, M36x2",
                        allowance_mm=1.5,
                        vc_m_min=120.0,
                        spindle_rpm=1360,
                        feed_mm_rev_or_tooth=0.1,
                        depth_mm=1.5,
                        cutting_tool_hint="Расточная оправка Ø28 + резьбофреза M36x2",
                        to_minutes=12.0,
                    ),
                ],
            ),
            AISynthesizedOperation(
                op_number="015",
                name="Контрольная (ОТК)",
                operation_type="quality_control",
                gost_operation_code="0900",
                department_code="ОТК",
                worker_grade=4,
                machine_code="",
                fixture_hint="Плита поверочная",
                measuring_hint="Штангенциркуль, резьбовой калибр M36x2",
                basing_description="Контроль на поверочной плите",
                deprived_dof_scheme="3-2-1",
                to_minutes=5.0,
                tv_minutes=1.5,
                tpz_minutes=5.0,
                transitions=[
                    AISynthesizedTransition(
                        transition_no=1,
                        text="Проконтролировать размеры Ø28, резьбы M36x2 и M24x2 по чертежу",
                        operational_dimension_text="КП.00.16.00.01",
                        allowance_mm=0.0,
                        vc_m_min=0.0,
                        spindle_rpm=0,
                        feed_mm_rev_or_tooth=0.0,
                        depth_mm=0.0,
                        cutting_tool_hint="",
                        to_minutes=5.0,
                    )
                ],
            ),
        ],
    )


@pytest.mark.asyncio
async def test_ai_synthesize_from_drawing_needs_clarification_when_material_missing(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """When drawing lacks material, endpoint asks for clarification instead of guessing Steel 45."""
    drawing = Drawing(
        drawing_number="TEST-NO-MAT-01",
        filename="unreadable_stamp.png",
        format="png",
        is_confidential=True,
        status=DrawingStatus.needs_review,
        title_block={"title": "Фланец", "material": None},
        metadata_={
            "vlm_analysis": DrawingVisionAnalysis(
                part_name="Фланец",
                designation="TEST-NO-MAT-01",
                material=None,
                material_confidence="missing",
                part_class="rotational",
                surfaces=[
                    ExtractedSurface(
                        name="Наружный диаметр Ø120",
                        surface_type="external_cylinder",
                        diameter_mm=120.0,
                        roughness_ra=3.2,
                    )
                ],
                unreadable_or_missing=["material"],
            ).model_dump()
        },
    )
    db_session.add(drawing)
    await db_session.commit()

    try:
        resp = await client.post(
            "/api/technology/process-plans/ai-synthesize-from-drawing",
            json={
                "drawing_id": str(drawing.id),
                "batch_size": 10,
                "commit_plan": True,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "needs_clarification"
        assert "material" in data["missing_fields"]
        assert len(data["clarification_questions"]) >= 1
        assert "plan_id" not in data
    finally:
        await db_session.execute(delete(Drawing).where(Drawing.id == drawing.id))
        await db_session.commit()


@pytest.mark.asyncio
async def test_ai_synthesize_from_drawing_preview_and_commit_with_llm(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """Verify preview (commit_plan=False) and 1-click commit (commit_plan=True) with LLM synthesis."""
    machine_code = f"VMC-{uuid.uuid4().hex[:6].upper()}"
    machine = ManufacturingResource(
        resource_type="machine",
        code=machine_code,
        name=f"Haas VF-2 {machine_code}",
        shop_code="Ц02",
        status="active",
        hourly_rate_rub=2500.0,
        machine_passport={"operation_types": ["milling", "drilling"], "x_travel_mm": 762},
    )
    drawing = Drawing(
        drawing_number="КП.00.16.00.01",
        filename="korpus.jpg",
        format="jpg",
        is_confidential=True,
        status=DrawingStatus.analyzed,
        part_class="prismatic",
        title_block={
            "title": "Корпус",
            "drawing_number": "КП.00.16.00.01",
            "material": "СЧ18-36 ГОСТ 1412-70",
            "mass_kg": 2.2,
            "scale": "1:1",
            "technical_requirements": ["1. Неуказанные радиусы 2 мм"],
        },
        metadata_={"orientation_applied": "90_cw"},
    )
    db_session.add_all([machine, drawing])
    await db_session.flush()

    feat = DrawingFeature(
        drawing_id=drawing.id,
        feature_type=DrawingFeatureType.hole,
        name="Внутреннее отверстие Ø28 Rz20",
        sort_order=0,
        confidence=0.9,
        ai_raw=ExtractedSurface(
            name="Внутреннее отверстие Ø28 Rz20",
            surface_type="through_hole",
            diameter_mm=28.0,
            roughness_ra=5.0,
        ).model_dump(),
    )
    db_session.add(feat)
    await db_session.commit()

    mock_ai_resp = AIResponse(
        task=AITask.ENGINEERING_REASONING,
        model="strata_ling_3_2_air",
        provider="strata",
        text="",
        data=_sample_llm_synthesis(machine_code),
    )

    created_plan_id: str | None = None
    try:
        with patch("app.ai.router.ai_router.run", new=AsyncMock(return_value=mock_ai_resp)):
            # 1. Preview mode
            prev_resp = await client.post(
                "/api/technology/process-plans/ai-synthesize-from-drawing",
                json={
                    "drawing_id": str(drawing.id),
                    "batch_size": 10,
                    "commit_plan": False,
                },
            )
            assert prev_resp.status_code == 200, prev_resp.text
            prev = prev_resp.json()
            assert prev["status"] == "preview"
            assert prev["synthesis_source"] == "vlm_plus_llm"
            assert prev["llm_model"] == "strata_ling_3_2_air"
            assert len(prev["operations"]) == 3
            assert prev["operations"][1]["machine_resource_id"] == str(machine.id)

            # 2. 1-click commit mode
            commit_resp = await client.post(
                "/api/technology/process-plans/ai-synthesize-from-drawing",
                json={
                    "drawing_id": str(drawing.id),
                    "batch_size": 10,
                    "commit_plan": True,
                },
            )
            assert commit_resp.status_code == 200, commit_resp.text
            created = commit_resp.json()
            assert created["status"] == "created"
            assert created["operations_created"] == 3
            assert created["synthesis_source"] == "vlm_plus_llm"
            created_plan_id = created["plan_id"]

        # 3. Verify Studio endpoint returns full operations, multi-step transitions & ai_synthesis metadata
        studio_resp = await client.get(f"/api/technology/process-plans/{created_plan_id}/studio")
        assert studio_resp.status_code == 200, studio_resp.text
        studio = studio_resp.json()
        assert studio["plan"]["material"] == "СЧ18-36 ГОСТ 1412-70"
        assert studio["plan"]["blank_type"] == "отливка"
        assert studio["plan"]["ai_synthesis"]["llm_model"] == "strata_ling_3_2_air"
        assert studio["plan"]["ai_synthesis"]["synthesis_source"] == "vlm_plus_llm"
        assert len(studio["operations"]) == 3
        assert len(studio["transitions"]) == 4  # 1 + 2 + 1 transitions
        assert studio["operations"][1]["machine_resource_id"] == str(machine.id)
    finally:
        if created_plan_id:
            await client.delete(f"/api/technology/process-plans/{created_plan_id}")
        await db_session.execute(
            delete(DrawingFeature).where(DrawingFeature.drawing_id == drawing.id)
        )
        await db_session.execute(delete(Drawing).where(Drawing.id == drawing.id))
        await db_session.execute(
            delete(ManufacturingResource).where(ManufacturingResource.id == machine.id)
        )
        await db_session.commit()
