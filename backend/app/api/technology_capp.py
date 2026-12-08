"""Extended CAPP Studio, Assembly TP, Costing, Sketches/CNC, and Shop-Floor QR API (/api/technology)."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.service import log_action
from app.db.models import (
    BOM,
    BlankSpec,
    DrawingTPLink,
    GostFormData,
    ManufacturingCheckResult,
    ManufacturingNormEstimate,
    ManufacturingOperation,
    ManufacturingProcessPlan,
    ManufacturingResource,
    NormControlCheck,
    OperationAuxiliaryMaterial,
    OperationBomAllocation,
    OperationCncProgram,
    OperationSetup,
    OperationSketch,
    OperationToolingLink,
    OperationTransition,
    ProductionBatchStepLog,
    ProductionRouteBatch,
    SurfaceMachiningSpec,
    TechnologyCorrection,
    ToolAssembly,
    ToolingItem,
)
from app.db.session import get_db
from app.domain.allowance_calculator import (
    calculate_blank_and_kim,
    calculate_operational_dimensions,
)
from app.domain.assembly_process_planner import (
    check_bom_allocation_coverage,
    generate_assembly_process_plan,
)
from app.domain.capp_auto_equip import auto_equip_process_plan
from app.domain.cnc_postprocessor import (
    CNC_CAPABLE_OP_TYPES,
    analyze_gcode,
    file_extension_for_controller,
    synthesize_cnc_program,
)
from app.domain.equipment import evaluate_calibration_alert
from app.domain.tp_cost_estimator import calculate_process_plan_cost

router = APIRouter()


# ── Pydantic payloads ─────────────────────────────────────────────────────────


class ManualPlanCreateRequest(BaseModel):
    product_name: str = Field(..., min_length=1, max_length=500)
    product_code: str | None = None
    plan_scope: str = "part"  # part | subassembly | assembly | welded_assembly
    tp_type: str = "единичный"
    estd_litera: str = "П"
    material: str | None = None
    blank_type: str | None = None
    batch_size_default: int = Field(10, ge=1)
    annual_program_qty: int = Field(100, ge=1)
    template_preset: str | None = None
    # shaft | bushing | flange | housing_mill | sheet_bracket | welded_frame | mechanical_assembly
    bom_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    drawing_id: uuid.UUID | None = None
    engineering_revision_id: uuid.UUID | None = None
    created_by: str = "user"
    auto_equip: bool = True
    custom_operations: list[dict[str, Any] | str] | None = None
    blank_spec: dict[str, Any] | None = None


class GenerateFromBomRequest(BaseModel):
    bom_id: uuid.UUID
    is_welded: bool = False
    batch_size: int = Field(10, ge=1)
    generate_child_part_plans: bool = False


class AIDrawingSynthesizeRequest(BaseModel):
    drawing_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    batch_size: int = Field(10, ge=1)
    annual_program_qty: int = Field(100, ge=1)
    estd_litera: str = "П"
    tp_type: str | None = None
    material_override: str | None = None
    material: str | None = None
    blank_type_override: str | None = None
    blank_type: str | None = None
    user_hint: str | None = None
    force_reanalyze: bool = False
    auto_equip: bool = True
    auto_normcontrol: bool = True
    commit_plan: bool = True
    created_by: str = "sveta"


class ClonePlanRequest(BaseModel):
    new_product_name: str | None = None
    new_product_code: str | None = None
    new_version: str | None = None
    estd_litera: str | None = None
    change_notice_number: str | None = None
    is_revision_superseding: bool = False
    created_by: str = "user"


class AllowanceCalcRequest(BaseModel):
    surface_type: str = "external_cylinder"
    nominal_mm: float = Field(..., gt=0)
    tolerance: str | None = None
    roughness_ra: float | None = None
    heat_treated: bool = False


class BatchReleaseRequest(BaseModel):
    batch_number: str | None = None
    order_code: str | None = None
    batch_qty: int = Field(10, ge=1)
    released_by: str = "user"
    notes: str | None = None


class StepReportRequest(BaseModel):
    action: str = Field(..., pattern="^(start|complete|qc_pass|report_scrap)$")
    good_qty: int | None = Field(None, ge=0)
    scrap_qty: int = Field(0, ge=0)
    operator_name: str | None = None
    machine_used: str | None = None
    defect_reason: str | None = None
    qc_inspector: str | None = None


# ── Template presets for instant manual start ─────────────────────────────────

_ROUTE_PRESETS: dict[str, list[dict[str, Any]]] = {
    "shaft": [
        {
            "name": "Заготовительная (отрезка круга)",
            "type": "blank_preparation",
            "gost": "0210",
            "dept": "Ц01",
            "to": 2.0,
            "tv": 1.0,
            "tpz": 10.0,
            "tr": "Отрезать заготовку с припуском под торцовку и центровку.",
        },
        {
            "name": "Токарная с ЧПУ (установ А и Б)",
            "type": "turning",
            "gost": "4110",
            "dept": "Ц02",
            "to": 14.0,
            "tv": 3.5,
            "tpz": 25.0,
            "tr": "Подрезать торцы, зацентровать, проточить ступени с припуском 0,4 мм под шлифование, нарезать резьбу и канавки.",
        },
        {
            "name": "Фрезерная с ЧПУ (шпоночный паз / лыски)",
            "type": "milling",
            "gost": "4130",
            "dept": "Ц02",
            "to": 6.5,
            "tv": 2.0,
            "tpz": 20.0,
            "tr": "Фрезеровать шпоночный паз по ГОСТ 23360 с выдержкой симметричности.",
        },
        {
            "name": "Термическая (закалка ТВЧ + отпуск, кооперация)",
            "type": "heat_treatment",
            "gost": "0500",
            "dept": "КООП",
            "to": 15.0,
            "tv": 3.0,
            "tpz": 15.0,
            "tr": "Закалить шейки до 48–52 HRC, выполнить низкий отпуск.",
            "subcontract": True,
            "sub_cost": 450.0,
        },
        {
            "name": "Круглошлифовальная (чистовая)",
            "type": "grinding",
            "gost": "4150",
            "dept": "Ц02",
            "to": 11.0,
            "tv": 3.0,
            "tpz": 25.0,
            "tr": "Шлифовать посадочные шейки в центрах в размер чертежа, Ra 0.4.",
        },
        {
            "name": "Контрольная (ОТК)",
            "type": "quality_control",
            "gost": "0900",
            "dept": "ОТК",
            "to": 5.0,
            "tv": 1.5,
            "tpz": 5.0,
            "tr": "Проверить размеры, биение в призмах, твёрдость HRC и шероховатость Ra.",
        },
    ],
    "housing_mill": [
        {
            "name": "Заготовительная (раскрой плиты)",
            "type": "blank_preparation",
            "gost": "0210",
            "dept": "Ц01",
            "to": 3.5,
            "tv": 1.5,
            "tpz": 10.0,
            "tr": "Отрезать плиту по размерам заготовки с припуском 4 мм на сторону.",
        },
        {
            "name": "Фрезерная с ЧПУ (установ А — базы и карманы)",
            "type": "milling",
            "gost": "4130",
            "dept": "Ц02",
            "to": 24.0,
            "tv": 4.5,
            "tpz": 30.0,
            "tr": "Фрезеровать базовую плоскость, контур, карманы, сверлить и растачивать отверстия H7, нарезать резьбы.",
        },
        {
            "name": "Фрезерная с ЧПУ (установ Б — обратная сторона)",
            "type": "milling",
            "gost": "4130",
            "dept": "Ц02",
            "to": 16.0,
            "tv": 3.5,
            "tpz": 25.0,
            "tr": "Установить на базу А, фрезеровать верхнюю плоскость в размер и снять фаски.",
        },
        {
            "name": "Слесарная (снятие заусенцев, промывка)",
            "type": "benchwork",
            "gost": "5010",
            "dept": "Ц04",
            "to": 5.0,
            "tv": 1.0,
            "tpz": 5.0,
            "tr": "Притупить острые кромки 0,5×45°, прочистить резьбовые отверстия, промыть.",
        },
        {
            "name": "Контрольная (ОТК / КИМ)",
            "type": "quality_control",
            "gost": "0900",
            "dept": "ОТК",
            "to": 7.0,
            "tv": 2.0,
            "tpz": 10.0,
            "tr": "Проконтролировать межосевые расстояния, допуски перпендикулярности и резьбы.",
        },
    ],
    "sheet_bracket": [
        {
            "name": "Лазерная резка контура и отверстий",
            "type": "laser_cutting",
            "gost": "0220",
            "dept": "Ц03",
            "to": 1.8,
            "tv": 0.6,
            "tpz": 12.0,
            "tr": "Вырезать развёртку кронштейна из листа по УП ЧПУ.",
        },
        {
            "name": "Зачистная (снятие грата)",
            "type": "benchwork",
            "gost": "5010",
            "dept": "Ц03",
            "to": 1.5,
            "tv": 0.5,
            "tpz": 5.0,
            "tr": "Удалить окалину и заусенцы по контуру и отверстиям.",
        },
        {
            "name": "Гибочная на листогибе с ЧПУ",
            "type": "bending",
            "gost": "0310",
            "dept": "Ц03",
            "to": 2.5,
            "tv": 1.0,
            "tpz": 15.0,
            "tr": "Выполнить гибы по линиям гиба (V-матрица 8×s), выдержать углы 90°±30'.",
        },
        {
            "name": "Окрасочная (порошковая покраска RAL)",
            "type": "painting",
            "gost": "0610",
            "dept": "Ц04",
            "to": 6.0,
            "tv": 2.0,
            "tpz": 15.0,
            "tr": "Обезжирить, нанести порошковую краску 70–90 мкм, полимеризовать при 180 °C.",
        },
        {
            "name": "Контрольная (ОТК)",
            "type": "quality_control",
            "gost": "0900",
            "dept": "ОТК",
            "to": 2.0,
            "tv": 0.5,
            "tpz": 5.0,
            "tr": "Проверить углы гибов, геометрию и качество покрытия.",
        },
    ],
}


# ── Manual / Template / BOM Creation & Cloning ───────────────────────────────


@router.post("/process-plans/create-manual", status_code=201)
async def create_manual_process_plan(
    payload: ManualPlanCreateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Create a part or assembly process plan manually from scratch or from a quick template."""
    plan = ManufacturingProcessPlan(
        product_name=payload.product_name,
        product_code=payload.product_code,
        plan_scope=payload.plan_scope,
        tp_type=payload.tp_type,
        estd_litera=payload.estd_litera,
        material=payload.material,
        blank_type=payload.blank_type,
        batch_size_default=payload.batch_size_default,
        annual_program_qty=payload.annual_program_qty,
        bom_id=payload.bom_id,
        document_id=payload.document_id,
        drawing_id=payload.drawing_id,
        engineering_revision_id=payload.engineering_revision_id,
        status="draft",
        standard_system="ЕСТД",
        created_by=payload.created_by,
        signoffs={"developed_by": payload.created_by, "org_name": "Предприятие"},
    )
    db.add(plan)
    await db.flush()

    if payload.blank_spec:
        bs = payload.blank_spec
        db.add(
            BlankSpec(
                process_plan_id=plan.id,
                blank_type=str(bs.get("blank_type") or payload.blank_type or "Круг"),
                material_grade=str(bs.get("material_grade") or payload.material or "Сталь 45"),
                standard_gost=bs.get("standard_gost"),
                dimensions=bs.get("dimensions"),
                mass_blank_kg=bs.get("mass_blank_kg"),
                mass_part_kg=bs.get("mass_part_kg"),
                utilization_factor=bs.get("utilization_factor"),
            )
        )

    ops_created = 0
    if payload.custom_operations:
        seq = 5
        route_names: list[str] = []
        for raw_cop in payload.custom_operations:
            if isinstance(raw_cop, str):
                text_val = raw_cop.strip()
                cop: dict[str, Any] = {
                    "name": (text_val.split(":")[0].strip()[:120] if text_val else "")
                    or f"Операция {seq:03d}",
                    "transition_text": text_val or "Выполнить обработку согласно чертежу.",
                }
            else:
                cop = raw_cop
            to_m = float(cop.get("to_minutes") or 5.0)
            tv_m = float(cop.get("tv_minutes") or 1.5)
            tpz_m = float(cop.get("tpz_minutes") or 15.0)
            tsht = round(to_m + tv_m + to_m * 0.1, 2)
            tsht_k = round(tsht + tpz_m / max(payload.batch_size_default, 1), 2)
            m_id = (
                uuid.UUID(str(cop["machine_resource_id"]))
                if cop.get("machine_resource_id")
                else None
            )
            fx_id = (
                uuid.UUID(str(cop["fixture_resource_id"]))
                if cop.get("fixture_resource_id")
                else None
            )
            kip_id = (
                uuid.UUID(str(cop["measuring_resource_id"]))
                if cop.get("measuring_resource_id")
                else None
            )
            op_name = str(cop.get("name") or f"Операция {seq:03d}")
            tr_text = str(cop.get("transition_text") or "Выполнить обработку согласно чертежу.")
            op = ManufacturingOperation(
                process_plan_id=plan.id,
                sequence_no=seq,
                operation_code=f"{seq:03d}",
                gost_operation_code=cop.get("gost_operation_code") or "4110",
                name=op_name,
                operation_type=cop.get("operation_type") or "milling",
                department_code=cop.get("department_code") or "Ц02",
                worker_grade=int(cop.get("worker_grade") or 4),
                workers_count=1,
                machine_resource_id=m_id,
                fixture_resource_id=fx_id,
                transition_text=f"1. {tr_text}",
                to_minutes=to_m,
                tv_minutes=tv_m,
                tob_minutes=round(to_m * 0.06, 2),
                totd_minutes=round(to_m * 0.04, 2),
                tsht_minutes=tsht,
                tpz_minutes=tpz_m,
                tsht_k_minutes=tsht_k,
                is_subcontracted=bool(cop.get("is_subcontracted", False)),
                subcontract_cost_rub=cop.get("subcontract_cost_rub"),
            )
            db.add(op)
            await db.flush()
            setup = OperationSetup(
                process_plan_id=plan.id,
                operation_id=op.id,
                setup_code="А",
                sequence_no=1,
                basing_description=cop.get("basing_description") or "Базирование по ГОСТ 21495",
                deprived_dof_scheme=cop.get("deprived_dof_scheme") or "3-2-1",
                fixture_resource_id=fx_id,
            )
            db.add(setup)
            await db.flush()
            db.add(
                OperationTransition(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    setup_id=setup.id,
                    transition_no=1,
                    transition_kind="main",
                    text=tr_text,
                    operational_dimension_text=cop.get("operational_dimension_text"),
                    measuring_resource_id=kip_id,
                    to_minutes=to_m,
                )
            )
            if kip_id:
                kip_res = await db.get(ManufacturingResource, kip_id)
                if kip_res:
                    db.add(
                        OperationToolingLink(
                            process_plan_id=plan.id,
                            operation_id=op.id,
                            role="measuring",
                            resource_id=kip_res.id,
                            display_name=kip_res.name,
                            iso_or_gost_code=kip_res.code or kip_res.standard,
                            required_qty_per_batch=1.0,
                            available_qty=1.0,
                            provision_status="in_stock",
                        )
                    )
            for tid_str in cop.get("tooling_item_ids") or []:
                ti = await db.get(ToolingItem, uuid.UUID(str(tid_str)))
                if ti:
                    avail = float(ti.stock_qty_cached or 0.0)
                    prov = (
                        "in_stock"
                        if (ti.availability_source == "in_stock" and avail >= 1.0)
                        else "to_order"
                    )
                    db.add(
                        OperationToolingLink(
                            process_plan_id=plan.id,
                            operation_id=op.id,
                            role="cutting",
                            tooling_item_id=ti.id,
                            display_name=ti.name,
                            iso_or_gost_code=ti.iso_code or ti.gost_standard,
                            required_qty_per_batch=1.0,
                            available_qty=avail,
                            provision_status=prov,
                            estimated_cost_rub=ti.unit_price_rub,
                            supplier_hint=ti.supplier_name_hint or ti.brand,
                        )
                    )
            route_names.append(op_name.split(" (")[0])
            seq += 5
            ops_created += 1
        plan.route_summary = " → ".join(route_names)
    else:
        preset_ops = _ROUTE_PRESETS.get(payload.template_preset or "")
        if preset_ops:
            seq = 5
            for p in preset_ops:
                to_m = float(p["to"])
                tv_m = float(p["tv"])
                tpz_m = float(p["tpz"])
                tsht = round(to_m + tv_m + to_m * 0.1, 2)
                tsht_k = round(tsht + tpz_m / max(payload.batch_size_default, 1), 2)
                op = ManufacturingOperation(
                    process_plan_id=plan.id,
                    sequence_no=seq,
                    operation_code=f"{seq:03d}",
                    gost_operation_code=p["gost"],
                    name=p["name"],
                    operation_type=p["type"],
                    department_code=p["dept"],
                    worker_grade=4,
                    workers_count=1,
                    transition_text=f"1. {p['tr']}",
                    to_minutes=to_m,
                    tv_minutes=tv_m,
                    tob_minutes=round(to_m * 0.06, 2),
                    totd_minutes=round(to_m * 0.04, 2),
                    tsht_minutes=tsht,
                    tpz_minutes=tpz_m,
                    tsht_k_minutes=tsht_k,
                    is_subcontracted=bool(p.get("subcontract", False)),
                    subcontract_cost_rub=p.get("sub_cost"),
                )
                db.add(op)
                await db.flush()
                setup = OperationSetup(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    setup_code="А",
                    sequence_no=1,
                    basing_description="Базирование по ГОСТ 21495",
                    deprived_dof_scheme="3-2-1",
                )
                db.add(setup)
                await db.flush()
                db.add(
                    OperationTransition(
                        process_plan_id=plan.id,
                        operation_id=op.id,
                        setup_id=setup.id,
                        transition_no=1,
                        transition_kind="main",
                        text=p["tr"],
                        to_minutes=to_m,
                    )
                )
                seq += 5
                ops_created += 1
            plan.route_summary = " → ".join(p["name"].split(" (")[0] for p in preset_ops)

    plan_id_val = plan.id
    product_name_val = plan.product_name
    plan_scope_val = plan.plan_scope
    await db.commit()
    if ops_created > 0:
        if payload.auto_equip:
            await auto_equip_process_plan(db, plan_id_val, overwrite=False)
        else:
            await calculate_process_plan_cost(
                db, plan_id_val, batch_size=payload.batch_size_default
            )

    return {
        "id": str(plan_id_val),
        "plan_id": str(plan_id_val),
        "product_name": product_name_val,
        "plan_scope": plan_scope_val,
        "operations_created": ops_created,
    }


@router.post("/process-plans/ai-synthesize-from-drawing")
async def ai_synthesize_process_plan_from_drawing(
    payload: AIDrawingSynthesizeRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.synthesize_tp_from_drawing — Synthesize and persist full ГОСТ ЕСТД TP from drawing_id or chat attachment document_id.

    End-to-end 1-step VLM + LLM CAPP synthesis from a Drawing (or Document).

    1. Reads or reuses 2-pass VLM drawing extraction (ГОСТ 2.104 stamp + surfaces).
    2. If critical fields (material / surfaces) are unreadable and not overridden,
       returns ``status="needs_clarification"`` with interactive questions instead
       of silently inventing "Сталь 45".
    3. Synthesizes full ГОСТ 3.1118/3.1404 route, setups, transitions, regimes,
       and enterprise equipment/fixture/KIP links via ``AITask.ENGINEERING_REASONING``.
    4. When ``commit_plan=True``, persists the complete TechProcess Studio graph
       and returns ``status="created"`` with ``plan_id``.
    """
    from app.db.models import (
        Document,
        Drawing,
        DrawingFeature,
        DrawingStatus,
        FeatureDimension,
        FeatureSurface,
    )
    from app.domain.drawing_process_planner import (
        build_clarification_assessment,
        clean_extracted_material,
        resolve_drawing_vision_analysis,
        synthesize_tp_route_with_ai,
    )
    from app.domain.tool_selection import classify_iso_material
    from app.tasks.drawing_analysis import (
        _safe_dim_type,
        _safe_feature_type,
        _safe_roughness_type,
    )
    from app.tasks.extraction import _SURFACE_TO_FEATURE_TYPE

    if not payload.drawing_id and not payload.document_id:
        raise HTTPException(422, detail="Укажите drawing_id или document_id")

    drawing_load_opts = [
        selectinload(Drawing.features).selectinload(DrawingFeature.dimensions),
        selectinload(Drawing.features).selectinload(DrawingFeature.surfaces),
    ]

    drawing: Drawing | None = None
    doc: Document | None = None

    if payload.drawing_id:
        drawing = (
            (
                await db.execute(
                    select(Drawing)
                    .where(Drawing.id == payload.drawing_id)
                    .options(*drawing_load_opts)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .first()
        )
        if not drawing:
            # Helpful fallback if caller passed a Document UUID in drawing_id
            doc_match = await db.get(Document, payload.drawing_id)
            if doc_match is not None:
                doc = doc_match
            else:
                raise HTTPException(404, detail="Чертёж не найден")
        elif drawing.document_id:
            doc = await db.get(Document, drawing.document_id)

    if drawing is None and (payload.document_id or doc is not None):
        doc_uuid = payload.document_id or (doc.id if doc else None)
        if doc is None and doc_uuid is not None:
            doc = await db.get(Document, doc_uuid)
        if doc is None:
            raise HTTPException(404, detail="Документ чертежа не найден")
        existing = (
            (
                await db.execute(
                    select(Drawing)
                    .where(Drawing.document_id == doc.id)
                    .options(*drawing_load_opts)
                    .order_by(Drawing.created_at.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if existing:
            drawing = existing
        else:
            ext = (
                doc.file_name.rsplit(".", 1)[-1].lower() if "." in (doc.file_name or "") else "png"
            )
            drawing = Drawing(
                document_id=doc.id,
                filename=doc.file_name or "drawing",
                format=ext,
                is_confidential=True,
                status=DrawingStatus.uploaded,
                metadata_={"storage_path": doc.storage_path or "", "from_document": True},
            )
            db.add(drawing)
            await db.flush()
            drawing = await db.get(Drawing, drawing.id, options=drawing_load_opts)

    assert drawing is not None

    analysis, vlm_model, ran_live_vlm = await resolve_drawing_vision_analysis(
        drawing,
        doc,
        force_reanalyze=payload.force_reanalyze,
        user_hint=payload.user_hint,
    )

    if ran_live_vlm:
        drawing.drawing_number = analysis.designation or drawing.drawing_number
        drawing.part_class = analysis.part_class or drawing.part_class
        drawing.drawing_type = drawing.drawing_type or "detail"
        drawing.title_block = {
            **(drawing.title_block or {}),
            "title": analysis.part_name,
            "drawing_number": analysis.designation,
            "material": analysis.material,
            "mass_kg": analysis.mass_kg,
            "scale": analysis.scale,
            "hardness_hrc": analysis.hardness_hrc,
            "general_roughness_ra": analysis.general_roughness_ra,
            "technical_requirements": list(analysis.technical_requirements or []),
        }
        drawing.status = DrawingStatus.analyzed if analysis.material else DrawingStatus.needs_review
        drawing.metadata_ = {
            **(drawing.metadata_ or {}),
            "orientation_applied": analysis.orientation_applied,
            "vlm_model": vlm_model,
            "vlm_analysis": analysis.model_dump(),
        }
        if not drawing.features and analysis.surfaces:
            for idx, surf in enumerate(analysis.surfaces[:60]):
                ftype = _safe_feature_type(_SURFACE_TO_FEATURE_TYPE.get(surf.surface_type, "other"))
                feat = DrawingFeature(
                    drawing_id=drawing.id,
                    feature_type=ftype,
                    name=surf.name or f"Поверхность {idx + 1}",
                    description=surf.gdt_notes or surf.thread_spec,
                    sort_order=idx,
                    confidence=0.88 if analysis.confidence == "high" else 0.75,
                    source_view="full",
                    ai_raw=surf.model_dump(),
                )
                db.add(feat)
                await db.flush()
                if surf.diameter_mm is not None:
                    db.add(
                        FeatureDimension(
                            feature_id=feat.id,
                            dim_type=_safe_dim_type("diameter"),
                            nominal=float(surf.diameter_mm),
                            fit_system=surf.tolerance,
                        )
                    )
                if surf.roughness_ra is not None:
                    db.add(
                        FeatureSurface(
                            feature_id=feat.id,
                            roughness_type=_safe_roughness_type("Ra"),
                            value=float(surf.roughness_ra),
                        )
                    )

    eff_mat = payload.material_override or payload.material
    if eff_mat and eff_mat.strip():
        clean_mat, clean_conf, _ = clean_extracted_material(eff_mat)
        if clean_mat:
            analysis.material = clean_mat
            analysis.material_confidence = clean_conf
            analysis.unreadable_or_missing = [
                f for f in analysis.unreadable_or_missing if f != "material"
            ]
            # Persist confirmed material back onto Drawing title_block
            drawing.title_block = {**(drawing.title_block or {}), "material": clean_mat}
            if drawing.status != DrawingStatus.analyzed:
                drawing.status = DrawingStatus.analyzed

    eff_blank = payload.blank_type_override or payload.blank_type
    if eff_blank and eff_blank.strip():
        analysis.blank_type = eff_blank.strip()

    iso = classify_iso_material(analysis.material, analysis.hardness_hrc)
    clarification = build_clarification_assessment(
        analysis,
        iso,
        batch_size=payload.batch_size,
        blank_type_override=payload.blank_type_override,
    )

    if clarification["needs_clarification"]:
        await db.commit()
        return {
            "status": "needs_clarification",
            "drawing_id": str(drawing.id),
            "vlm_model": vlm_model,
            "drawing_analysis": analysis.model_dump(),
            "missing_fields": clarification["missing_fields"],
            "clarification_questions": clarification["clarification_questions"],
            "inferred_blank_type": clarification["inferred_blank_type"],
        }

    # Load enterprise park & tooling for grounded LLM synthesis
    db_resources = list(
        (
            await db.execute(
                select(ManufacturingResource)
                .where(ManufacturingResource.status != "deleted")
                .limit(120)
            )
        )
        .scalars()
        .all()
    )
    db_tooling = list(
        (await db.execute(select(ToolingItem).where(ToolingItem.status == "active").limit(80)))
        .scalars()
        .all()
    )

    synthesis = await synthesize_tp_route_with_ai(
        analysis,
        iso,
        db_resources,
        db_tooling,
        batch_size=payload.batch_size,
        annual_program_qty=payload.annual_program_qty,
        estd_litera=payload.estd_litera,
        blank_type_override=payload.blank_type_override or clarification["inferred_blank_type"],
        user_hint=payload.user_hint,
    )

    if not payload.commit_plan:
        await db.commit()
        return {
            "status": "preview",
            "drawing_id": str(drawing.id),
            "vlm_model": vlm_model,
            "llm_model": synthesis["llm_model"],
            "synthesis_source": synthesis["synthesis_source"],
            "drawing_analysis": analysis.model_dump(),
            "iso_material": {"group": iso.group, "label": iso.label},
            "product_name": synthesis["product_name"],
            "product_code": synthesis["product_code"],
            "material": analysis.material,
            "blank_type": synthesis["blank_type"],
            "blank_spec": synthesis["blank_spec"],
            "technologist_notes": synthesis["technologist_notes"],
            "operations": synthesis["operations"],
        }

    tp_type = payload.tp_type or ("типовой" if payload.batch_size >= 10 else "единичный")
    ops_data = synthesis["operations"]
    route_names = [op["name"].split(" (")[0] for op in ops_data]
    ai_meta = {
        "vlm_model": vlm_model,
        "llm_model": synthesis["llm_model"],
        "synthesis_source": synthesis["synthesis_source"],
        "surfaces_count": len(analysis.surfaces),
        "iso_group": iso.group,
        "iso_label": iso.label,
        "orientation_applied": analysis.orientation_applied,
        "technologist_notes": synthesis["technologist_notes"],
    }

    plan = ManufacturingProcessPlan(
        product_name=str(synthesis["product_name"] or analysis.part_name or "Деталь по чертежу")[
            :500
        ],
        product_code=str(synthesis["product_code"] or analysis.designation)[:200]
        if (synthesis["product_code"] or analysis.designation)
        else None,
        plan_scope="part",
        tp_type=tp_type[:50],
        estd_litera=payload.estd_litera[:10],
        material=str(analysis.material)[:200] if analysis.material else None,
        blank_type=str(synthesis["blank_type"])[:200] if synthesis.get("blank_type") else None,
        batch_size_default=payload.batch_size,
        annual_program_qty=payload.annual_program_qty,
        drawing_id=drawing.id,
        document_id=drawing.document_id,
        route_summary=" → ".join(route_names)[:500],
        quality_requirements="; ".join(analysis.technical_requirements[:8]) or None,
        status="draft",
        standard_system="ЕСТД",
        created_by=payload.created_by[:100],
        signoffs={"developed_by": payload.created_by, "org_name": "Предприятие"},
        metadata_={"ai_synthesis": ai_meta},
    )
    db.add(plan)
    await db.flush()

    bs = synthesis.get("blank_spec") or {}
    db.add(
        BlankSpec(
            process_plan_id=plan.id,
            blank_type=str(bs.get("blank_type") or synthesis["blank_type"] or "прокат")[:100],
            material_grade=str(bs.get("material_grade") or analysis.material or "")[:200],
            standard_gost=str(bs["standard_gost"])[:100] if bs.get("standard_gost") else None,
            dimensions=bs.get("dimensions"),
            mass_blank_kg=bs.get("mass_blank_kg"),
            mass_part_kg=bs.get("mass_part_kg"),
            utilization_factor=bs.get("utilization_factor"),
            reasoning=synthesis["technologist_notes"][:500]
            if synthesis.get("technologist_notes")
            else None,
        )
    )

    for surf in analysis.surfaces[:40]:
        db.add(
            SurfaceMachiningSpec(
                process_plan_id=plan.id,
                surface_type=str(surf.surface_type)[:50],
                nominal_mm=surf.diameter_mm or surf.length_mm or surf.width_mm,
                roughness_ra=surf.roughness_ra,
                fit_system=str(surf.tolerance)[:50] if surf.tolerance else None,
                machining_method="turning"
                if surf.surface_type
                in {"external_cylinder", "internal_cylinder", "groove", "thread_external"}
                else (
                    "drilling"
                    if surf.surface_type
                    in {"hole", "blind_hole", "through_hole", "thread_internal"}
                    else "milling"
                ),
                machining_stage="finish"
                if (surf.roughness_ra is not None and surf.roughness_ra <= 1.6)
                else "semi-finish",
                confidence=0.88 if analysis.confidence == "high" else 0.75,
            )
        )

    res_by_id = {str(r.id): r for r in db_resources}
    seq = 5
    ops_created = 0
    for op_item in ops_data:
        to_m = float(op_item.get("to_minutes") or 5.0)
        tv_m = float(op_item.get("tv_minutes") or 1.5)
        tpz_m = float(op_item.get("tpz_minutes") or 15.0)
        tsht = round(to_m + tv_m + to_m * 0.1, 2)
        tsht_k = round(tsht + tpz_m / max(payload.batch_size, 1), 2)
        m_id = (
            uuid.UUID(op_item["machine_resource_id"])
            if op_item.get("machine_resource_id")
            else None
        )
        fx_id = (
            uuid.UUID(op_item["fixture_resource_id"])
            if op_item.get("fixture_resource_id")
            else None
        )
        kip_id = (
            uuid.UUID(op_item["measuring_resource_id"])
            if op_item.get("measuring_resource_id")
            else None
        )

        op_row = ManufacturingOperation(
            process_plan_id=plan.id,
            sequence_no=seq,
            operation_code=f"{seq:03d}",
            gost_operation_code=str(op_item.get("gost_operation_code") or "4130")[:20],
            name=str(op_item["name"])[:300],
            operation_type=str(op_item["operation_type"])[:50],
            department_code=str(op_item.get("department_code") or "Ц02")[:30],
            worker_grade=int(op_item.get("worker_grade") or 4),
            workers_count=1,
            machine_resource_id=m_id,
            fixture_resource_id=fx_id,
            setup_description=op_item.get("basing_description"),
            transition_text=op_item.get("transition_text"),
            to_minutes=to_m,
            tv_minutes=tv_m,
            tob_minutes=round(to_m * 0.06, 2),
            totd_minutes=round(to_m * 0.04, 2),
            tsht_minutes=tsht,
            tpz_minutes=tpz_m,
            tsht_k_minutes=tsht_k,
        )
        db.add(op_row)
        await db.flush()

        setup = OperationSetup(
            process_plan_id=plan.id,
            operation_id=op_row.id,
            setup_code="А",
            sequence_no=1,
            basing_description=str(
                op_item.get("basing_description") or "Базирование по ГОСТ 21495"
            )[:500],
            deprived_dof_scheme=str(op_item.get("deprived_dof_scheme") or "3-2-1")[:50],
            fixture_resource_id=fx_id,
        )
        db.add(setup)
        await db.flush()

        transitions_list = op_item.get("transitions") or []
        if not transitions_list:
            transitions_list = [
                {
                    "transition_no": 1,
                    "text": op_item.get("transition_text")
                    or f"Выполнить операцию «{op_item['name']}».",
                    "operational_dimension_text": None,
                    "allowance_mm": None,
                    "cutting_or_process_modes": None,
                    "to_minutes": to_m,
                }
            ]
        for t_idx, tr in enumerate(transitions_list, start=1):
            op_dim = tr.get("operational_dimension_text")
            db.add(
                OperationTransition(
                    process_plan_id=plan.id,
                    operation_id=op_row.id,
                    setup_id=setup.id,
                    transition_no=int(tr.get("transition_no") or t_idx),
                    transition_kind="main",
                    text=str(tr.get("text") or f"Переход {t_idx}"),
                    operational_dimension_text=str(op_dim)[:200] if op_dim else None,
                    allowance_mm=tr.get("allowance_mm"),
                    cutting_or_process_modes=tr.get("cutting_or_process_modes"),
                    measuring_resource_id=kip_id,
                    to_minutes=float(
                        tr.get("to_minutes") or (to_m / max(len(transitions_list), 1))
                    ),
                )
            )

        if kip_id and str(kip_id) in res_by_id:
            kip_res = res_by_id[str(kip_id)]
            db.add(
                OperationToolingLink(
                    process_plan_id=plan.id,
                    operation_id=op_row.id,
                    role="measuring",
                    resource_id=kip_res.id,
                    display_name=kip_res.name,
                    iso_or_gost_code=kip_res.code or kip_res.standard,
                    required_qty_per_batch=1.0,
                    available_qty=1.0,
                    provision_status="in_stock",
                )
            )
        seq += 5
        ops_created += 1

    await log_action(
        db,
        action="tech.ai_synthesize_from_drawing",
        entity_type="process_plan",
        entity_id=plan.id,
        user_id=payload.created_by,
        details={
            "drawing_id": str(drawing.id),
            "vlm_model": vlm_model,
            "llm_model": synthesis["llm_model"],
            "synthesis_source": synthesis["synthesis_source"],
            "operations_created": ops_created,
        },
    )

    plan_id_val = plan.id
    await db.commit()

    if ops_created > 0:
        if payload.auto_equip:
            await auto_equip_process_plan(db, plan_id_val, overwrite=False)
        else:
            await calculate_process_plan_cost(db, plan_id_val, batch_size=payload.batch_size)

    return {
        "status": "created",
        "id": str(plan_id_val),
        "plan_id": str(plan_id_val),
        "drawing_id": str(drawing.id),
        "vlm_model": vlm_model,
        "llm_model": synthesis["llm_model"],
        "synthesis_source": synthesis["synthesis_source"],
        "operations_created": ops_created,
        "surfaces_count": len(analysis.surfaces),
        "technologist_notes": synthesis["technologist_notes"],
    }


@router.get("/process-plans/registry")
async def get_enriched_process_plan_registry(
    q: str | None = Query(None),
    status: str | None = Query(None),
    plan_scope: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Enterprise CAPP Registry with per-plan equipment, fixture, tooling, KIP & readiness metrics."""
    stmt = select(ManufacturingProcessPlan).order_by(ManufacturingProcessPlan.created_at.desc())
    if status:
        stmt = stmt.where(ManufacturingProcessPlan.status == status)
    if plan_scope:
        stmt = stmt.where(ManufacturingProcessPlan.plan_scope == plan_scope)
    plans = (await db.execute(stmt)).scalars().all()
    if q and q.strip():
        needle = q.strip().lower()
        plans = [
            p
            for p in plans
            if needle in (p.product_name or "").lower()
            or needle in (p.product_code or "").lower()
            or needle in (p.material or "").lower()
        ]

    plan_ids = [p.id for p in plans]
    ops_by_plan: dict[uuid.UUID, list[ManufacturingOperation]] = {}
    links_by_plan: dict[uuid.UUID, list[OperationToolingLink]] = {}
    tr_count_by_plan: dict[uuid.UUID, int] = {}
    batch_count_by_plan: dict[uuid.UUID, int] = {}
    child_count_by_plan: dict[uuid.UUID, int] = {}
    res_by_id: dict[uuid.UUID, ManufacturingResource] = {}

    if plan_ids:
        all_ops = (
            (
                await db.execute(
                    select(ManufacturingOperation)
                    .where(ManufacturingOperation.process_plan_id.in_(plan_ids))
                    .order_by(ManufacturingOperation.sequence_no)
                )
            )
            .scalars()
            .all()
        )
        res_ids: set[uuid.UUID] = set()
        for op in all_ops:
            ops_by_plan.setdefault(op.process_plan_id, []).append(op)
            if op.machine_resource_id:
                res_ids.add(op.machine_resource_id)
            if op.fixture_resource_id:
                res_ids.add(op.fixture_resource_id)

        if res_ids:
            for r in (
                (
                    await db.execute(
                        select(ManufacturingResource).where(ManufacturingResource.id.in_(res_ids))
                    )
                )
                .scalars()
                .all()
            ):
                res_by_id[r.id] = r

        all_links = (
            (
                await db.execute(
                    select(OperationToolingLink).where(
                        OperationToolingLink.process_plan_id.in_(plan_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for lnk in all_links:
            links_by_plan.setdefault(lnk.process_plan_id, []).append(lnk)

        all_trs = (
            (
                await db.execute(
                    select(OperationTransition.process_plan_id).where(
                        OperationTransition.process_plan_id.in_(plan_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for pid in all_trs:
            tr_count_by_plan[pid] = tr_count_by_plan.get(pid, 0) + 1

        all_batches = (
            (
                await db.execute(
                    select(ProductionRouteBatch.process_plan_id).where(
                        ProductionRouteBatch.process_plan_id.in_(plan_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for pid in all_batches:
            batch_count_by_plan[pid] = batch_count_by_plan.get(pid, 0) + 1

        cnc_count_by_plan: dict[uuid.UUID, int] = {}
        all_cncs = (
            (
                await db.execute(
                    select(OperationCncProgram.process_plan_id).where(
                        OperationCncProgram.process_plan_id.in_(plan_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for pid in all_cncs:
            cnc_count_by_plan[pid] = cnc_count_by_plan.get(pid, 0) + 1
    else:
        cnc_count_by_plan = {}

        for p in plans:
            if p.parent_plan_id:
                child_count_by_plan[p.parent_plan_id] = (
                    child_count_by_plan.get(p.parent_plan_id, 0) + 1
                )

    items: list[dict[str, Any]] = []
    for p in plans:
        p_ops = ops_by_plan.get(p.id, [])
        p_links = links_by_plan.get(p.id, [])
        non_sub_ops = [o for o in p_ops if not o.is_subcontracted]
        machines_bound = sum(1 for o in non_sub_ops if o.machine_resource_id is not None)
        fixtures_bound = sum(1 for o in non_sub_ops if o.fixture_resource_id is not None)
        cutting_links = [lnk for lnk in p_links if lnk.role in {"cutting", "auxiliary"}]
        kip_links = [lnk for lnk in p_links if lnk.role == "measuring"]
        in_stock_cnt = sum(1 for lnk in cutting_links if lnk.provision_status == "in_stock")
        to_order_cnt = sum(1 for lnk in cutting_links if lnk.provision_status != "in_stock")
        tr_cnt = tr_count_by_plan.get(p.id, 0)

        # Compute 6-point engineering readiness percentage
        checks = [
            bool(p.material or p.blank_type),
            len(p_ops) > 0,
            len(non_sub_ops) > 0 and machines_bound >= max(1, int(len(non_sub_ops) * 0.6)),
            fixtures_bound > 0,
            tr_cnt > 0 and (len(cutting_links) > 0 or len(kip_links) > 0),
            p.normcontrol_status == "passed",
        ]
        readiness_pct = round(sum(1 for c in checks if c) / len(checks) * 100)

        # Deduplicated preview of linked machines & fixtures
        seen_m: set[uuid.UUID] = set()
        linked_machines: list[dict[str, Any]] = []
        seen_f: set[uuid.UUID] = set()
        linked_fixtures: list[dict[str, Any]] = []
        for o in p_ops:
            if o.machine_resource_id and o.machine_resource_id not in seen_m:
                seen_m.add(o.machine_resource_id)
                mr = res_by_id.get(o.machine_resource_id)
                if mr:
                    linked_machines.append({"id": str(mr.id), "code": mr.code, "name": mr.name})
            if o.fixture_resource_id and o.fixture_resource_id not in seen_f:
                seen_f.add(o.fixture_resource_id)
                fr = res_by_id.get(o.fixture_resource_id)
                if fr:
                    linked_fixtures.append({"id": str(fr.id), "code": fr.code, "name": fr.name})

        route_codes: list[str] = []
        for o in p_ops:
            dc = o.department_code or "Ц02"
            if not route_codes or route_codes[-1] != dc:
                route_codes.append(dc)

        items.append(
            {
                "id": str(p.id),
                "product_name": p.product_name,
                "product_code": p.product_code,
                "version": p.version,
                "status": p.status,
                "tp_type": p.tp_type,
                "plan_scope": p.plan_scope or "part",
                "estd_litera": p.estd_litera or "П",
                "standard_system": p.standard_system,
                "material": p.material,
                "blank_type": p.blank_type,
                "route_summary": p.route_summary,
                "route_codes": route_codes,
                "normcontrol_status": p.normcontrol_status,
                "total_norm_minutes": p.total_norm_minutes,
                "planned_unit_cost_rub": p.planned_unit_cost_rub,
                "parent_plan_id": str(p.parent_plan_id) if p.parent_plan_id else None,
                "bom_id": str(p.bom_id) if p.bom_id else None,
                "drawing_id": str(p.drawing_id) if p.drawing_id else None,
                "created_by": p.created_by,
                "created_at": p.created_at.isoformat(),
                "operations_count": len(p_ops),
                "non_subcontract_ops_count": len(non_sub_ops),
                "machines_bound_count": machines_bound,
                "fixtures_bound_count": fixtures_bound,
                "tooling_in_stock_count": in_stock_cnt,
                "tooling_to_order_count": to_order_cnt,
                "kip_bound_count": len(kip_links),
                "transitions_count": tr_cnt,
                "batches_count": batch_count_by_plan.get(p.id, 0),
                "cnc_programs_count": cnc_count_by_plan.get(p.id, 0),
                "child_plans_count": child_count_by_plan.get(p.id, 0),
                "linked_machines": linked_machines,
                "linked_fixtures": linked_fixtures,
                "readiness_pct": readiness_pct,
            }
        )

    avg_readiness = round(sum(i["readiness_pct"] for i in items) / len(items)) if items else 0
    return {
        "items": items,
        "total": len(items),
        "summary": {
            "total": len(items),
            "parts": sum(1 for i in items if i["plan_scope"] == "part"),
            "assemblies": sum(
                1
                for i in items
                if i["plan_scope"] in {"assembly", "welded_assembly", "subassembly"}
            ),
            "avg_readiness_pct": avg_readiness,
            "ready_for_shop": sum(1 for i in items if i["readiness_pct"] >= 80),
        },
    }


@router.post("/process-plans/{plan_id}/auto-equip")
async def trigger_auto_equip_process_plan(
    plan_id: uuid.UUID,
    payload: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.auto_equip_tp — Auto-match and bind enterprise machines, fixtures, cutting tools, and KIP to a process plan."""
    overwrite = bool((payload or {}).get("overwrite", False))
    res = await auto_equip_process_plan(db, plan_id, overwrite=overwrite)
    if res.get("error") == "plan_not_found":
        raise HTTPException(404, detail="Техпроцесс не найден")
    return res


@router.post("/process-plans/generate-from-bom", status_code=201)
async def generate_tp_from_bom(
    payload: GenerateFromBomRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.generate_tp_from_bom — Auto-generate ГОСТ ЕСТД Assembly / Welded Assembly TP from BOM."""
    bom = (
        await db.execute(
            select(BOM).where(BOM.id == payload.bom_id).options(selectinload(BOM.lines))
        )
    ).scalar_one_or_none()
    if not bom:
        raise HTTPException(404, detail="Спецификация (BOM) не найдена")

    result = await generate_assembly_process_plan(
        db,
        bom=bom,
        is_welded=payload.is_welded,
        batch_size=payload.batch_size,
        created_by=payload.created_by,
        generate_child_part_plans=payload.generate_child_part_plans,
    )
    await db.commit()
    await auto_equip_process_plan(db, uuid.UUID(result["process_plan_id"]), overwrite=False)
    cost = await calculate_process_plan_cost(
        db, uuid.UUID(result["process_plan_id"]), batch_size=payload.batch_size
    )
    result["cost_summary"] = cost
    return result


@router.post("/process-plans/{plan_id}/clone", status_code=201)
async def clone_process_plan(
    plan_id: uuid.UUID,
    payload: ClonePlanRequest,
    db: AsyncSession = Depends(get_db),
):
    """Clone an existing TP as analog or issue a new revision (Change Notice ИИ + ГОСТ litera)."""
    src = await db.get(
        ManufacturingProcessPlan,
        plan_id,
        options=[selectinload(ManufacturingProcessPlan.operations)],
    )
    if not src:
        raise HTTPException(404, detail="Исходный техпроцесс не найден")

    next_ver = payload.new_version or f"{src.version}.1"
    clone = ManufacturingProcessPlan(
        document_id=src.document_id,
        bom_id=src.bom_id,
        drawing_id=src.drawing_id,
        engineering_revision_id=src.engineering_revision_id,
        parent_plan_id=src.parent_plan_id,
        product_name=payload.new_product_name or f"{src.product_name} (копия)",
        product_code=payload.new_product_code or src.product_code,
        version=next_ver,
        status="draft",
        standard_system=src.standard_system,
        tp_type=src.tp_type,
        plan_scope=src.plan_scope,
        estd_litera=payload.estd_litera or src.estd_litera,
        change_notice_number=payload.change_notice_number,
        supersedes_plan_id=src.id if payload.is_revision_superseding else None,
        batch_size_default=src.batch_size_default,
        annual_program_qty=src.annual_program_qty,
        route_summary=src.route_summary,
        material=src.material,
        blank_type=src.blank_type,
        quality_requirements=src.quality_requirements,
        created_by=payload.created_by,
        signoffs=src.signoffs,
    )
    db.add(clone)
    await db.flush()

    op_id_map: dict[uuid.UUID, uuid.UUID] = {}
    for op in sorted(src.operations, key=lambda o: o.sequence_no):
        new_op = ManufacturingOperation(
            process_plan_id=clone.id,
            sequence_no=op.sequence_no,
            operation_code=op.operation_code,
            gost_operation_code=op.gost_operation_code,
            name=op.name,
            operation_type=op.operation_type,
            machine_resource_id=op.machine_resource_id,
            tool_resource_id=op.tool_resource_id,
            fixture_resource_id=op.fixture_resource_id,
            setup_description=op.setup_description,
            transition_text=op.transition_text,
            cutting_parameters=op.cutting_parameters,
            control_requirements=op.control_requirements,
            safety_requirements=op.safety_requirements,
            department_code=op.department_code,
            section_code=op.section_code,
            workplace_code=op.workplace_code,
            profession_code=op.profession_code,
            profession_name=op.profession_name,
            worker_grade=op.worker_grade,
            workers_count=op.workers_count,
            to_minutes=op.to_minutes,
            tv_minutes=op.tv_minutes,
            tob_minutes=op.tob_minutes,
            totd_minutes=op.totd_minutes,
            tsht_minutes=op.tsht_minutes,
            tpz_minutes=op.tpz_minutes,
            tsht_k_minutes=op.tsht_k_minutes,
            is_subcontracted=op.is_subcontracted,
            subcontractor_name=op.subcontractor_name,
            subcontract_cost_rub=op.subcontract_cost_rub,
            subcontract_lead_days=op.subcontract_lead_days,
        )
        db.add(new_op)
        await db.flush()
        op_id_map[op.id] = new_op.id

    # Copy transitions
    src_transitions = (
        (
            await db.execute(
                select(OperationTransition).where(OperationTransition.process_plan_id == src.id)
            )
        )
        .scalars()
        .all()
    )
    for tr in src_transitions:
        mapped_op = op_id_map.get(tr.operation_id)
        if not mapped_op:
            continue
        db.add(
            OperationTransition(
                process_plan_id=clone.id,
                operation_id=mapped_op,
                transition_no=tr.transition_no,
                transition_kind=tr.transition_kind,
                text=tr.text,
                operational_dimension_text=tr.operational_dimension_text,
                allowance_mm=tr.allowance_mm,
                tooling_item_id=tr.tooling_item_id,
                tool_assembly_id=tr.tool_assembly_id,
                cutting_or_process_modes=tr.cutting_or_process_modes,
                to_minutes=tr.to_minutes,
                tv_minutes=tr.tv_minutes,
                notes=tr.notes,
            )
        )

    if payload.is_revision_superseding:
        src.status = "obsolete"

    await db.commit()
    return {"id": str(clone.id), "version": clone.version, "estd_litera": clone.estd_litera}


# ── Hydrated TechProcess Studio Payload ──────────────────────────────────────


@router.get("/process-plans/{plan_id}/studio")
async def get_process_plan_studio(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Single-roundtrip hydrated state for TechProcess Studio UI."""
    plan = await db.get(
        ManufacturingProcessPlan,
        plan_id,
        options=[selectinload(ManufacturingProcessPlan.operations)],
    )
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")

    setups = (
        (
            await db.execute(
                select(OperationSetup)
                .where(OperationSetup.process_plan_id == plan_id)
                .order_by(OperationSetup.sequence_no)
            )
        )
        .scalars()
        .all()
    )
    transitions = (
        (
            await db.execute(
                select(OperationTransition)
                .where(OperationTransition.process_plan_id == plan_id)
                .order_by(OperationTransition.transition_no)
            )
        )
        .scalars()
        .all()
    )
    tooling_links = (
        (
            await db.execute(
                select(OperationToolingLink).where(OperationToolingLink.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    bom_allocs = (
        (
            await db.execute(
                select(OperationBomAllocation).where(
                    OperationBomAllocation.process_plan_id == plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    aux_mats = (
        (
            await db.execute(
                select(OperationAuxiliaryMaterial).where(
                    OperationAuxiliaryMaterial.process_plan_id == plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    sketches = (
        (
            await db.execute(
                select(OperationSketch).where(OperationSketch.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    cnc_programs = (
        (
            await db.execute(
                select(OperationCncProgram).where(OperationCncProgram.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    batches = (
        (
            await db.execute(
                select(ProductionRouteBatch)
                .where(ProductionRouteBatch.process_plan_id == plan_id)
                .options(selectinload(ProductionRouteBatch.step_logs))
                .order_by(ProductionRouteBatch.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    child_plans = (
        (
            await db.execute(
                select(ManufacturingProcessPlan).where(
                    ManufacturingProcessPlan.parent_plan_id == plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    blank = (
        await db.execute(select(BlankSpec).where(BlankSpec.process_plan_id == plan_id))
    ).scalar_one_or_none()
    coverage = await check_bom_allocation_coverage(db, plan_id)

    ops_sorted = sorted(plan.operations, key=lambda o: o.sequence_no)
    # Batch lookup referenced equipment/fixtures so Studio & ГОСТ PDF render human-readable names & tapers
    ref_res_ids: set[uuid.UUID] = set()
    for o in ops_sorted:
        if o.machine_resource_id:
            ref_res_ids.add(o.machine_resource_id)
        if o.fixture_resource_id:
            ref_res_ids.add(o.fixture_resource_id)
    res_map: dict[uuid.UUID, ManufacturingResource] = {}
    if ref_res_ids:
        for r in (
            (
                await db.execute(
                    select(ManufacturingResource).where(ManufacturingResource.id.in_(ref_res_ids))
                )
            )
            .scalars()
            .all()
        ):
            res_map[r.id] = r

    non_sub_ops = [o for o in ops_sorted if not o.is_subcontracted]
    machines_bound = sum(1 for o in non_sub_ops if o.machine_resource_id is not None)
    fixtures_bound = sum(1 for o in non_sub_ops if o.fixture_resource_id is not None)
    cutting_cnt = sum(1 for lnk in tooling_links if lnk.role in {"cutting", "auxiliary"})
    kip_cnt = sum(1 for lnk in tooling_links if lnk.role == "measuring")
    readiness_stages = [
        {
            "key": "header",
            "title": "Паспорт и заготовка",
            "done": bool(plan.material or plan.blank_type or blank),
            "detail": plan.material or "Не указан материал",
        },
        {
            "key": "route",
            "title": "Маршрут операций (МК)",
            "done": len(ops_sorted) > 0,
            "detail": f"{len(ops_sorted)} опер.",
        },
        {
            "key": "equipment",
            "title": "Станки, оснастка и уставы",
            "done": len(non_sub_ops) > 0
            and machines_bound == len(non_sub_ops)
            and fixtures_bound > 0,
            "detail": f"Станки {machines_bound}/{len(non_sub_ops)} • Оснастка {fixtures_bound}/{len(non_sub_ops)}",
        },
        {
            "key": "transitions",
            "title": "Переходы и режимы (ОК)",
            "done": len(transitions) >= max(1, len(ops_sorted)),
            "detail": f"{len(transitions)} перех.",
        },
        {
            "key": "tooling",
            "title": "Инструмент и КИП (ВО)",
            "done": cutting_cnt > 0 or kip_cnt > 0,
            "detail": f"Инстр. {cutting_cnt} • КИП {kip_cnt}",
        },
        {
            "key": "normcontrol",
            "title": "Себестоимость и НК",
            "done": plan.normcontrol_status == "passed" and (plan.planned_unit_cost_rub or 0) > 0,
            "detail": "НК пройден" if plan.normcontrol_status == "passed" else "Требуется НК",
        },
        {
            "key": "release",
            "title": "ЕСТД и выпуск МСЛ",
            "done": len(batches) > 0,
            "detail": f"Партий: {len(batches)}",
        },
    ]
    readiness_pct = round(
        sum(1 for s in readiness_stages if s["done"]) / len(readiness_stages) * 100
    )

    return {
        "readiness": {
            "pct": readiness_pct,
            "stages": readiness_stages,
        },
        "plan": {
            "id": str(plan.id),
            "product_name": plan.product_name,
            "product_code": plan.product_code,
            "version": plan.version,
            "status": plan.status,
            "tp_type": plan.tp_type,
            "plan_scope": plan.plan_scope,
            "estd_litera": plan.estd_litera,
            "change_notice_number": plan.change_notice_number,
            "batch_size_default": plan.batch_size_default,
            "annual_program_qty": plan.annual_program_qty,
            "standard_system": plan.standard_system,
            "material": plan.material,
            "blank_type": plan.blank_type,
            "route_summary": plan.route_summary,
            "quality_requirements": plan.quality_requirements,
            "normcontrol_status": plan.normcontrol_status,
            "total_norm_minutes": plan.total_norm_minutes,
            "planned_unit_cost_rub": plan.planned_unit_cost_rub,
            "cost_summary": plan.cost_summary,
            "signoffs": plan.signoffs or {},
            "drawing_id": str(plan.drawing_id) if plan.drawing_id else None,
            "bom_id": str(plan.bom_id) if plan.bom_id else None,
            "parent_plan_id": str(plan.parent_plan_id) if plan.parent_plan_id else None,
            "created_by": plan.created_by,
            "approved_by": plan.approved_by,
            "approved_at": plan.approved_at.isoformat() if plan.approved_at else None,
            "created_at": plan.created_at.isoformat(),
            "ai_synthesis": (plan.metadata_ or {}).get("ai_synthesis"),
        },
        "blank_spec": {
            "id": str(blank.id),
            "blank_type": blank.blank_type,
            "material_grade": blank.material_grade,
            "standard_gost": blank.standard_gost,
            "dimensions": blank.dimensions,
            "mass_blank_kg": blank.mass_blank_kg,
            "mass_part_kg": blank.mass_part_kg,
            "utilization_factor": blank.utilization_factor,
        }
        if blank
        else None,
        "operations": [
            {
                "id": str(op.id),
                "sequence_no": op.sequence_no,
                "operation_code": op.operation_code,
                "gost_operation_code": op.gost_operation_code,
                "name": op.name,
                "operation_type": op.operation_type,
                "department_code": op.department_code,
                "section_code": op.section_code,
                "workplace_code": op.workplace_code,
                "profession_code": op.profession_code,
                "profession_name": op.profession_name,
                "worker_grade": op.worker_grade,
                "workers_count": op.workers_count,
                "machine_resource_id": str(op.machine_resource_id)
                if op.machine_resource_id
                else None,
                "machine_name": res_map[op.machine_resource_id].name
                if op.machine_resource_id in res_map
                else None,
                "machine_code": res_map[op.machine_resource_id].code
                if op.machine_resource_id in res_map
                else None,
                "machine_taper": (
                    (res_map[op.machine_resource_id].machine_passport or {}).get("spindle_taper")
                    or (res_map[op.machine_resource_id].machine_passport or {}).get(
                        "turret_interface"
                    )
                )
                if op.machine_resource_id in res_map
                else None,
                "fixture_resource_id": str(op.fixture_resource_id)
                if op.fixture_resource_id
                else None,
                "fixture_name": res_map[op.fixture_resource_id].name
                if op.fixture_resource_id in res_map
                else None,
                "fixture_code": res_map[op.fixture_resource_id].code
                if op.fixture_resource_id in res_map
                else None,
                "setup_description": op.setup_description,
                "transition_text": op.transition_text,
                "cutting_parameters": op.cutting_parameters,
                "control_requirements": op.control_requirements,
                "safety_requirements": op.safety_requirements,
                "to_minutes": op.to_minutes,
                "tv_minutes": op.tv_minutes,
                "tob_minutes": op.tob_minutes,
                "totd_minutes": op.totd_minutes,
                "tsht_minutes": op.tsht_minutes,
                "tpz_minutes": op.tpz_minutes,
                "tsht_k_minutes": op.tsht_k_minutes,
                "is_subcontracted": op.is_subcontracted,
                "subcontractor_name": op.subcontractor_name,
                "subcontract_cost_rub": op.subcontract_cost_rub,
                "subcontract_lead_days": op.subcontract_lead_days,
            }
            for op in ops_sorted
        ],
        "setups": [
            {
                "id": str(s.id),
                "operation_id": str(s.operation_id),
                "setup_code": s.setup_code,
                "sequence_no": s.sequence_no,
                "basing_description": s.basing_description,
                "deprived_dof_scheme": s.deprived_dof_scheme,
                "fixture_resource_id": str(s.fixture_resource_id)
                if s.fixture_resource_id
                else None,
                "fixture_name_override": s.fixture_name_override,
                "clamping_force_note": s.clamping_force_note,
            }
            for s in setups
        ],
        "transitions": [
            {
                "id": str(t.id),
                "operation_id": str(t.operation_id),
                "setup_id": str(t.setup_id) if t.setup_id else None,
                "transition_no": t.transition_no,
                "transition_kind": t.transition_kind,
                "text": t.text,
                "operational_dimension_text": t.operational_dimension_text,
                "allowance_mm": t.allowance_mm,
                "tooling_item_id": str(t.tooling_item_id) if t.tooling_item_id else None,
                "tool_assembly_id": str(t.tool_assembly_id) if t.tool_assembly_id else None,
                "measuring_resource_id": str(t.measuring_resource_id)
                if t.measuring_resource_id
                else None,
                "cutting_or_process_modes": t.cutting_or_process_modes,
                "to_minutes": t.to_minutes,
                "tv_minutes": t.tv_minutes,
                "notes": t.notes,
            }
            for t in transitions
        ],
        "tooling_links": [
            {
                "id": str(tl.id),
                "operation_id": str(tl.operation_id),
                "transition_id": str(tl.transition_id) if tl.transition_id else None,
                "role": tl.role,
                "tooling_item_id": str(tl.tooling_item_id) if tl.tooling_item_id else None,
                "tool_assembly_id": str(tl.tool_assembly_id) if tl.tool_assembly_id else None,
                "resource_id": str(tl.resource_id) if tl.resource_id else None,
                "display_name": tl.display_name,
                "iso_or_gost_code": tl.iso_or_gost_code,
                "required_qty_per_batch": tl.required_qty_per_batch,
                "available_qty": tl.available_qty,
                "provision_status": tl.provision_status,
                "estimated_cost_rub": tl.estimated_cost_rub,
                "supplier_hint": tl.supplier_hint,
            }
            for tl in tooling_links
        ],
        "bom_allocations": [
            {
                "id": str(a.id),
                "operation_id": str(a.operation_id),
                "bom_line_id": str(a.bom_line_id) if a.bom_line_id else None,
                "position_label": a.position_label,
                "component_designation": a.component_designation,
                "component_name": a.component_name,
                "quantity_allocated": a.quantity_allocated,
                "unit": a.unit,
                "fastening_torque_nm": a.fastening_torque_nm,
                "thread_locker_spec": a.thread_locker_spec,
                "notes": a.notes,
            }
            for a in bom_allocs
        ],
        "bom_coverage": coverage,
        "aux_materials": [
            {
                "id": str(m.id),
                "operation_id": str(m.operation_id),
                "name": m.name,
                "gost_or_brand": m.gost_or_brand,
                "category": m.category,
                "norm_qty_per_unit": m.norm_qty_per_unit,
                "unit": m.unit,
                "unit_price_rub": m.unit_price_rub,
            }
            for m in aux_mats
        ],
        "sketches": [
            {
                "id": str(sk.id),
                "operation_id": str(sk.operation_id),
                "title": sk.title,
                "annotations_json": sk.annotations_json,
                "rendered_svg": sk.rendered_svg,
            }
            for sk in sketches
        ],
        "cnc_programs": [
            {
                "id": str(cp.id),
                "operation_id": str(cp.operation_id),
                "program_number": cp.program_number,
                "cnc_controller": cp.cnc_controller,
                "postprocessor_name": cp.postprocessor_name,
                "gcode_preview": cp.gcode_preview,
                "cycle_time_minutes": cp.cycle_time_minutes,
                "tool_offset_table": cp.tool_offset_table or [],
                "status": cp.status,
            }
            for cp in cnc_programs
        ],
        "child_plans": [
            {
                "id": str(c.id),
                "product_name": c.product_name,
                "product_code": c.product_code,
                "status": c.status,
                "planned_unit_cost_rub": c.planned_unit_cost_rub,
            }
            for c in child_plans
        ],
        "batches": [
            {
                "id": str(b.id),
                "batch_number": b.batch_number,
                "qr_token": b.qr_token,
                "order_code": b.order_code,
                "batch_qty": b.batch_qty,
                "good_qty_current": b.good_qty_current,
                "scrap_qty_total": b.scrap_qty_total,
                "status": b.status,
                "released_at": b.released_at.isoformat() if b.released_at else None,
            }
            for b in batches
        ],
    }


@router.patch("/process-plans/{plan_id}")
async def update_process_plan_header(
    plan_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Update process plan header fields (litera, batch size, material, signoffs, scope)."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")
    allowed = {
        "product_name",
        "product_code",
        "plan_scope",
        "tp_type",
        "estd_litera",
        "change_notice_number",
        "batch_size_default",
        "annual_program_qty",
        "material",
        "blank_type",
        "route_summary",
        "quality_requirements",
        "signoffs",
    }
    for k, v in payload.items():
        if k in allowed:
            setattr(plan, k, v)
    await db.commit()
    return {"status": "ok", "id": str(plan.id)}


# ── Process Plan & Operation Safe Cascade Deletions ──────────────────────────


async def _delete_process_plan_cascade(db: AsyncSession, plan_id: uuid.UUID) -> bool:
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        return False

    # Clear self-references and nullable external links first
    await db.execute(
        update(ManufacturingProcessPlan)
        .where(ManufacturingProcessPlan.parent_plan_id == plan_id)
        .values(parent_plan_id=None)
    )
    await db.execute(
        update(ManufacturingProcessPlan)
        .where(ManufacturingProcessPlan.supersedes_plan_id == plan_id)
        .values(supersedes_plan_id=None)
    )
    await db.execute(
        update(OperationBomAllocation)
        .where(OperationBomAllocation.child_process_plan_id == plan_id)
        .values(child_process_plan_id=None)
    )
    await db.execute(
        update(TechnologyCorrection)
        .where(TechnologyCorrection.process_plan_id == plan_id)
        .values(process_plan_id=None, operation_id=None)
    )

    # Delete child tables in safe dependency order (covers non-CASCADE legacy FKs)
    for model in (
        OperationTransition,
        OperationToolingLink,
        OperationBomAllocation,
        OperationAuxiliaryMaterial,
        OperationSketch,
        OperationCncProgram,
        OperationSetup,
        ProductionBatchStepLog,
        ProductionRouteBatch,
        SurfaceMachiningSpec,
        BlankSpec,
        GostFormData,
        NormControlCheck,
        ManufacturingNormEstimate,
        ManufacturingCheckResult,
        DrawingTPLink,
        ManufacturingOperation,
    ):
        await db.execute(delete(model).where(model.process_plan_id == plan_id))

    await db.execute(delete(ManufacturingProcessPlan).where(ManufacturingProcessPlan.id == plan_id))
    return True


@router.delete("/process-plans/{plan_id}")
async def delete_process_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Safely delete a Process Plan and all its dependent operations, cards, CNC programs & batches."""
    deleted = await _delete_process_plan_cascade(db, plan_id)
    if not deleted:
        raise HTTPException(404, detail="Техпроцесс не найден")
    await log_action(
        db,
        action="technology.delete_process_plan",
        entity_type="manufacturing_process_plan",
        entity_id=plan_id,
        details={},
    )
    await db.commit()
    return {"status": "deleted", "id": str(plan_id)}


@router.post("/process-plans/bulk-delete")
async def bulk_delete_process_plans(
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Bulk-delete multiple Process Plans safely."""
    raw_ids = payload.get("plan_ids") or []
    deleted_count = 0
    for pid_str in raw_ids:
        try:
            pid = uuid.UUID(str(pid_str))
        except ValueError:
            continue
        if await _delete_process_plan_cascade(db, pid):
            deleted_count += 1
    await db.commit()
    return {"status": "deleted", "deleted_count": deleted_count}


@router.delete("/operations/{operation_id}")
async def delete_operation(operation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    plan_id = op.process_plan_id
    # Clear non-CASCADE legacy references to operation_id before deleting
    for model in (
        ManufacturingNormEstimate,
        ManufacturingCheckResult,
        TechnologyCorrection,
        SurfaceMachiningSpec,
        GostFormData,
        NormControlCheck,
    ):
        await db.execute(
            update(model).where(model.operation_id == operation_id).values(operation_id=None)
        )
    await db.delete(op)
    await db.commit()
    return {"status": "deleted", "id": str(operation_id), "process_plan_id": str(plan_id)}


@router.delete("/aux-materials/{aux_id}")
async def delete_aux_material(aux_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    row = await db.get(OperationAuxiliaryMaterial, aux_id)
    if not row:
        raise HTTPException(404, detail="Вспомогательный материал не найден")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "id": str(aux_id)}


@router.delete("/sketches/{sketch_id}")
async def delete_operation_sketch(sketch_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    row = await db.get(OperationSketch, sketch_id)
    if not row:
        raise HTTPException(404, detail="Эскиз операции не найден")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "id": str(sketch_id)}


@router.delete("/batches/{batch_id}")
async def delete_route_batch(batch_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    row = await db.get(ProductionRouteBatch, batch_id)
    if not row:
        raise HTTPException(404, detail="Партия МСЛ не найдена")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "id": str(batch_id)}


@router.post("/process-plans/{plan_id}/operations/reorder")
async def reorder_operations(
    plan_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Reorder operations with ГОСТ step-5 numbering (005, 010, 015...)."""
    ordered_ids = payload.get("operation_ids") or []
    ops = (
        (
            await db.execute(
                select(ManufacturingOperation).where(
                    ManufacturingOperation.process_plan_id == plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {str(o.id): o for o in ops}
    seq = 5
    for oid in ordered_ids:
        op = by_id.get(str(oid))
        if op:
            op.sequence_no = seq
            op.operation_code = f"{seq:03d}"
            seq += 5
    await db.commit()
    return {"status": "ok", "reordered": len(ordered_ids)}


@router.patch("/operations/{operation_id}/extended")
async def update_operation_extended(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.operation_update — Update operation equipment, norms, transitions, and CAPP attributes."""
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    allowed = {
        "name",
        "operation_code",
        "gost_operation_code",
        "operation_type",
        "department_code",
        "section_code",
        "workplace_code",
        "profession_code",
        "profession_name",
        "worker_grade",
        "workers_count",
        "machine_resource_id",
        "fixture_resource_id",
        "setup_description",
        "transition_text",
        "control_requirements",
        "safety_requirements",
        "to_minutes",
        "tv_minutes",
        "tpz_minutes",
        "tsht_minutes",
        "tsht_k_minutes",
        "is_subcontracted",
        "subcontractor_name",
        "subcontract_cost_rub",
        "subcontract_lead_days",
    }
    for k, v in payload.items():
        if k not in allowed:
            continue
        if k in {"machine_resource_id", "fixture_resource_id"} and isinstance(v, str):
            v = uuid.UUID(v) if v else None
        setattr(op, k, v)

    # Recompute derived tsht / tsht_k if base times updated
    if any(k in payload for k in ("to_minutes", "tv_minutes", "tpz_minutes")):
        plan = await db.get(ManufacturingProcessPlan, op.process_plan_id)
        n_batch = max(1, int(plan.batch_size_default if plan else 10))
        to_m = float(op.to_minutes or 0.0)
        tv_m = float(op.tv_minutes or 0.0)
        tpz_m = float(op.tpz_minutes or 0.0)
        op.tob_minutes = round(to_m * 0.06, 2)
        op.totd_minutes = round(to_m * 0.04, 2)
        op.tsht_minutes = round(to_m + tv_m + op.tob_minutes + op.totd_minutes, 2)
        op.tsht_k_minutes = round(op.tsht_minutes + tpz_m / n_batch, 2)

    await db.commit()
    return {"status": "ok", "id": str(op.id), "tsht_k_minutes": op.tsht_k_minutes}


# ── Setups, Transitions, Tooling, BOM Allocations, Aux, Sketches, CNC ────────


@router.post("/operations/{operation_id}/setups", status_code=201)
async def add_operation_setup(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    setup = OperationSetup(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        setup_code=str(payload.get("setup_code") or "А"),
        sequence_no=int(payload.get("sequence_no") or 1),
        basing_description=payload.get("basing_description"),
        deprived_dof_scheme=payload.get("deprived_dof_scheme") or "3-2-1",
        fixture_resource_id=uuid.UUID(payload["fixture_resource_id"])
        if payload.get("fixture_resource_id")
        else None,
        fixture_name_override=payload.get("fixture_name_override"),
        clamping_force_note=payload.get("clamping_force_note"),
    )
    db.add(setup)
    await db.commit()
    return {"id": str(setup.id), "setup_code": setup.setup_code}


@router.patch("/setups/{setup_id}")
async def update_operation_setup(
    setup_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    setup = await db.get(OperationSetup, setup_id)
    if not setup:
        raise HTTPException(404, detail="Установ не найден")
    for k in (
        "setup_code",
        "basing_description",
        "deprived_dof_scheme",
        "fixture_name_override",
        "clamping_force_note",
    ):
        if k in payload:
            setattr(setup, k, payload[k])
    if "fixture_resource_id" in payload:
        val = payload["fixture_resource_id"]
        setup.fixture_resource_id = uuid.UUID(str(val)) if val else None
    await db.commit()
    return {"status": "ok", "id": str(setup.id)}


@router.delete("/setups/{setup_id}")
async def delete_operation_setup(setup_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    setup = await db.get(OperationSetup, setup_id)
    if not setup:
        raise HTTPException(404, detail="Установ не найден")
    await db.delete(setup)
    await db.commit()
    return {"status": "deleted"}


@router.post("/operations/{operation_id}/transitions", status_code=201)
async def add_operation_transition(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    existing = (
        (
            await db.execute(
                select(OperationTransition).where(OperationTransition.operation_id == operation_id)
            )
        )
        .scalars()
        .all()
    )
    tr = OperationTransition(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        setup_id=uuid.UUID(payload["setup_id"]) if payload.get("setup_id") else None,
        transition_no=int(payload.get("transition_no") or (len(existing) + 1)),
        transition_kind=str(payload.get("transition_kind") or "main"),
        text=str(payload.get("text") or "Обработать поверхность согласно чертежу"),
        operational_dimension_text=payload.get("operational_dimension_text"),
        allowance_mm=payload.get("allowance_mm"),
        tooling_item_id=uuid.UUID(str(payload["tooling_item_id"]))
        if payload.get("tooling_item_id")
        else None,
        tool_assembly_id=uuid.UUID(str(payload["tool_assembly_id"]))
        if payload.get("tool_assembly_id")
        else None,
        measuring_resource_id=uuid.UUID(str(payload["measuring_resource_id"]))
        if payload.get("measuring_resource_id")
        else None,
        cutting_or_process_modes=payload.get("cutting_or_process_modes"),
        to_minutes=payload.get("to_minutes"),
        tv_minutes=payload.get("tv_minutes"),
        notes=payload.get("notes"),
    )
    db.add(tr)
    await db.commit()
    return {"id": str(tr.id), "transition_no": tr.transition_no}


@router.patch("/transitions/{transition_id}")
async def update_transition(
    transition_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    tr = await db.get(OperationTransition, transition_id)
    if not tr:
        raise HTTPException(404, detail="Переход не найден")
    for k in (
        "transition_kind",
        "text",
        "operational_dimension_text",
        "allowance_mm",
        "cutting_or_process_modes",
        "to_minutes",
        "tv_minutes",
        "notes",
    ):
        if k in payload:
            setattr(tr, k, payload[k])
    for uid_field in ("setup_id", "tooling_item_id", "tool_assembly_id", "measuring_resource_id"):
        if uid_field in payload:
            val = payload[uid_field]
            setattr(tr, uid_field, uuid.UUID(str(val)) if val else None)
    await db.commit()
    return {"status": "ok", "id": str(tr.id)}


@router.post("/operations/{operation_id}/transitions/reorder")
async def reorder_transitions(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    ordered_ids = payload.get("transition_ids") or []
    trs = (
        (
            await db.execute(
                select(OperationTransition).where(OperationTransition.operation_id == operation_id)
            )
        )
        .scalars()
        .all()
    )
    by_id = {str(t.id): t for t in trs}
    for idx, tid in enumerate(ordered_ids, start=1):
        t = by_id.get(str(tid))
        if t:
            t.transition_no = idx
    await db.commit()
    return {"status": "ok", "reordered": len(ordered_ids)}


@router.delete("/transitions/{transition_id}")
async def delete_transition(transition_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    tr = await db.get(OperationTransition, transition_id)
    if not tr:
        raise HTTPException(404, detail="Переход не найден")
    await db.delete(tr)
    await db.commit()
    return {"status": "deleted"}


@router.post("/operations/{operation_id}/tooling", status_code=201)
async def attach_operation_tooling(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Attach an in-stock OR orderable tool / fixture / measuring gauge to an operation."""
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")

    tooling_item_id = (
        uuid.UUID(payload["tooling_item_id"]) if payload.get("tooling_item_id") else None
    )
    tool_assembly_id = (
        uuid.UUID(payload["tool_assembly_id"]) if payload.get("tool_assembly_id") else None
    )
    resource_id = uuid.UUID(payload["resource_id"]) if payload.get("resource_id") else None
    transition_id = uuid.UUID(payload["transition_id"]) if payload.get("transition_id") else None
    display_name = payload.get("display_name")
    iso_code = payload.get("iso_or_gost_code")
    avail_qty = float(payload.get("available_qty", 0.0))
    req_qty = float(payload.get("required_qty_per_batch", 1.0))
    provision_status = payload.get("provision_status")
    est_cost = payload.get("estimated_cost_rub")
    supplier_hint = payload.get("supplier_hint")

    if tooling_item_id:
        ti = await db.get(ToolingItem, tooling_item_id)
        if ti:
            display_name = display_name or ti.name
            iso_code = iso_code or ti.iso_code
            avail_qty = float(ti.stock_qty_cached or 0.0)
            est_cost = est_cost if est_cost is not None else ti.unit_price_rub
            supplier_hint = supplier_hint or ti.supplier_name_hint or ti.brand
            if not provision_status:
                if ti.availability_source == "in_stock" and avail_qty >= req_qty:
                    provision_status = "in_stock"
                elif ti.availability_source == "in_stock" and avail_qty > 0:
                    provision_status = "shortage"
                else:
                    provision_status = "to_order"
    elif tool_assembly_id:
        asm = await db.get(ToolAssembly, tool_assembly_id)
        if asm:
            display_name = display_name or asm.name
            iso_code = iso_code or asm.code or asm.machine_interface
            avail_qty = 1.0
            provision_status = provision_status or "in_stock"
    elif resource_id:
        res = await db.get(ManufacturingResource, resource_id)
        if res:
            display_name = display_name or res.name
            iso_code = iso_code or res.code or res.standard
            avail_qty = 1.0
            provision_status = provision_status or "in_stock"

    link = OperationToolingLink(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        transition_id=transition_id,
        role=str(payload.get("role") or "cutting"),
        tooling_item_id=tooling_item_id,
        tool_assembly_id=tool_assembly_id,
        resource_id=resource_id,
        display_name=display_name or "Инструмент",
        iso_or_gost_code=iso_code,
        required_qty_per_batch=req_qty,
        available_qty=avail_qty,
        provision_status=provision_status or "to_order",
        estimated_cost_rub=est_cost,
        supplier_hint=supplier_hint,
    )
    db.add(link)
    await db.commit()
    return {"id": str(link.id), "provision_status": link.provision_status}


@router.delete("/tooling-links/{link_id}")
async def delete_tooling_link(link_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    link = await db.get(OperationToolingLink, link_id)
    if not link:
        raise HTTPException(404, detail="Позиция оснащения не найдена")
    await db.delete(link)
    await db.commit()
    return {"status": "deleted"}


@router.post("/operations/{operation_id}/bom-allocations", status_code=201)
async def add_bom_allocation(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    alloc = OperationBomAllocation(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        bom_line_id=uuid.UUID(payload["bom_line_id"]) if payload.get("bom_line_id") else None,
        position_label=payload.get("position_label"),
        component_designation=payload.get("component_designation"),
        component_name=str(payload.get("component_name") or "Комплектующее"),
        quantity_allocated=float(payload.get("quantity_allocated", 1.0)),
        unit=str(payload.get("unit") or "шт."),
        fastening_torque_nm=payload.get("fastening_torque_nm"),
        thread_locker_spec=payload.get("thread_locker_spec"),
        notes=payload.get("notes"),
    )
    db.add(alloc)
    await db.commit()
    coverage = await check_bom_allocation_coverage(db, op.process_plan_id)
    return {"id": str(alloc.id), "bom_coverage": coverage}


@router.delete("/bom-allocations/{alloc_id}")
async def delete_bom_allocation(alloc_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    alloc = await db.get(OperationBomAllocation, alloc_id)
    if not alloc:
        raise HTTPException(404, detail="Привязка BOM не найдена")
    pid = alloc.process_plan_id
    await db.delete(alloc)
    await db.commit()
    return {"status": "deleted", "bom_coverage": await check_bom_allocation_coverage(db, pid)}


@router.get("/process-plans/{plan_id}/bom-coverage")
async def get_bom_coverage(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await check_bom_allocation_coverage(db, plan_id)


@router.post("/operations/{operation_id}/aux-materials", status_code=201)
async def add_aux_material(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    mat = OperationAuxiliaryMaterial(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        name=str(payload.get("name") or "Вспомогательный материал"),
        gost_or_brand=payload.get("gost_or_brand"),
        category=str(payload.get("category") or "other"),
        norm_qty_per_unit=float(payload.get("norm_qty_per_unit", 0.1)),
        unit=str(payload.get("unit") or "кг"),
        unit_price_rub=payload.get("unit_price_rub"),
    )
    db.add(mat)
    await db.commit()
    return {"id": str(mat.id)}


@router.post("/operations/{operation_id}/sketches", status_code=201)
async def save_operation_sketch(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Save or update operational sketch (Карта эскизов КЭ, ГОСТ 3.1105)."""
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    sketch = OperationSketch(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        title=str(payload.get("title") or f"Эскиз к оп. {op.operation_code or op.sequence_no}"),
        annotations_json=payload.get("annotations_json"),
        rendered_svg=payload.get("rendered_svg"),
    )
    db.add(sketch)
    await db.commit()
    return {"id": str(sketch.id), "title": sketch.title}


@router.post("/operations/{operation_id}/cnc-programs", status_code=201)
async def save_cnc_program(
    operation_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Attach a CNC program (G-code + tool offset table) to an operation."""
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    gcode = payload.get("gcode_preview") or ""
    cycle_min = payload.get("cycle_time_minutes")
    if cycle_min is None and gcode:
        cycle_min = analyze_gcode(gcode, is_lathe=(op.operation_type == "turning"))[
            "estimated_cycle_minutes"
        ]
    prog = OperationCncProgram(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        program_number=str(payload.get("program_number") or "O1001"),
        cnc_controller=payload.get("cnc_controller") or "Fanuc 0i-TF / 31i",
        postprocessor_name=payload.get("postprocessor_name"),
        gcode_preview=gcode,
        cycle_time_minutes=cycle_min,
        tool_offset_table=payload.get("tool_offset_table") or [],
        status=str(payload.get("status") or "draft"),
    )
    db.add(prog)
    await db.commit()
    return {
        "id": str(prog.id),
        "program_number": prog.program_number,
        "cycle_time_minutes": prog.cycle_time_minutes,
    }


@router.get("/cnc-programs")
async def list_all_cnc_programs(
    q: str | None = Query(None),
    cnc_controller: str | None = Query(None),
    status: str | None = Query(None),
    plan_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Global Enterprise CNC Programs Registry across all Process Plans & CNC Machines."""
    stmt = (
        select(
            OperationCncProgram,
            ManufacturingOperation.operation_code,
            ManufacturingOperation.sequence_no,
            ManufacturingOperation.name.label("operation_name"),
            ManufacturingOperation.operation_type,
            ManufacturingOperation.machine_resource_id,
            ManufacturingProcessPlan.product_name,
            ManufacturingProcessPlan.product_code,
        )
        .join(ManufacturingOperation, ManufacturingOperation.id == OperationCncProgram.operation_id)
        .join(
            ManufacturingProcessPlan,
            ManufacturingProcessPlan.id == OperationCncProgram.process_plan_id,
        )
        .order_by(OperationCncProgram.created_at.desc())
    )
    if plan_id:
        stmt = stmt.where(OperationCncProgram.process_plan_id == plan_id)
    if status:
        stmt = stmt.where(OperationCncProgram.status == status)
    if cnc_controller:
        stmt = stmt.where(OperationCncProgram.cnc_controller.ilike(f"%{cnc_controller}%"))

    rows = (await db.execute(stmt)).all()
    m_ids = {r.machine_resource_id for r in rows if r.machine_resource_id}
    machines_map: dict[uuid.UUID, ManufacturingResource] = {}
    if m_ids:
        for m in (
            (
                await db.execute(
                    select(ManufacturingResource).where(ManufacturingResource.id.in_(m_ids))
                )
            )
            .scalars()
            .all()
        ):
            machines_map[m.id] = m

    items: list[dict[str, Any]] = []
    for r in rows:
        prog: OperationCncProgram = r[0]
        m_res = machines_map.get(r.machine_resource_id) if r.machine_resource_id else None
        item = {
            "id": str(prog.id),
            "process_plan_id": str(prog.process_plan_id),
            "operation_id": str(prog.operation_id),
            "program_number": prog.program_number,
            "cnc_controller": prog.cnc_controller,
            "postprocessor_name": prog.postprocessor_name,
            "gcode_preview": prog.gcode_preview,
            "cycle_time_minutes": prog.cycle_time_minutes,
            "tool_offset_table": prog.tool_offset_table or [],
            "tools_count": len(prog.tool_offset_table or []),
            "status": prog.status,
            "product_name": r.product_name,
            "product_code": r.product_code,
            "operation_code": r.operation_code or f"{r.sequence_no:03d}",
            "operation_name": r.operation_name,
            "operation_type": r.operation_type,
            "machine_name": m_res.name if m_res else None,
            "machine_code": m_res.code if m_res else None,
            "created_at": prog.created_at.isoformat(),
        }
        if q and q.strip():
            needle = q.strip().lower()
            hay = f"{item['program_number']} {item['cnc_controller'] or ''} {item['product_name']} {item['product_code'] or ''} {item['operation_name']}".lower()
            if needle not in hay:
                continue
        items.append(item)

    return {"items": items, "total": len(items)}


@router.post("/cnc-programs/analyze")
async def api_analyze_gcode(payload: dict[str, Any]):
    """Parse & verify G-code returning 2D backplot segments, cycle time & safety checks."""
    return analyze_gcode(
        str(payload.get("gcode") or ""),
        is_lathe=bool(payload.get("is_lathe", False)),
    )


async def _generate_cnc_for_op(
    db: AsyncSession,
    plan: ManufacturingProcessPlan,
    op: ManufacturingOperation,
    *,
    dialect: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    trs = (
        (
            await db.execute(
                select(OperationTransition)
                .where(OperationTransition.operation_id == op.id)
                .order_by(OperationTransition.transition_no)
            )
        )
        .scalars()
        .all()
    )
    links = (
        (
            await db.execute(
                select(OperationToolingLink).where(OperationToolingLink.operation_id == op.id)
            )
        )
        .scalars()
        .all()
    )
    machine = (
        await db.get(ManufacturingResource, op.machine_resource_id)
        if op.machine_resource_id
        else None
    )
    fixture = (
        await db.get(ManufacturingResource, op.fixture_resource_id)
        if op.fixture_resource_id
        else None
    )

    synth = synthesize_cnc_program(
        product_name=plan.product_name,
        product_code=plan.product_code,
        material=plan.material,
        blank_type=plan.blank_type,
        op_code=op.operation_code or f"{op.sequence_no:03d}",
        op_name=op.name,
        op_type=op.operation_type,
        machine_name=machine.name if machine else None,
        machine_cnc=(machine.machine_passport or {}).get("cnc_system") if machine else None,
        fixture_name=fixture.name if fixture else None,
        transitions=[
            {"text": t.text, "operational_dimension_text": t.operational_dimension_text}
            for t in trs
        ],
        tooling_links=[
            {
                "role": lnk.role,
                "display_name": lnk.display_name,
                "iso_or_gost_code": lnk.iso_or_gost_code,
                "provision_status": lnk.provision_status,
            }
            for lnk in links
        ],
        dialect=dialect,
    )

    existing = (
        await db.execute(
            select(OperationCncProgram).where(OperationCncProgram.operation_id == op.id).limit(1)
        )
    ).scalar_one_or_none()
    if existing and overwrite:
        existing.program_number = synth["program_number"]
        existing.cnc_controller = synth["cnc_controller"]
        existing.postprocessor_name = synth["postprocessor_name"]
        existing.gcode_preview = synth["gcode_preview"]
        existing.cycle_time_minutes = synth["cycle_time_minutes"]
        existing.tool_offset_table = synth["tool_offset_table"]
        prog = existing
    elif existing and not overwrite:
        return {
            "id": str(existing.id),
            "operation_id": str(op.id),
            "program_number": existing.program_number,
            "cnc_controller": existing.cnc_controller,
            "skipped_existing": True,
        }
    else:
        prog = OperationCncProgram(
            process_plan_id=plan.id,
            operation_id=op.id,
            program_number=synth["program_number"],
            cnc_controller=synth["cnc_controller"],
            postprocessor_name=synth["postprocessor_name"],
            gcode_preview=synth["gcode_preview"],
            cycle_time_minutes=synth["cycle_time_minutes"],
            tool_offset_table=synth["tool_offset_table"],
            status="draft",
        )
        db.add(prog)
        await db.flush()

    return {
        "id": str(prog.id),
        "operation_id": str(op.id),
        "program_number": prog.program_number,
        "cnc_controller": prog.cnc_controller,
        "postprocessor_name": prog.postprocessor_name,
        "cycle_time_minutes": prog.cycle_time_minutes,
        "tools_count": len(prog.tool_offset_table or []),
        "analysis": synth["analysis"],
    }


@router.post("/operations/{operation_id}/cnc-programs/generate", status_code=201)
async def generate_cnc_program_for_operation(
    operation_id: uuid.UUID,
    payload: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Auto-synthesize G-code, tool offset sheet & backplot for a single CNC operation."""
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Операция не найдена")
    plan = await db.get(ManufacturingProcessPlan, op.process_plan_id)
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")
    body = payload or {}
    res = await _generate_cnc_for_op(
        db,
        plan,
        op,
        dialect=body.get("dialect"),
        overwrite=bool(body.get("overwrite", True)),
    )
    await db.commit()
    return res


@router.post("/process-plans/{plan_id}/cnc-programs/generate-all", status_code=201)
async def generate_all_cnc_programs_for_plan(
    plan_id: uuid.UUID,
    payload: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.generate_cnc_programs — Auto-generate G-code programs for all CNC operations in a TP."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")
    ops = (
        (
            await db.execute(
                select(ManufacturingOperation)
                .where(ManufacturingOperation.process_plan_id == plan_id)
                .order_by(ManufacturingOperation.sequence_no)
            )
        )
        .scalars()
        .all()
    )
    body = payload or {}
    dialect = body.get("dialect")
    overwrite = bool(body.get("overwrite", False))

    created: list[dict[str, Any]] = []
    for op in ops:
        if op.is_subcontracted:
            continue
        is_cnc = (op.operation_type or "").lower() in CNC_CAPABLE_OP_TYPES or "чпу" in (
            op.name or ""
        ).lower()
        if not is_cnc and op.machine_resource_id:
            m = await db.get(ManufacturingResource, op.machine_resource_id)
            if m and (m.machine_passport or {}).get("cnc_system"):
                is_cnc = True
        if not is_cnc:
            continue
        res = await _generate_cnc_for_op(db, plan, op, dialect=dialect, overwrite=overwrite)
        created.append(res)

    await db.commit()
    return {
        "status": "ok",
        "plan_id": str(plan_id),
        "generated_count": len(created),
        "programs": created,
    }


@router.patch("/cnc-programs/{program_id}")
async def update_cnc_program(
    program_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Update G-code, controller, tool offset table, or status of a CNC program."""
    prog = await db.get(OperationCncProgram, program_id)
    if not prog:
        raise HTTPException(404, detail="УП ЧПУ не найдена")
    for k in (
        "program_number",
        "cnc_controller",
        "postprocessor_name",
        "gcode_preview",
        "tool_offset_table",
        "status",
    ):
        if k in payload:
            setattr(prog, k, payload[k])
    if "gcode_preview" in payload and payload["gcode_preview"] is not None:
        op = await db.get(ManufacturingOperation, prog.operation_id)
        is_lathe = bool(op and op.operation_type == "turning")
        prog.cycle_time_minutes = analyze_gcode(str(payload["gcode_preview"]), is_lathe=is_lathe)[
            "estimated_cycle_minutes"
        ]
    elif "cycle_time_minutes" in payload:
        prog.cycle_time_minutes = payload["cycle_time_minutes"]
    await db.commit()
    return {
        "status": "ok",
        "id": str(prog.id),
        "cycle_time_minutes": prog.cycle_time_minutes,
    }


@router.delete("/cnc-programs/{program_id}")
async def delete_cnc_program(program_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    prog = await db.get(OperationCncProgram, program_id)
    if not prog:
        raise HTTPException(404, detail="УП ЧПУ не найдена")
    await db.delete(prog)
    await db.commit()
    return {"status": "deleted", "id": str(program_id)}


@router.get("/cnc-programs/{program_id}/download")
async def download_cnc_program(program_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Download raw CNC program file with controller-specific extension (.nc / .mpf / .h)."""
    prog = await db.get(OperationCncProgram, program_id)
    if not prog:
        raise HTTPException(404, detail="УП ЧПУ не найдена")
    ext = file_extension_for_controller(prog.cnc_controller)
    safe_no = (
        "".join(ch if ch.isalnum() or ch in ("_", "-", ".") else "_" for ch in prog.program_number)
        or "O1001"
    )
    filename = f"{safe_no}.{ext}"
    content = (prog.gcode_preview or "%\nM30\n%\n").encode("utf-8")
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}"
        },
    )


# ── Allowances & Planned Cost Endpoints ──────────────────────────────────────


@router.post("/calculate-allowances")
async def api_calculate_allowances(req: AllowanceCalcRequest):
    return calculate_operational_dimensions(
        surface_type=req.surface_type,
        nominal_mm=req.nominal_mm,
        tolerance=req.tolerance,
        roughness_ra=req.roughness_ra,
        heat_treated=req.heat_treated,
    )


@router.post("/calculate-blank-kim")
async def api_calculate_blank_kim(payload: dict[str, Any]):
    return calculate_blank_and_kim(
        part_class=str(payload.get("part_class") or "rotational"),
        material=payload.get("material"),
        overall_d_mm=payload.get("overall_d_mm"),
        overall_l_mm=payload.get("overall_l_mm"),
        overall_w_mm=payload.get("overall_w_mm"),
        overall_h_mm=payload.get("overall_h_mm"),
        sheet_thickness_mm=payload.get("sheet_thickness_mm"),
        bend_count=int(payload.get("bend_count") or 0),
        annual_program_qty=int(payload.get("annual_program_qty") or 100),
    )


@router.post("/process-plans/{plan_id}/recalculate-cost")
async def api_recalculate_cost(
    plan_id: uuid.UUID,
    payload: dict[str, Any] | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.recalculate_tp_cost — Recalculate planned technological cost and batch curve."""
    body = payload or {}
    try:
        return await calculate_process_plan_cost(
            db,
            plan_id,
            batch_size=body.get("batch_size"),
            material_price_override_rub_kg=body.get("material_price_override_rub_kg"),
        )
    except ValueError as e:
        raise HTTPException(404, detail=str(e)) from e


# ── Extended ГОСТ ЕСТД Normcontrol (Equipment / Tooling / Metrology / BOM) ───


@router.post("/process-plans/{plan_id}/extended-checks")
async def run_extended_estd_checks(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Run deterministic CAPP checks: BOM 100% coverage, KIP calibration, coop QC, tooling deficit."""
    plan = await db.get(
        ManufacturingProcessPlan,
        plan_id,
        options=[selectinload(ManufacturingProcessPlan.operations)],
    )
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")

    findings: list[dict[str, Any]] = []
    ops = sorted(plan.operations, key=lambda o: o.sequence_no)

    # 1. Assembly BOM 100% coverage
    if plan.bom_id:
        cov = await check_bom_allocation_coverage(db, plan_id)
        if not cov["is_complete"]:
            missing = [x["description"] for x in cov["items"] if x["status"] != "ok"]
            findings.append(
                {
                    "check_code": "ESTD_ASSY_BOM_COVERAGE",
                    "gost_code": "ГОСТ 3.1123",
                    "severity": "error",
                    "message": f"Неполная разноска спецификации по операциям сборки ({cov['coverage_pct']}%): не распределены {', '.join(missing[:3])}",
                    "recommendation": "Привяжите оставшиеся позиции BOM к операциям сборки во вкладке «Комплектующие».",
                }
            )

    # 2. Subcontracting QC gate
    for idx, op in enumerate(ops):
        if op.is_subcontracted:
            next_op = ops[idx + 1] if idx + 1 < len(ops) else None
            if not next_op or next_op.operation_type != "quality_control":
                findings.append(
                    {
                        "check_code": "ESTD_COOP_QC",
                        "gost_code": "ГОСТ 3.1102",
                        "severity": "warning",
                        "message": f"После операции по кооперации «{op.name}» не предусмотрен входной контроль ОТК.",
                        "recommendation": "Добавьте контрольную операцию входного контроля после возврата деталей от подрядчика.",
                    }
                )

    # 3. Tooling deficit & expired KIP
    links = (
        (
            await db.execute(
                select(OperationToolingLink).where(OperationToolingLink.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    to_order = [tl for tl in links if tl.provision_status in {"to_order", "shortage"}]
    if to_order:
        findings.append(
            {
                "check_code": "ESTD_TOOLING_TO_ORDER",
                "gost_code": "ГОСТ 3.1122",
                "severity": "warning",
                "message": f"В техпроцессе заложено {len(to_order)} поз. инструмента со статусом «Под заказ / дефицит».",
                "recommendation": "Сформируйте заявку на закупку дефицитного инструмента в разделе «Инструмент» до запуска партии в цех.",
            }
        )

    res_ids = {tl.resource_id for tl in links if tl.resource_id}
    if res_ids:
        resources = (
            (
                await db.execute(
                    select(ManufacturingResource).where(ManufacturingResource.id.in_(res_ids))
                )
            )
            .scalars()
            .all()
        )
        for r in resources:
            if r.resource_type == "measuring_tool":
                alert = evaluate_calibration_alert(r.metrology_passport)
                if alert == "expired":
                    findings.append(
                        {
                            "check_code": "ESTD_METROLOGY_EXPIRED",
                            "gost_code": "ФЗ-102 / ГОСТ Р 8.568",
                            "severity": "error",
                            "message": f"У назначенного КИП «{r.name}» ({r.code}) просрочена метрологическая поверка!",
                            "recommendation": "Замените средство измерения на поверенное в разделе «Оборудование и оснастка».",
                        }
                    )

    errors_count = sum(1 for f in findings if f["severity"] == "error")
    warnings_count = sum(1 for f in findings if f["severity"] == "warning")
    return {
        "process_plan_id": str(plan_id),
        "status": "failed" if errors_count > 0 else "passed",
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "findings": findings,
    }


# ── Shop-Floor Route Batch (МСЛ с QR-кодом) ──────────────────────────────────


@router.post("/process-plans/{plan_id}/batches", status_code=201)
async def release_production_batch(
    plan_id: uuid.UUID,
    payload: BatchReleaseRequest,
    db: AsyncSession = Depends(get_db),
):
    """Release a production batch with a QR token and per-operation shop-floor tracking."""
    plan = await db.get(
        ManufacturingProcessPlan,
        plan_id,
        options=[selectinload(ManufacturingProcessPlan.operations)],
    )
    if not plan:
        raise HTTPException(404, detail="Техпроцесс не найден")

    ops = sorted(plan.operations, key=lambda o: o.sequence_no)
    if not ops:
        raise HTTPException(
            422, detail="Нельзя выпустить партию в цех: в техпроцессе нет операций."
        )

    qr_token = secrets.token_hex(8)
    batch_number = (
        payload.batch_number or f"МСЛ-{datetime.now(UTC).strftime('%y%m%d')}-{qr_token[:4].upper()}"
    )
    batch = ProductionRouteBatch(
        process_plan_id=plan.id,
        batch_number=batch_number,
        qr_token=qr_token,
        order_code=payload.order_code,
        batch_qty=payload.batch_qty,
        good_qty_current=payload.batch_qty,
        scrap_qty_total=0,
        current_operation_seq=ops[0].sequence_no,
        status="released",
        released_by=payload.released_by,
        notes=payload.notes,
    )
    db.add(batch)
    await db.flush()

    for op in ops:
        db.add(
            ProductionBatchStepLog(
                process_plan_id=plan.id,
                batch_id=batch.id,
                operation_id=op.id,
                sequence_no=op.sequence_no,
                operation_name=op.name,
                status="pending",
            )
        )

    await log_action(
        db,
        action="shop_floor.release_batch",
        entity_type="production_route_batch",
        entity_id=batch.id,
        user_id=payload.released_by,
        details={"batch_number": batch_number, "batch_qty": payload.batch_qty},
    )
    await db.commit()
    return {
        "id": str(batch.id),
        "batch_number": batch.batch_number,
        "qr_token": batch.qr_token,
        "shop_floor_url": f"/technology/shop-floor/{batch.qr_token}",
    }


@router.get("/shop-floor/{qr_token}")
async def get_shop_floor_batch(qr_token: str, db: AsyncSession = Depends(get_db)):
    """Fetch mobile shop-floor passport for a batch by QR token or batch UUID."""
    stmt = select(ProductionRouteBatch).options(selectinload(ProductionRouteBatch.step_logs))
    try:
        uid = uuid.UUID(qr_token)
        stmt = stmt.where(
            (ProductionRouteBatch.id == uid) | (ProductionRouteBatch.qr_token == qr_token)
        )
    except ValueError:
        stmt = stmt.where(ProductionRouteBatch.qr_token == qr_token)

    batch = (await db.execute(stmt)).scalar_one_or_none()
    if not batch:
        raise HTTPException(404, detail="Маршрутно-сопроводительный лист (партия) не найден")

    plan = await db.get(ManufacturingProcessPlan, batch.process_plan_id)
    transitions = (
        (
            await db.execute(
                select(OperationTransition)
                .where(OperationTransition.process_plan_id == batch.process_plan_id)
                .order_by(OperationTransition.transition_no)
            )
        )
        .scalars()
        .all()
    )
    tooling = (
        (
            await db.execute(
                select(OperationToolingLink).where(
                    OperationToolingLink.process_plan_id == batch.process_plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    sketches = (
        (
            await db.execute(
                select(OperationSketch).where(
                    OperationSketch.process_plan_id == batch.process_plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    cnc = (
        (
            await db.execute(
                select(OperationCncProgram).where(
                    OperationCncProgram.process_plan_id == batch.process_plan_id
                )
            )
        )
        .scalars()
        .all()
    )

    return {
        "batch": {
            "id": str(batch.id),
            "batch_number": batch.batch_number,
            "qr_token": batch.qr_token,
            "order_code": batch.order_code,
            "batch_qty": batch.batch_qty,
            "good_qty_current": batch.good_qty_current,
            "scrap_qty_total": batch.scrap_qty_total,
            "current_operation_seq": batch.current_operation_seq,
            "status": batch.status,
            "released_by": batch.released_by,
            "released_at": batch.released_at.isoformat() if batch.released_at else None,
        },
        "plan": {
            "id": str(plan.id) if plan else None,
            "product_name": plan.product_name if plan else "Изделие",
            "product_code": plan.product_code if plan else None,
            "material": plan.material if plan else None,
            "estd_litera": plan.estd_litera if plan else "П",
        },
        "steps": [
            {
                "id": str(s.id),
                "operation_id": str(s.operation_id) if s.operation_id else None,
                "sequence_no": s.sequence_no,
                "operation_name": s.operation_name,
                "status": s.status,
                "good_qty": s.good_qty,
                "scrap_qty": s.scrap_qty,
                "operator_name": s.operator_name,
                "machine_used": s.machine_used,
                "defect_reason": s.defect_reason,
                "qc_inspector": s.qc_inspector,
                "started_at": s.started_at.isoformat() if s.started_at else None,
                "finished_at": s.finished_at.isoformat() if s.finished_at else None,
                "transitions": [
                    {"no": t.transition_no, "text": t.text, "dim": t.operational_dimension_text}
                    for t in transitions
                    if t.operation_id == s.operation_id
                ],
                "tooling": [
                    {
                        "name": tl.display_name,
                        "code": tl.iso_or_gost_code,
                        "status": tl.provision_status,
                    }
                    for tl in tooling
                    if tl.operation_id == s.operation_id
                ],
                "sketches": [
                    {"title": sk.title, "svg": sk.rendered_svg}
                    for sk in sketches
                    if sk.operation_id == s.operation_id
                ],
                "cnc_programs": [
                    {
                        "id": str(cp.id),
                        "program_number": cp.program_number,
                        "controller": cp.cnc_controller,
                    }
                    for cp in cnc
                    if cp.operation_id == s.operation_id
                ],
            }
            for s in sorted(batch.step_logs, key=lambda x: x.sequence_no)
        ],
    }


@router.post("/shop-floor/{qr_token}/steps/{step_id}/report")
async def report_shop_floor_step(
    qr_token: str,
    step_id: uuid.UUID,
    payload: StepReportRequest,
    db: AsyncSession = Depends(get_db),
):
    """Record operator or QC progress on a shop-floor batch step."""
    batch = (
        await db.execute(
            select(ProductionRouteBatch)
            .where(ProductionRouteBatch.qr_token == qr_token)
            .options(selectinload(ProductionRouteBatch.step_logs))
        )
    ).scalar_one_or_none()
    if not batch:
        raise HTTPException(404, detail="Партия не найдена")

    step = next((s for s in batch.step_logs if s.id == step_id), None)
    if not step:
        raise HTTPException(404, detail="Операция в маршрутном листе не найдена")

    now = datetime.now(UTC)
    if payload.action == "start":
        step.status = "in_progress"
        step.started_at = now
        if payload.operator_name:
            step.operator_name = payload.operator_name
        if payload.machine_used:
            step.machine_used = payload.machine_used
        batch.status = "in_progress"
        batch.current_operation_seq = step.sequence_no
    elif payload.action in {"complete", "qc_pass", "report_scrap"}:
        step.finished_at = now
        step.good_qty = (
            payload.good_qty
            if payload.good_qty is not None
            else max(0, batch.good_qty_current - payload.scrap_qty)
        )
        step.scrap_qty = payload.scrap_qty
        if payload.operator_name:
            step.operator_name = payload.operator_name
        if payload.qc_inspector:
            step.qc_inspector = payload.qc_inspector
        if payload.defect_reason:
            step.defect_reason = payload.defect_reason
        step.status = (
            "qc_passed"
            if payload.action == "qc_pass"
            else ("scrap_reported" if payload.action == "report_scrap" else "completed")
        )
        batch.scrap_qty_total = sum(s.scrap_qty or 0 for s in batch.step_logs)
        batch.good_qty_current = max(0, step.good_qty)

        # Advance current_operation_seq or complete batch
        pending = [
            s
            for s in sorted(batch.step_logs, key=lambda x: x.sequence_no)
            if s.status in {"pending", "in_progress"}
        ]
        if pending:
            batch.current_operation_seq = pending[0].sequence_no
            batch.status = "in_progress"
        else:
            batch.status = "completed"
            batch.completed_at = now

    await db.commit()
    return {
        "status": "ok",
        "batch_status": batch.status,
        "good_qty_current": batch.good_qty_current,
        "scrap_qty_total": batch.scrap_qty_total,
    }


# ── Unified ГОСТ ЕСТД Package Export (PDF со штампами 3.1103 + XLSX) ─────────


async def _export_estd_package_impl(
    plan_id: uuid.UUID,
    request: Request,
    *,
    default_format: str,
    default_forms: str,
    default_inline: bool,
    body: dict[str, Any] | None,
    db: AsyncSession,
):
    """Export full ГОСТ ЕСТД document set in framed PDF (ГОСТ 3.1103) or multi-sheet XLSX."""
    from app.services.gost_forms_pdf import (
        _normalize_form_codes,
        render_estd_package_pdf,
        render_estd_package_xlsx,
    )

    studio = await get_process_plan_studio(plan_id, db)
    payload = body or {}

    raw_list: list[str]
    if "forms" in payload and payload["forms"] is not None:
        raw_forms = payload["forms"]
        if isinstance(raw_forms, list):
            raw_list = [
                part.strip().upper()
                for item in raw_forms
                for part in str(item).split(",")
                if part.strip()
            ]
        else:
            raw_list = [part.strip().upper() for part in str(raw_forms).split(",") if part.strip()]
    else:
        q_forms = request.query_params.getlist("forms")
        if q_forms:
            raw_list = [
                part.strip().upper()
                for item in q_forms
                for part in str(item).split(",")
                if part.strip()
            ]
        else:
            raw_list = [
                part.strip().upper() for part in str(default_forms).split(",") if part.strip()
            ]

    form_list = _normalize_form_codes(raw_list, ["ТЛ", "МК", "ОК", "КК", "ВО", "ВМ", "КЭ", "МСЛ"])

    fmt = (
        str(payload.get("format") or request.query_params.get("format") or default_format)
        .lower()
        .strip()
    )
    if fmt not in {"pdf", "xlsx"}:
        raise HTTPException(422, detail="Поддерживаются форматы pdf и xlsx")

    inline = bool(payload.get("inline", default_inline))
    page_count: int | None = None

    if fmt == "pdf":
        import fitz

        out_bytes = render_estd_package_pdf(studio, forms=form_list)
        with fitz.open(stream=out_bytes, filetype="pdf") as pdf_doc:
            page_count = pdf_doc.page_count
        filename = f"ESTD_{studio['plan']['product_code'] or str(plan_id)[:8]}_{studio['plan']['version']}.pdf"
        ascii_name = f"ESTD_{str(plan_id)[:8]}_{studio['plan']['version']}.pdf"
        mime_type = "application/pdf"
    else:
        out_bytes = render_estd_package_xlsx(studio, forms=form_list)
        filename = f"ESTD_{studio['plan']['product_code'] or str(plan_id)[:8]}_{studio['plan']['version']}.xlsx"
        ascii_name = f"ESTD_{str(plan_id)[:8]}_{studio['plan']['version']}.xlsx"
        mime_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    from app.config import settings as _settings

    is_agent_call = bool(payload.get("save_document")) or (
        request.headers.get("X-Internal-Agent") == "1"
        or (
            bool(_settings.agent_service_key)
            and request.headers.get("X-API-Key") == _settings.agent_service_key
        )
    )
    if is_agent_call:
        import asyncio
        import hashlib

        from app.db.models import Document, DocumentStatus
        from app.storage import upload_file

        file_hash = hashlib.sha256(out_bytes).hexdigest()
        storage_path = f"documents/{file_hash[:2]}/{file_hash[2:4]}/{file_hash}"
        await asyncio.to_thread(upload_file, out_bytes, storage_path, mime_type)
        doc = Document(
            file_name=filename,
            file_hash=file_hash,
            file_size=len(out_bytes),
            mime_type=mime_type[:100],
            storage_path=storage_path,
            source_channel="agent_generated",
            status=DocumentStatus.approved,
            metadata_={
                "process_plan_id": str(plan_id),
                "forms": form_list,
                "format": fmt,
                **({"page_count": page_count} if page_count is not None else {}),
            },
        )
        db.add(doc)
        await db.commit()
        file_info = {
            "document_id": str(doc.id),
            "file_name": filename,
            "file_size": len(out_bytes),
            "mime_type": mime_type,
            "download_url": f"/api/documents/{doc.id}/download",
            **({"page_count": page_count} if page_count is not None else {}),
        }
        return JSONResponse(
            content={
                "status": "ok",
                **file_info,
                "forms": form_list,
                "generated_files": [file_info],
            }
        )

    disp = "inline" if (inline and fmt == "pdf") else "attachment"
    return Response(
        content=out_bytes,
        media_type=mime_type,
        headers={
            "Content-Disposition": f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
        },
    )


@router.get("/process-plans/{plan_id}/export-estd")
async def export_estd_package(
    plan_id: uuid.UUID,
    request: Request,
    format: str = Query("pdf"),
    forms: str = Query("ТЛ,МК,ОК,КК,ВО,ВМ,КЭ,МСЛ"),
    inline: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """Browser GET export of ГОСТ ЕСТД package (PDF со штампами 3.1103 or XLSX)."""
    return await _export_estd_package_impl(
        plan_id,
        request,
        default_format=format,
        default_forms=forms,
        default_inline=inline,
        body=None,
        db=db,
    )


@router.post("/process-plans/{plan_id}/export-estd")
async def export_estd_package_post(
    plan_id: uuid.UUID,
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Agent/API POST export of ГОСТ ЕСТД package (no Query() params so capability_router preserves JSON body)."""
    return await _export_estd_package_impl(
        plan_id,
        request,
        default_format="pdf",
        default_forms="ТЛ,МК,ОК,КК,ВО,ВМ,КЭ,МСЛ",
        default_inline=False,
        body=body,
        db=db,
    )
