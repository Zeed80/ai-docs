"""Manufacturing technology API — process plans, operations, resources, norms."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.service import log_action
from app.auth.acting import get_effective_user
from app.auth.models import UserInfo

try:
    from app.ai.normcontrol_agent import run_normcontrol as _run_normcontrol_check
    from app.ai.tp_generator import (
        calculate_cutting_parameters,
        calculate_time_norms,
        extract_tp_features_from_drawing,
        recommend_blank,
        save_surface_specs,
        select_equipment,
    )
    from app.tasks.tp_generation import generate_tp_from_drawing as celery_tp_task
except ImportError:
    extract_tp_features_from_drawing = None  # type: ignore[assignment]
    save_surface_specs = None  # type: ignore[assignment]
    recommend_blank = None  # type: ignore[assignment]
    select_equipment = None  # type: ignore[assignment]
    calculate_cutting_parameters = None  # type: ignore[assignment]
    calculate_time_norms = None  # type: ignore[assignment]
    _run_normcontrol_check = None  # type: ignore[assignment]
    celery_tp_task = None  # type: ignore[assignment]

from app.db.models import (
    BOM,
    BlankSpec,
    Document,
    Drawing,
    EntityMention,
    KnowledgeEdge,
    KnowledgeNode,
    ManufacturingCheckResult,
    ManufacturingNormEstimate,
    ManufacturingOperation,
    ManufacturingOperationTemplate,
    ManufacturingProcessPlan,
    ManufacturingResource,
    NormControlCheck,
    SurfaceMachiningSpec,
    TechnologyCorrection,
    TechnologyLearningRule,
)
from app.db.session import get_db
from app.domain.technology import (
    LearningRuleActivateRequest,
    LearningRuleCreate,
    LearningRuleListResponse,
    LearningRuleOut,
    LearningRuleReflectRequest,
    LearningRuleRejectRequest,
    LearningSuggestionOut,
    LearningSuggestionResponse,
    ManufacturingResourceCreate,
    ManufacturingResourceOut,
    NormEstimateApproveRequest,
    NormEstimateCreate,
    NormEstimateOut,
    OperationCreate,
    OperationOut,
    OperationTemplateCreate,
    OperationTemplateListResponse,
    OperationTemplateOut,
    ProcessPlanApproveRequest,
    ProcessPlanCreate,
    ProcessPlanDetail,
    ProcessPlanDraftFromDocumentRequest,
    ProcessPlanDraftFromDocumentResponse,
    ProcessPlanEstimateNormsRequest,
    ProcessPlanEstimateNormsResponse,
    ProcessPlanListResponse,
    ProcessPlanOut,
    ResourceListResponse,
    TechnologyCheckResponse,
    TechnologyCorrectionCreate,
    TechnologyCorrectionOut,
)

router = APIRouter()


@router.get("/resources", response_model=ResourceListResponse)
async def list_resources(
    resource_type: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.resource_list — List machines, tools, fixtures, and equipment."""
    query = select(ManufacturingResource)
    count_query = select(func.count()).select_from(ManufacturingResource)
    if resource_type:
        query = query.where(ManufacturingResource.resource_type == resource_type)
        count_query = count_query.where(ManufacturingResource.resource_type == resource_type)
    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(
        query.order_by(ManufacturingResource.name).offset(offset).limit(limit)
    )
    return ResourceListResponse(items=list(result.scalars().all()), total=total)


@router.post("/resources", response_model=ManufacturingResourceOut, status_code=201)
async def create_resource(
    payload: ManufacturingResourceCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.resource_create — Create a manufacturing resource."""
    resource = ManufacturingResource(**payload.model_dump(by_alias=False))
    db.add(resource)
    await db.flush()
    node = await _get_or_create_resource_node(db, resource)
    await log_action(
        db,
        action="tech.resource_create",
        entity_type="manufacturing_resource",
        entity_id=resource.id,
        details={"node_id": str(node.id), "resource_type": resource.resource_type},
    )
    await db.commit()
    await db.refresh(resource)
    return resource


@router.get("/operation-templates", response_model=OperationTemplateListResponse)
async def list_operation_templates(
    operation_type: str | None = None,
    active_only: bool = True,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.operation_template_list — List technology operation templates."""
    query = select(ManufacturingOperationTemplate)
    count_query = select(func.count()).select_from(ManufacturingOperationTemplate)
    if operation_type:
        query = query.where(ManufacturingOperationTemplate.operation_type == operation_type)
        count_query = count_query.where(
            ManufacturingOperationTemplate.operation_type == operation_type
        )
    if active_only:
        query = query.where(ManufacturingOperationTemplate.is_active.is_(True))
        count_query = count_query.where(ManufacturingOperationTemplate.is_active.is_(True))
    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(
        query.order_by(
            ManufacturingOperationTemplate.operation_type, ManufacturingOperationTemplate.name
        )
        .offset(offset)
        .limit(limit)
    )
    return OperationTemplateListResponse(items=list(result.scalars().all()), total=total)


@router.post("/operation-templates", response_model=OperationTemplateOut, status_code=201)
async def create_operation_template(
    payload: OperationTemplateCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.operation_template_create — Create an operation template."""
    template = ManufacturingOperationTemplate(**payload.model_dump(by_alias=False))
    db.add(template)
    await db.flush()
    await log_action(
        db,
        action="tech.operation_template_create",
        entity_type="manufacturing_operation_template",
        entity_id=template.id,
        details={"operation_type": template.operation_type, "name": template.name},
    )
    await db.commit()
    await db.refresh(template)
    return template


@router.get("/process-plans", response_model=ProcessPlanListResponse)
async def list_process_plans(
    status: str | None = None,
    document_id: uuid.UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_list — List manufacturing process plans."""
    query = select(ManufacturingProcessPlan)
    count_query = select(func.count()).select_from(ManufacturingProcessPlan)
    if status:
        query = query.where(ManufacturingProcessPlan.status == status)
        count_query = count_query.where(ManufacturingProcessPlan.status == status)
    if document_id:
        query = query.where(ManufacturingProcessPlan.document_id == document_id)
        count_query = count_query.where(ManufacturingProcessPlan.document_id == document_id)
    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(
        query.order_by(ManufacturingProcessPlan.created_at.desc()).offset(offset).limit(limit)
    )
    return ProcessPlanListResponse(items=list(result.scalars().all()), total=total)


@router.post("/process-plans", response_model=ProcessPlanOut, status_code=201)
async def create_process_plan(
    payload: ProcessPlanCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_create — Create a manufacturing process plan."""
    if payload.document_id and not await db.get(Document, payload.document_id):
        raise HTTPException(404, "Document not found")
    if payload.bom_id and not await db.get(BOM, payload.bom_id):
        raise HTTPException(404, "BOM not found")

    plan = ManufacturingProcessPlan(**payload.model_dump(by_alias=False))
    db.add(plan)
    await db.flush()
    plan_node = await _get_or_create_process_plan_node(db, plan)
    if payload.document_id:
        document_node = await _get_document_node(db, payload.document_id)
        if document_node:
            await _create_edge(
                db,
                source_id=plan_node.id,
                target_id=document_node.id,
                edge_type="derived_from",
                reason="Process plan was created from document context",
                source_document_id=payload.document_id,
            )
    await log_action(
        db,
        action="tech.process_plan_create",
        entity_type="manufacturing_process_plan",
        entity_id=plan.id,
        details={"node_id": str(plan_node.id), "product_name": plan.product_name},
    )
    await db.commit()
    await db.refresh(plan)
    return plan


@router.post(
    "/process-plans/draft-from-document",
    response_model=ProcessPlanDraftFromDocumentResponse,
    status_code=201,
)
async def draft_process_plan_from_document(
    payload: ProcessPlanDraftFromDocumentRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_draft_from_document — Draft process plan from memory."""
    document = await db.get(Document, payload.document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if payload.rebuild_existing:
        existing_result = await db.execute(
            select(ManufacturingProcessPlan).where(
                ManufacturingProcessPlan.document_id == payload.document_id,
                ManufacturingProcessPlan.status == "draft",
            )
        )
        for existing in existing_result.scalars().all():
            await db.delete(existing)
        await db.flush()

    mentions = await _mentions_by_type(db, payload.document_id)
    product_name = payload.product_name or _product_name_from_document(document)
    material = _first_value(mentions, "material")
    standards = mentions.get("standard", [])

    plan = ManufacturingProcessPlan(
        document_id=payload.document_id,
        product_name=product_name,
        product_code=payload.product_code,
        status="draft",
        standard_system="ЕСТД",
        route_summary=_route_summary(mentions),
        material=material,
        quality_requirements=_quality_requirements(standards),
        created_by=payload.created_by,
        metadata_={"source": "draft_from_document", "document_id": str(payload.document_id)},
    )
    db.add(plan)
    await db.flush()

    resources_created = 0
    machine_resource = None
    tool_resource = None
    fixture_resource = None
    if machine_name := _first_value(mentions, "machine"):
        machine_resource, created = await _get_or_create_resource(
            db,
            resource_type="machine",
            name=machine_name,
        )
        resources_created += int(created)
    if tool_name := _first_value(mentions, "tool"):
        tool_resource, created = await _get_or_create_resource(
            db,
            resource_type="tool",
            name=tool_name,
        )
        resources_created += int(created)
    if fixture_name := _first_value(mentions, "fixture"):
        fixture_resource, created = await _get_or_create_resource(
            db,
            resource_type="fixture",
            name=fixture_name,
        )
        resources_created += int(created)

    operations_created = 0
    for operation_payload in _draft_operations(
        mentions,
        machine_resource_id=machine_resource.id if machine_resource else None,
        tool_resource_id=tool_resource.id if tool_resource else None,
        fixture_resource_id=fixture_resource.id if fixture_resource else None,
    ):
        operation = ManufacturingOperation(process_plan_id=plan.id, **operation_payload)
        db.add(operation)
        await db.flush()
        await _link_operation_graph(db, plan, operation)
        operations_created += 1

    plan_node = await _get_or_create_process_plan_node(db, plan)
    document_node = await _get_document_node(db, payload.document_id)
    if document_node:
        await _create_edge(
            db,
            source_id=plan_node.id,
            target_id=document_node.id,
            edge_type="derived_from",
            reason="Draft process plan was created from document memory",
            source_document_id=payload.document_id,
        )

    await log_action(
        db,
        action="tech.process_plan_draft_from_document",
        entity_type="manufacturing_process_plan",
        entity_id=plan.id,
        details={
            "document_id": str(payload.document_id),
            "operations_created": operations_created,
            "resources_created": resources_created,
        },
    )
    await db.commit()

    detail = await _load_process_plan_detail(db, plan.id)
    return ProcessPlanDraftFromDocumentResponse(
        process_plan=detail,
        resources_created=resources_created,
        operations_created=operations_created,
        source_mentions=mentions,
    )


@router.get("/process-plans/{plan_id}", response_model=ProcessPlanDetail)
async def get_process_plan(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_get — Get process plan with operations and norms."""
    plan = await _load_process_plan_detail(db, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")
    return plan


@router.get(
    "/process-plans/{plan_id}/export",
    summary="Export process plan (TechCard) to Excel or HTML.",
    response_class=__import__("fastapi").responses.StreamingResponse,
)
async def export_process_plan(
    plan_id: uuid.UUID,
    format: str = Query(default="excel", pattern="^(excel|html)$"),
    db: AsyncSession = Depends(get_db),
):
    """Export a ProcessPlan as an Excel workbook (TechCard) or printable HTML (RouteCard)."""
    import io

    from fastapi.responses import StreamingResponse

    plan = await _load_process_plan_detail(db, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")

    if format == "excel":
        content = _build_techcard_excel(plan)
        filename = f"techcard_{plan.product_code or str(plan_id)[:8]}.xlsx"
        return StreamingResponse(
            io.BytesIO(content),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    else:
        html = _build_routecard_html(plan)
        filename = f"routecard_{plan.product_code or str(plan_id)[:8]}.html"
        return StreamingResponse(
            io.BytesIO(html.encode("utf-8")),
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


def _build_techcard_excel(plan: ProcessPlanDetail) -> bytes:
    """Generate a ГОСТ-style TechCard Excel workbook."""
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "Техкарта"

    thin = Side(style="thin")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    bold = Font(bold=True, size=10)
    normal = Font(size=10)

    def _cell(row, col, value, font=None, fill=None, wrap=False, align="left"):
        c = ws.cell(row=row, column=col, value=value)
        c.border = border
        c.font = font or normal
        c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if fill:
            c.fill = fill
        return c

    # Title block
    ws.merge_cells("A1:H1")
    c = ws.cell(row=1, column=1, value="ТЕХНОЛОГИЧЕСКАЯ КАРТА")
    c.font = Font(bold=True, size=14)
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24

    meta = [
        ("Изделие:", plan.product_name),
        ("Код:", plan.product_code or "—"),
        ("Версия:", plan.version),
        ("Материал:", plan.material or "—"),
        ("Заготовка:", plan.blank_type or "—"),
        ("Статус:", plan.status),
        ("Стандарт:", plan.standard_system),
    ]
    for i, (label, val) in enumerate(meta, start=2):
        ws.cell(row=i, column=1, value=label).font = bold
        ws.merge_cells(f"B{i}:H{i}")
        ws.cell(row=i, column=2, value=val).font = normal

    if plan.route_summary:
        row = len(meta) + 2
        ws.cell(row=row, column=1, value="Маршрут:").font = bold
        ws.merge_cells(f"B{row}:H{row}")
        c = ws.cell(row=row, column=2, value=plan.route_summary)
        c.font = normal
        c.alignment = Alignment(wrap_text=True)

    # Operations header
    op_start = len(meta) + 4
    headers = [
        "№",
        "Код",
        "Наименование операции",
        "Тип",
        "t пз (мин)",
        "t оп (мин)",
        "t труд (мин)",
        "Требования",
    ]
    ws.row_dimensions[op_start].height = 18
    for col, h in enumerate(headers, 1):
        _cell(op_start, col, h, font=header_font, fill=header_fill, align="center")

    from openpyxl.utils import get_column_letter

    col_widths = [5, 8, 40, 15, 10, 10, 12, 40]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    for i, op in enumerate(getattr(plan, "operations", []), start=1):
        row = op_start + i
        _cell(row, 1, op.sequence_no, align="center")
        _cell(row, 2, op.operation_code or "")
        _cell(row, 3, op.name, wrap=True)
        _cell(row, 4, op.operation_type or "")
        _cell(row, 5, round(op.setup_minutes or 0, 2), align="center")
        _cell(row, 6, round(op.machine_minutes or 0, 2), align="center")
        _cell(row, 7, round(op.labor_minutes or 0, 2), align="center")
        ctrl = " | ".join(filter(None, [op.control_requirements, op.safety_requirements]))
        _cell(row, 8, ctrl, wrap=True)
        ws.row_dimensions[row].height = max(18, min(60, len(op.name or "") // 3))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_routecard_html(plan: ProcessPlanDetail) -> str:
    """Generate a printable HTML RouteCard (маршрутная карта)."""
    import html as _html

    def e(v):
        return _html.escape(str(v or "—"))

    ops_rows = ""
    total_setup = total_machine = total_labor = 0.0
    for op in getattr(plan, "operations", []):
        setup = op.setup_minutes or 0
        machine = op.machine_minutes or 0
        labor = op.labor_minutes or 0
        total_setup += setup
        total_machine += machine
        total_labor += labor
        ops_rows += f"""
        <tr>
          <td class="center">{e(op.sequence_no)}</td>
          <td>{e(op.operation_code)}</td>
          <td>{e(op.name)}</td>
          <td>{e(op.operation_type)}</td>
          <td>{e(op.setup_description)}</td>
          <td class="center">{setup:.1f}</td>
          <td class="center">{machine:.1f}</td>
          <td class="center">{labor:.1f}</td>
        </tr>"""

    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="UTF-8">
<title>Маршрутная карта — {e(plan.product_name)}</title>
<style>
  body {{ font-family: Arial, sans-serif; font-size: 10pt; margin: 20px; color: #111; }}
  h1 {{ font-size: 14pt; text-align: center; margin-bottom: 4px; }}
  .meta {{ border-collapse: collapse; margin-bottom: 16px; width: 100%; }}
  .meta td {{ padding: 3px 8px; border: 1px solid #ccc; }}
  .meta .label {{ font-weight: bold; width: 120px; background: #f0f4f8; }}
  table.ops {{ border-collapse: collapse; width: 100%; margin-top: 12px; }}
  table.ops th {{ background: #1e3a5f; color: white; padding: 5px; text-align: center; border: 1px solid #999; font-size: 9pt; }}
  table.ops td {{ border: 1px solid #ccc; padding: 4px 6px; font-size: 9pt; vertical-align: top; }}
  table.ops .center {{ text-align: center; }}
  table.ops tr:nth-child(even) {{ background: #f8fafc; }}
  .totals td {{ font-weight: bold; background: #e8f0fe; }}
  @media print {{ body {{ margin: 10mm; }} }}
</style>
</head><body>
<h1>МАРШРУТНАЯ КАРТА</h1>
<table class="meta">
  <tr><td class="label">Изделие</td><td>{e(plan.product_name)}</td>
      <td class="label">Код</td><td>{e(plan.product_code)}</td></tr>
  <tr><td class="label">Версия</td><td>{e(plan.version)}</td>
      <td class="label">Статус</td><td>{e(plan.status)}</td></tr>
  <tr><td class="label">Материал</td><td>{e(plan.material)}</td>
      <td class="label">Заготовка</td><td>{e(plan.blank_type)}</td></tr>
  <tr><td class="label">Стандарт</td><td>{e(plan.standard_system)}</td>
      <td class="label">Требования</td><td>{e(plan.quality_requirements)}</td></tr>
</table>
<table class="ops">
  <thead>
    <tr>
      <th>№</th><th>Код</th><th>Наименование операции</th><th>Тип</th>
      <th>Описание перехода</th><th>t пз</th><th>t оп</th><th>t труд</th>
    </tr>
  </thead>
  <tbody>
    {ops_rows}
    <tr class="totals">
      <td colspan="5" style="text-align:right">ИТОГО (мин):</td>
      <td class="center">{total_setup:.1f}</td>
      <td class="center">{total_machine:.1f}</td>
      <td class="center">{total_labor:.1f}</td>
    </tr>
  </tbody>
</table>
</body></html>"""


@router.post("/process-plans/{plan_id}/approve", response_model=ProcessPlanOut)
async def approve_process_plan(
    plan_id: uuid.UUID,
    payload: ProcessPlanApproveRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_approve — Approve process plan after review."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")
    if plan.status == "approved":
        return plan
    if getattr(plan, "normcontrol_status", None) == "failed":
        raise HTTPException(
            422, detail="Normcontrol has open errors — resolve them before approving"
        )

    plan.status = "approved"
    plan.approved_by = payload.approved_by
    plan.approved_at = datetime.now(UTC)
    metadata = dict(plan.metadata_ or {})
    if payload.comment:
        metadata["approval_comment"] = payload.comment
    plan.metadata_ = metadata

    plan_node = await _get_or_create_process_plan_node(db, plan)
    plan_node.metadata_ = {
        **(plan_node.metadata_ or {}),
        "status": "approved",
        "approved_by": payload.approved_by,
    }
    await log_action(
        db,
        action="tech.process_plan_approve",
        entity_type="manufacturing_process_plan",
        entity_id=plan.id,
        details={"approved_by": payload.approved_by},
    )
    await db.commit()
    await db.refresh(plan)
    return plan


@router.post("/process-plans/{plan_id}/validate", response_model=TechnologyCheckResponse)
async def validate_process_plan(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.process_plan_validate — Validate manufacturability and completeness."""
    plan = await _load_process_plan_detail(db, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")

    previous = await db.execute(
        select(ManufacturingCheckResult).where(
            ManufacturingCheckResult.process_plan_id == plan_id,
            ManufacturingCheckResult.status == "open",
        )
    )
    for check in previous.scalars().all():
        check.status = "superseded"

    checks = _build_process_plan_checks(plan)
    for check in checks:
        db.add(ManufacturingCheckResult(process_plan_id=plan_id, **check))
    await db.flush()

    result = await db.execute(
        select(ManufacturingCheckResult)
        .where(
            ManufacturingCheckResult.process_plan_id == plan_id,
            ManufacturingCheckResult.status == "open",
        )
        .order_by(ManufacturingCheckResult.severity, ManufacturingCheckResult.created_at)
    )
    saved_checks = list(result.scalars().all())
    await log_action(
        db,
        action="tech.process_plan_validate",
        entity_type="manufacturing_process_plan",
        entity_id=plan_id,
        details={"checks": len(saved_checks)},
    )
    await db.commit()
    return _technology_check_response(plan_id, saved_checks)


@router.post(
    "/process-plans/{plan_id}/estimate-norms", response_model=ProcessPlanEstimateNormsResponse
)
async def estimate_process_plan_norms(
    plan_id: uuid.UUID,
    payload: ProcessPlanEstimateNormsRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.norm_estimate_suggest — Suggest operation time and cutting parameters."""
    plan = await _load_process_plan_detail(db, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")

    existing_by_operation = {
        estimate.operation_id
        for estimate in plan.norm_estimates
        if estimate.operation_id is not None
    }
    estimates: list[ManufacturingNormEstimate] = []
    skipped_existing = 0
    for operation in plan.operations:
        if operation.id in existing_by_operation and not payload.overwrite_existing:
            skipped_existing += 1
            continue
        suggestion = _estimate_operation_norm(operation, batch_size=payload.batch_size)
        if operation.cutting_parameters is None and suggestion["cutting_parameters"]:
            operation.cutting_parameters = suggestion["cutting_parameters"]
        estimate = ManufacturingNormEstimate(
            process_plan_id=plan_id,
            operation_id=operation.id,
            setup_minutes=suggestion["setup_minutes"],
            machine_minutes=suggestion["machine_minutes"],
            labor_minutes=suggestion["labor_minutes"],
            batch_size=payload.batch_size,
            confidence=suggestion["confidence"],
            method="deterministic_technology_heuristic",
            assumptions=suggestion["assumptions"],
            created_by=payload.created_by,
            metadata_={"status": "proposed", "operation_type": operation.operation_type},
        )
        db.add(estimate)
        await db.flush()
        estimates.append(estimate)

    await log_action(
        db,
        action="tech.norm_estimate_suggest",
        entity_type="manufacturing_process_plan",
        entity_id=plan_id,
        details={"created": len(estimates), "skipped_existing": skipped_existing},
    )
    await db.commit()
    for estimate in estimates:
        await db.refresh(estimate)
    return ProcessPlanEstimateNormsResponse(
        process_plan_id=plan_id,
        estimates=estimates,
        created=len(estimates),
        skipped_existing=skipped_existing,
    )


@router.post("/process-plans/{plan_id}/operations", response_model=OperationOut, status_code=201)
async def add_operation(
    plan_id: uuid.UUID,
    payload: OperationCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.operation_add — Add a process operation and graph links."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Process plan not found")
    await _validate_resource_refs(db, payload)

    operation: ManufacturingOperation | None = None
    if plan.status == "draft":
        operation = (
            (
                await db.execute(
                    select(ManufacturingOperation)
                    .where(
                        ManufacturingOperation.process_plan_id == plan_id,
                        ManufacturingOperation.sequence_no == payload.sequence_no,
                    )
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )

    if operation is not None:
        for field, value in payload.model_dump(exclude_unset=True, by_alias=False).items():
            if value is not None:
                setattr(operation, field, value)
        await db.flush()
    else:
        operation = ManufacturingOperation(
            process_plan_id=plan_id,
            **payload.model_dump(by_alias=False),
        )
        db.add(operation)
        await db.flush()
    await _link_operation_graph(db, plan, operation)
    await log_action(
        db,
        action="tech.operation_add",
        entity_type="manufacturing_operation",
        entity_id=operation.id,
        details={"process_plan_id": str(plan_id), "sequence_no": operation.sequence_no},
    )
    await db.commit()
    await db.refresh(operation)
    return operation


@router.post(
    "/process-plans/{plan_id}/norm-estimates", response_model=NormEstimateOut, status_code=201
)
async def create_norm_estimate(
    plan_id: uuid.UUID,
    payload: NormEstimateCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.norm_estimate_create — Create labor and machine time estimate."""
    if not await db.get(ManufacturingProcessPlan, plan_id):
        raise HTTPException(404, "Process plan not found")
    if payload.operation_id:
        operation = await db.get(ManufacturingOperation, payload.operation_id)
        if not operation or operation.process_plan_id != plan_id:
            raise HTTPException(404, "Operation not found in process plan")

    estimate = ManufacturingNormEstimate(
        process_plan_id=plan_id,
        **payload.model_dump(by_alias=False),
    )
    db.add(estimate)
    await db.flush()
    await log_action(
        db,
        action="tech.norm_estimate_create",
        entity_type="manufacturing_norm_estimate",
        entity_id=estimate.id,
        details={"process_plan_id": str(plan_id), "confidence": estimate.confidence},
    )
    await db.commit()
    await db.refresh(estimate)
    return estimate


@router.post("/norm-estimates/{estimate_id}/approve", response_model=NormEstimateOut)
async def approve_norm_estimate(
    estimate_id: uuid.UUID,
    payload: NormEstimateApproveRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.norm_estimate_approve — Approve labor and machine time estimate."""
    estimate = await db.get(ManufacturingNormEstimate, estimate_id)
    if not estimate:
        raise HTTPException(404, "Norm estimate not found")
    metadata = dict(estimate.metadata_ or {})
    metadata["status"] = "approved"
    metadata["approved_by"] = payload.approved_by
    metadata["approved_at"] = datetime.now(UTC).isoformat()
    if payload.comment:
        metadata["approval_comment"] = payload.comment
    estimate.metadata_ = metadata
    await log_action(
        db,
        action="tech.norm_estimate_approve",
        entity_type="manufacturing_norm_estimate",
        entity_id=estimate.id,
        details={"approved_by": payload.approved_by},
    )
    await db.commit()
    await db.refresh(estimate)
    return estimate


@router.post("/corrections", response_model=TechnologyCorrectionOut, status_code=201)
async def record_correction(
    payload: TechnologyCorrectionCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.correction_record — Record a human correction for learning."""
    await _validate_correction_refs(db, payload)
    correction = TechnologyCorrection(**payload.model_dump(by_alias=False))
    db.add(correction)
    await db.flush()
    await log_action(
        db,
        action="tech.correction_record",
        entity_type="technology_correction",
        entity_id=correction.id,
        details={
            "target_entity_type": correction.entity_type,
            "field_name": correction.field_name,
        },
    )
    await db.commit()
    await db.refresh(correction)
    return correction


@router.get("/learning-suggestions", response_model=LearningSuggestionResponse)
async def list_learning_suggestions(
    min_occurrences: int = Query(3, ge=2, le=20),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.learning_suggest — Suggest rules from repeated corrections."""
    result = await db.execute(
        select(
            TechnologyCorrection.entity_type,
            TechnologyCorrection.field_name,
            TechnologyCorrection.old_value,
            TechnologyCorrection.new_value,
            func.count(TechnologyCorrection.id).label("occurrences"),
        )
        .group_by(
            TechnologyCorrection.entity_type,
            TechnologyCorrection.field_name,
            TechnologyCorrection.old_value,
            TechnologyCorrection.new_value,
        )
        .having(func.count(TechnologyCorrection.id) >= min_occurrences)
        .order_by(func.count(TechnologyCorrection.id).desc())
        .limit(limit)
    )
    suggestions = [
        _learning_suggestion(
            entity_type=row.entity_type,
            field_name=row.field_name,
            old_value=row.old_value,
            new_value=row.new_value,
            occurrences=row.occurrences,
            min_occurrences=min_occurrences,
        )
        for row in result.all()
    ]
    return LearningSuggestionResponse(suggestions=suggestions, total=len(suggestions))


@router.get("/learning-rules", response_model=LearningRuleListResponse)
async def list_learning_rules(
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.learning_rule_list — List proposed and active learning rules."""
    query = select(TechnologyLearningRule)
    count_query = select(func.count()).select_from(TechnologyLearningRule)
    if status:
        query = query.where(TechnologyLearningRule.status == status)
        count_query = count_query.where(TechnologyLearningRule.status == status)
    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(
        query.order_by(TechnologyLearningRule.created_at.desc()).offset(offset).limit(limit)
    )
    return LearningRuleListResponse(items=list(result.scalars().all()), total=total)


@router.post("/learning-rules", response_model=LearningRuleOut, status_code=201)
async def create_learning_rule(
    payload: LearningRuleCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.learning_rule_create — Save a proposed learning rule."""
    rule = TechnologyLearningRule(**payload.model_dump(by_alias=False))
    db.add(rule)
    await db.flush()
    await log_action(
        db,
        action="tech.learning_rule_create",
        entity_type="technology_learning_rule",
        entity_id=rule.id,
        details={"entity_type": rule.entity_type, "field_name": rule.field_name},
    )
    await db.commit()
    await db.refresh(rule)
    return rule


@router.post("/learning-rules/reflect", response_model=LearningRuleOut)
async def reflect_learning_rule(
    payload: LearningRuleReflectRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.learning_rule_reflect — internal, not agent-exposed.

    Reflection loop: the orchestrator calls this after a turn that needed a
    retry AND the retry actually fixed it (see
    orchestrator._maybe_record_reflection_lesson) — one call per confirmed
    fix. Idempotent by (rule_type='behavior', entity_type, field_name): the
    first occurrence creates a proposed rule; each repeat reinforces it
    (occurrences++, trigger_keywords merged) and self-promotes to active once
    `activate_after` confirmations are reached — mirrors the recipe
    self-learning draft-to-active lifecycle (recipes.py: _ACTIVATE_AFTER), so
    a single fluke retry can't pollute the system prompt, but a genuinely
    repeated pattern gets acted on without waiting for a human to click
    "activate". Active rules are what _inject_learning_rules (agent_loop.py)
    surfaces to the worker on future similar turns.
    """
    existing = (
        await db.execute(
            select(TechnologyLearningRule).where(
                TechnologyLearningRule.rule_type == "behavior",
                TechnologyLearningRule.entity_type == payload.entity_type,
                TechnologyLearningRule.field_name == payload.field_name,
            )
        )
    ).scalar_one_or_none()

    if existing:
        existing.occurrences += 1
        existing.replacement_value = payload.lesson
        existing.confidence = min(1.0, existing.occurrences / max(payload.activate_after, 1))
        meta = dict(existing.metadata_ or {})
        triggers = set(meta.get("trigger_keywords") or [])
        triggers.update(payload.trigger_keywords)
        meta["trigger_keywords"] = sorted(triggers)[:20]
        existing.metadata_ = meta
        if existing.status == "proposed" and existing.occurrences >= payload.activate_after:
            existing.status = "active"
            existing.activated_by = "reflection_loop"
            existing.activated_at = datetime.now(UTC)
        rule = existing
    else:
        rule = TechnologyLearningRule(
            rule_type="behavior",
            entity_type=payload.entity_type,
            field_name=payload.field_name,
            replacement_value=payload.lesson,
            confidence=min(1.0, 1 / max(payload.activate_after, 1)),
            occurrences=1,
            status="proposed",
            suggested_by="reflection_loop",
            metadata_={"trigger_keywords": payload.trigger_keywords[:20]},
        )
        db.add(rule)

    await db.flush()
    await log_action(
        db,
        action="tech.learning_rule_reflect",
        entity_type="technology_learning_rule",
        entity_id=rule.id,
        details={
            "field_name": rule.field_name,
            "occurrences": rule.occurrences,
            "status": rule.status,
        },
    )
    await db.commit()
    await db.refresh(rule)
    return rule


@router.post("/learning-rules/{rule_id}/activate", response_model=LearningRuleOut)
async def activate_learning_rule(
    rule_id: uuid.UUID,
    payload: LearningRuleActivateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.learning_rule_activate — Activate a proposed learning rule."""
    rule = await db.get(TechnologyLearningRule, rule_id)
    if not rule:
        raise HTTPException(404, "Learning rule not found")
    if rule.status == "active":
        return rule
    rule.status = "active"
    rule.activated_by = payload.activated_by
    rule.activated_at = datetime.now(UTC)
    metadata = dict(rule.metadata_ or {})
    if payload.comment:
        metadata["activation_comment"] = payload.comment
    rule.metadata_ = metadata
    await log_action(
        db,
        action="tech.learning_rule_activate",
        entity_type="technology_learning_rule",
        entity_id=rule.id,
        details={"activated_by": payload.activated_by},
    )
    await db.commit()
    await db.refresh(rule)
    return rule


@router.post("/learning-rules/{rule_id}/reject", response_model=LearningRuleOut)
async def reject_learning_rule(
    rule_id: uuid.UUID,
    payload: LearningRuleRejectRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reject a proposed learning rule so it leaves the review queue."""
    rule = await db.get(TechnologyLearningRule, rule_id)
    if not rule:
        raise HTTPException(404, "Learning rule not found")
    if rule.status == "active":
        raise HTTPException(400, "Active learning rule cannot be rejected")
    rule.status = "rejected"
    metadata = dict(rule.metadata_ or {})
    metadata.update(
        {
            "rejected_by": payload.rejected_by,
            "rejected_at": datetime.now(UTC).isoformat(),
        }
    )
    if payload.comment:
        metadata["rejection_comment"] = payload.comment
    rule.metadata_ = metadata
    await log_action(
        db,
        action="tech.learning_rule_reject",
        entity_type="technology_learning_rule",
        entity_id=rule.id,
        details={"rejected_by": payload.rejected_by},
    )
    await db.commit()
    await db.refresh(rule)
    return rule


async def _validate_resource_refs(db: AsyncSession, payload: OperationCreate) -> None:
    for resource_id in (
        payload.machine_resource_id,
        payload.tool_resource_id,
        payload.fixture_resource_id,
    ):
        if resource_id and not await db.get(ManufacturingResource, resource_id):
            raise HTTPException(404, "Manufacturing resource not found")


async def _validate_correction_refs(
    db: AsyncSession,
    payload: TechnologyCorrectionCreate,
) -> None:
    if payload.source_document_id and not await db.get(Document, payload.source_document_id):
        raise HTTPException(404, "Source document not found")
    if payload.process_plan_id and not await db.get(
        ManufacturingProcessPlan, payload.process_plan_id
    ):
        raise HTTPException(404, "Process plan not found")
    if payload.operation_id and not await db.get(ManufacturingOperation, payload.operation_id):
        raise HTTPException(404, "Operation not found")


async def _load_process_plan_detail(
    db: AsyncSession,
    plan_id: uuid.UUID,
) -> ManufacturingProcessPlan | None:
    result = await db.execute(
        select(ManufacturingProcessPlan)
        .where(ManufacturingProcessPlan.id == plan_id)
        .options(
            selectinload(ManufacturingProcessPlan.operations),
            selectinload(ManufacturingProcessPlan.norm_estimates),
        )
    )
    return result.scalar_one_or_none()


async def _mentions_by_type(db: AsyncSession, document_id: uuid.UUID) -> dict[str, list[str]]:
    result = await db.execute(
        select(EntityMention)
        .where(EntityMention.document_id == document_id)
        .order_by(EntityMention.entity_type, EntityMention.start_offset)
    )
    values: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()
    for mention in result.scalars().all():
        key = (mention.entity_type, mention.mention_text.lower())
        if key in seen:
            continue
        seen.add(key)
        values.setdefault(mention.entity_type, []).append(mention.mention_text)
    return values


async def _get_or_create_resource(
    db: AsyncSession,
    *,
    resource_type: str,
    name: str,
) -> tuple[ManufacturingResource, bool]:
    result = await db.execute(
        select(ManufacturingResource).where(
            ManufacturingResource.resource_type == resource_type,
            ManufacturingResource.name == name,
        )
    )
    resource = result.scalar_one_or_none()
    if resource:
        return resource, False
    resource = ManufacturingResource(
        resource_type=resource_type,
        name=name,
        status="active",
        metadata_={"source": "draft_from_document"},
    )
    db.add(resource)
    await db.flush()
    await _get_or_create_resource_node(db, resource)
    return resource, True


def _draft_operations(
    mentions: dict[str, list[str]],
    *,
    machine_resource_id: uuid.UUID | None,
    tool_resource_id: uuid.UUID | None,
    fixture_resource_id: uuid.UUID | None,
) -> list[dict]:
    operations: list[dict] = []
    if mentions.get("material"):
        operations.append(
            {
                "sequence_no": 10,
                "operation_code": "010",
                "name": "Заготовительная",
                "operation_type": "blank_preparation",
                "transition_text": "Подготовить заготовку по материалу документа.",
                "control_requirements": "Проверить марку материала и состояние заготовки.",
            }
        )

    machine_name = _first_value(mentions, "machine") or ""
    tool_name = _first_value(mentions, "tool") or ""
    operation_type = _operation_type(machine_name, tool_name)
    operations.append(
        {
            "sequence_no": 20,
            "operation_code": "020",
            "name": _operation_name(operation_type),
            "operation_type": operation_type,
            "machine_resource_id": machine_resource_id,
            "tool_resource_id": tool_resource_id,
            "fixture_resource_id": fixture_resource_id,
            "transition_text": "Выполнить основную механическую обработку по чертежу.",
            "control_requirements": "Контролировать размеры и шероховатость после обработки.",
            "metadata_": {"source": "draft_from_document"},
        }
    )

    if mentions.get("standard"):
        operations.append(
            {
                "sequence_no": 90,
                "operation_code": "090",
                "name": "Контрольная",
                "operation_type": "quality_control",
                "transition_text": "Проверить изделие по указанным стандартам и требованиям.",
                "control_requirements": "; ".join(mentions["standard"]),
                "metadata_": {"source": "draft_from_document"},
            }
        )
    return operations


def _build_process_plan_checks(plan: ManufacturingProcessPlan) -> list[dict]:
    checks: list[dict] = []
    if not plan.material:
        checks.append(
            _check(
                "missing_material",
                "critical",
                "В техпроцессе не указан материал.",
                "Укажите марку материала и стандарт/ТУ перед утверждением.",
            )
        )
    if not plan.operations:
        checks.append(
            _check(
                "missing_operations",
                "critical",
                "В техпроцессе нет операций.",
                "Добавьте маршрутные операции по ЕСТД.",
            )
        )
        return checks

    operation_types = {operation.operation_type for operation in plan.operations}
    if "quality_control" not in operation_types:
        checks.append(
            _check(
                "missing_quality_control",
                "warning",
                "В маршруте нет контрольной операции.",
                "Добавьте контроль размеров, шероховатости и требований чертежа.",
            )
        )

    for operation in plan.operations:
        if operation.operation_type in {"turning", "milling", "drilling", "grinding", "machining"}:
            if not operation.machine_resource_id:
                checks.append(
                    _check(
                        "missing_machine",
                        "critical",
                        f"Операция {operation.sequence_no} не содержит станок.",
                        "Назначьте подходящее оборудование (tech.auto_equip_tp или tech.operation_update).",
                        operation_id=operation.id,
                    )
                )
            has_cutting_link = False
            try:
                insp = sa_inspect(operation)
                if "tooling_links" not in insp.unloaded:
                    loaded_links = insp.attrs.tooling_links.loaded_value
                    if isinstance(loaded_links, list):
                        has_cutting_link = any(
                            getattr(link, "role", None) == "cutting" for link in loaded_links
                        )
            except Exception:  # noqa: BLE001
                has_cutting_link = False
            if not operation.tool_resource_id and not has_cutting_link:
                checks.append(
                    _check(
                        "missing_tool",
                        "warning",
                        f"Операция {operation.sequence_no} не содержит режущий инструмент.",
                        "Назначьте инструмент или укажите причину отсутствия.",
                        operation_id=operation.id,
                    )
                )
            if not operation.control_requirements:
                checks.append(
                    _check(
                        "missing_operation_control",
                        "warning",
                        f"Операция {operation.sequence_no} не содержит контрольные требования.",
                        "Укажите контролируемые размеры, допуски или стандарт контроля.",
                        operation_id=operation.id,
                    )
                )

    operation_ids_with_norms = {
        estimate.operation_id for estimate in plan.norm_estimates if estimate.operation_id
    }
    for operation in plan.operations:
        if operation.id not in operation_ids_with_norms and not (
            operation.machine_minutes
            or operation.labor_minutes
            or getattr(operation, "to_minutes", None)
            or getattr(operation, "tsht_minutes", None)
        ):
            checks.append(
                _check(
                    "missing_norm",
                    "warning",
                    f"Для операции {operation.sequence_no} нет нормы времени.",
                    "Добавьте норму времени или расчетное допущение.",
                    operation_id=operation.id,
                )
            )
    return checks


def _check(
    check_code: str,
    severity: str,
    message: str,
    recommendation: str,
    *,
    operation_id: uuid.UUID | None = None,
) -> dict:
    return {
        "operation_id": operation_id,
        "check_code": check_code,
        "severity": severity,
        "status": "open",
        "message": message,
        "recommendation": recommendation,
        "created_by": "system",
        "metadata_": {"method": "deterministic_technology_checks"},
    }


def _technology_check_response(
    plan_id: uuid.UUID,
    checks: list[ManufacturingCheckResult],
) -> TechnologyCheckResponse:
    return TechnologyCheckResponse(
        process_plan_id=plan_id,
        checks=checks,
        total=len(checks),
        critical=sum(1 for check in checks if check.severity == "critical"),
        warnings=sum(1 for check in checks if check.severity == "warning"),
    )


def _learning_suggestion(
    *,
    entity_type: str,
    field_name: str,
    old_value: str | None,
    new_value: str | None,
    occurrences: int,
    min_occurrences: int,
) -> LearningSuggestionOut:
    confidence = min(0.95, 0.55 + (occurrences - min_occurrences + 1) * 0.1)
    return LearningSuggestionOut(
        suggestion_type="normalization_rule",
        entity_type=entity_type,
        field_name=field_name,
        old_value=old_value,
        new_value=new_value,
        occurrences=occurrences,
        confidence=round(confidence, 2),
        recommendation=(
            f"Повторяющаяся правка поля {field_name}: "
            f"{old_value or '<empty>'} -> {new_value or '<empty>'}. "
            "Проверьте и добавьте правило нормализации/шаблон."
        ),
    )


def _estimate_operation_norm(
    operation: ManufacturingOperation,
    *,
    batch_size: float,
) -> dict:
    operation_type = operation.operation_type or "machining"
    base = {
        "blank_preparation": (8.0, 6.0, 12.0),
        "turning": (15.0, 22.0, 28.0),
        "milling": (18.0, 26.0, 32.0),
        "drilling": (10.0, 14.0, 18.0),
        "grinding": (20.0, 30.0, 36.0),
        "quality_control": (5.0, 0.0, 12.0),
        "machining": (15.0, 24.0, 30.0),
    }.get(operation_type, (12.0, 18.0, 24.0))
    setup_minutes, machine_minutes, labor_minutes = base
    batch_factor = max(1.0, batch_size)
    per_part_setup = setup_minutes / batch_factor
    confidence = 0.55
    cutting_parameters = _cutting_parameters_for(operation_type)
    assumptions = [
        "Предварительная эвристика для чернового планирования.",
        "Требует проверки технологом и утверждения нормы.",
        f"Партия: {batch_size:g}.",
    ]
    return {
        "setup_minutes": round(per_part_setup, 2),
        "machine_minutes": machine_minutes,
        "labor_minutes": labor_minutes,
        "confidence": confidence,
        "cutting_parameters": cutting_parameters,
        "assumptions": assumptions,
    }


def _cutting_parameters_for(operation_type: str) -> dict | None:
    if operation_type == "turning":
        return {"vc_m_min": 90, "feed_mm_rev": 0.25, "depth_mm": 1.5}
    if operation_type == "milling":
        return {"vc_m_min": 120, "feed_mm_tooth": 0.08, "depth_mm": 1.0}
    if operation_type == "drilling":
        return {"vc_m_min": 45, "feed_mm_rev": 0.18}
    if operation_type == "grinding":
        return {"wheel_speed_m_s": 30, "feed_mm_pass": 0.02}
    return None


def _operation_type(machine_name: str, tool_name: str) -> str:
    text = f"{machine_name} {tool_name}".lower()
    if "токар" in text or "резец" in text:
        return "turning"
    if "фрез" in text:
        return "milling"
    if "сверл" in text:
        return "drilling"
    if "шлиф" in text:
        return "grinding"
    return "machining"


def _operation_name(operation_type: str) -> str:
    names = {
        "turning": "Токарная",
        "milling": "Фрезерная",
        "drilling": "Сверлильная",
        "grinding": "Шлифовальная",
        "machining": "Механическая обработка",
    }
    return names.get(operation_type, "Механическая обработка")


def _first_value(values: dict[str, list[str]], key: str) -> str | None:
    items = values.get(key) or []
    return items[0] if items else None


def _product_name_from_document(document: Document) -> str:
    return document.file_name.rsplit(".", 1)[0] or document.file_name


def _route_summary(mentions: dict[str, list[str]]) -> str:
    facts = []
    if material := _first_value(mentions, "material"):
        facts.append(f"материал: {material}")
    if machine := _first_value(mentions, "machine"):
        facts.append(f"оборудование: {machine}")
    if tool := _first_value(mentions, "tool"):
        facts.append(f"инструмент: {tool}")
    return "Черновой маршрут по памяти документа" + (f" ({'; '.join(facts)})" if facts else "")


def _quality_requirements(standards: list[str]) -> str | None:
    if not standards:
        return None
    return "Контроль с учетом стандартов: " + "; ".join(standards)


async def _link_operation_graph(
    db: AsyncSession,
    plan: ManufacturingProcessPlan,
    operation: ManufacturingOperation,
) -> None:
    plan_node = await _get_or_create_process_plan_node(db, plan)
    operation_node = await _get_or_create_operation_node(db, operation)
    await _create_edge(
        db,
        source_id=plan_node.id,
        target_id=operation_node.id,
        edge_type="contains",
        reason="Process plan contains manufacturing operation",
        source_document_id=plan.document_id,
    )

    for resource_id, edge_type in (
        (operation.machine_resource_id, "uses_machine"),
        (operation.tool_resource_id, "uses_tool"),
        (operation.fixture_resource_id, "uses_fixture"),
    ):
        if not resource_id:
            continue
        resource = await db.get(ManufacturingResource, resource_id)
        if not resource:
            continue
        resource_node = await _get_or_create_resource_node(db, resource)
        await _create_edge(
            db,
            source_id=operation_node.id,
            target_id=resource_node.id,
            edge_type=edge_type,
            reason=f"Operation uses {resource.resource_type}",
            source_document_id=plan.document_id,
        )


# ── Epic 7: Agent-driven TP endpoints ────────────────────────────────────────


@router.post("/process-plans/analyze-drawing-document")
async def analyze_drawing_document(
    payload: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Skill: tech.analyze_drawing_document — Visually read an attached drawing image/PDF
    with local VLM and produce ГОСТ ЕСТД MK (Route Card), OK (Operation Card),
    equipment, workholding fixtures, measuring tools, and cutting tool selection
    (local catalogs + warehouse stock + optional web fallback)."""
    import asyncio as _asyncio

    from app.api.tool_catalog import select_tools_for_surface
    from app.db.models import Document
    from app.domain.drawing_process_planner import (
        _estimate_rpm,
        _recommend_equipment_and_fixtures,
        build_clarification_assessment,
        build_drawing_process_reports,
        clean_extracted_material,
        read_drawing_with_vlm,
    )
    from app.domain.tool_selection import classify_iso_material
    from app.storage import download_file

    body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
    raw_doc_id = body.get("document_id") or payload.get("document_id") or payload.get("entity_id")
    if not raw_doc_id:
        raise HTTPException(status_code=422, detail="document_id is required")
    try:
        doc_uuid = uuid.UUID(str(raw_doc_id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid document_id UUID") from exc

    doc = await db.get(Document, doc_uuid)
    if doc is None:
        raise HTTPException(status_code=404, detail="Документ не найден")
    if not doc.storage_path:
        raise HTTPException(status_code=422, detail="У документа отсутствует файл в хранилище")

    file_bytes = await _asyncio.to_thread(download_file, doc.storage_path)
    if not file_bytes:
        raise HTTPException(status_code=422, detail="Не удалось загрузить файл чертежа")

    user_hint = body.get("user_hint") or payload.get("user_hint")
    web_fallback = bool(body.get("web_fallback", payload.get("web_fallback", True)))
    material_override = body.get("material") or payload.get("material")
    blank_type_override = body.get("blank_type") or payload.get("blank_type")
    raw_batch = (
        body.get("batch_size") if body.get("batch_size") is not None else payload.get("batch_size")
    )
    batch_size = int(raw_batch) if raw_batch is not None and str(raw_batch).strip() else None

    analysis, vlm_model = await read_drawing_with_vlm(
        file_bytes,
        mime_type=doc.mime_type,
        file_name=doc.file_name,
        user_hint=str(user_hint) if user_hint else None,
    )
    if material_override and str(material_override).strip():
        clean_mat, clean_conf, _ = clean_extracted_material(str(material_override))
        if clean_mat:
            analysis.material = clean_mat
            analysis.material_confidence = clean_conf
            analysis.unreadable_or_missing = [
                f for f in analysis.unreadable_or_missing if f != "material"
            ]
    if blank_type_override and str(blank_type_override).strip():
        analysis.blank_type = str(blank_type_override).strip()

    iso = classify_iso_material(analysis.material, analysis.hardness_hrc)
    clarification = build_clarification_assessment(
        analysis,
        iso,
        batch_size=batch_size,
        blank_type_override=str(blank_type_override) if blank_type_override else None,
    )
    effective_blank = clarification["inferred_blank_type"]

    # Load real enterprise machines, fixtures, and KIP with passports for accurate matching
    res_rows = (
        (
            await db.execute(
                select(ManufacturingResource)
                .where(ManufacturingResource.status != "deleted")
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    route_card, fixtures_summary, advisories = _recommend_equipment_and_fixtures(
        analysis,
        iso,
        list(res_rows),
        blank_type=effective_blank,
    )

    # Select cutting tools for each recognized surface (cap at 8 surfaces for latency)
    surfaces_to_plan = analysis.surfaces[:8]
    if not surfaces_to_plan:
        # Even if VLM saw no explicit callouts, provide baseline operations by part_class
        from app.domain.drawing_process_planner import ExtractedSurface

        surfaces_to_plan = [
            ExtractedSurface(
                name="Наружная обработка (базовая)"
                if analysis.part_class == "rotational"
                else "Плоскость / контур (базовая)",
                surface_type="external_cylinder"
                if analysis.part_class == "rotational"
                else "plane",
                diameter_mm=analysis.overall_diameter_mm,
                roughness_ra=analysis.general_roughness_ra or 3.2,
            )
        ]

    operation_card: list[dict] = []
    tool_warnings: list[str] = []
    tr_no = 1
    # Only run cutting-tool regimes when material is known; if material is missing,
    # avoid silently inventing Steel 45 regimes and ask the user via `clarify`.
    if analysis.material:
        for surf in surfaces_to_plan:
            sel = await select_tools_for_surface(
                {
                    "surface_type": surf.surface_type,
                    "workpiece_material": analysis.material,
                    "hardness_hrc": analysis.hardness_hrc,
                    "diameter_mm": surf.diameter_mm,
                    "depth_mm": surf.depth_mm,
                    "width_mm": surf.width_mm,
                    "length_mm": surf.length_mm,
                    "roughness_ra": surf.roughness_ra or analysis.general_roughness_ra,
                    "tolerance": surf.tolerance,
                    "thread_spec": surf.thread_spec,
                    "web_fallback": web_fallback,
                    "limit_per_stage": 3,
                },
                db=db,
            )
            for w in sel.get("warnings") or []:
                if w not in tool_warnings:
                    tool_warnings.append(w)
            for st in sel.get("stages") or []:
                local = st.get("catalog_matches") or []
                web = st.get("web_matches") or []
                if local:
                    top = local[0]
                    cat_text = top["name"] + (
                        f" ({top['part_number']})" if top.get("part_number") else ""
                    )
                    if top.get("warehouse_qty"):
                        cat_text += f" [склад: {top['warehouse_qty']:g}]"
                    if top.get("price"):
                        cat_text += f" · {top['price']:g} {top.get('currency') or 'RUB'}"
                    link = top.get("source_url") or ""
                elif web:
                    cat_text = f"[Веб] {web[0]['title']}"
                    link = web[0]["url"]
                else:
                    cat_text = "Требуется подбор у поставщика"
                    link = ""
                rpm = _estimate_rpm(st.get("recommended_vc") or "", surf.diameter_mm)
                operation_card.append(
                    {
                        "transition": f"{tr_no:02d}. {st['stage_label']}",
                        "surface": f"{surf.name}"
                        + (f" ({surf.tolerance})" if surf.tolerance else "")
                        + (f", Ra {surf.roughness_ra}" if surf.roughness_ra else ""),
                        "tool": st["tool_label"],
                        "catalog_or_web": cat_text,
                        "regimes": f"Vc {st['recommended_vc']}; {rpm}",
                        "link": link,
                    }
                )
                tr_no += 1

    reports = build_drawing_process_reports(analysis, iso, route_card, operation_card)
    ready_custom_operations: list[dict] = []
    for item in route_card:
        if not isinstance(item, dict):
            continue
        op_entry: dict = {
            "name": item.get("operation") or item.get("name") or "Операция",
            "operation_type": item.get("operation_type") or "milling",
            "department_code": item.get("department_code") or "Ц02",
            "gost_operation_code": item.get("gost_operation_code") or "4110",
            "transition_text": item.get("content")
            or item.get("transition_text")
            or "Выполнить обработку согласно чертежу.",
            "to_minutes": item.get("to_minutes") or 5.0,
            "tv_minutes": item.get("tv_minutes") or 1.5,
            "tpz_minutes": item.get("tpz_minutes") or 15.0,
        }
        for res_key in ("machine_resource_id", "fixture_resource_id", "measuring_resource_id"):
            if item.get(res_key):
                op_entry[res_key] = item[res_key]
        ready_custom_operations.append(op_entry)

    return {
        "document_id": str(doc.id),
        "file_name": doc.file_name,
        "vlm_model": vlm_model,
        "needs_clarification": clarification["needs_clarification"],
        "missing_fields": clarification["missing_fields"],
        "optional_clarifications": clarification["optional_clarifications"],
        "clarification_questions": clarification["clarification_questions"],
        "equipment_selection_status": clarification["equipment_selection_status"],
        "inferred_blank_type": effective_blank,
        "iso_material": (
            {
                "group": iso.group,
                "label": iso.label,
                "substrate": iso.substrate,
                "coatings": list(iso.coatings),
                "notes": iso.notes,
            }
            if analysis.material
            else None
        ),
        "route_card": route_card,
        "ready_custom_operations": ready_custom_operations,
        "warnings": [*advisories, *tool_warnings],
        "fixtures_summary": fixtures_summary,
        "drawing": analysis.model_dump(),
        "operation_card": operation_card,
        **reports,
    }


@router.post("/process-plans/generate-from-drawing")
async def generate_tp_from_drawing(
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.generate_tp_from_drawing — Full agent-driven TP generation from drawing.
    Queues a Celery pipeline: surface analysis → blank → operations → equipment → norms → normcontrol.
    """
    drawing_id_str = payload.get("drawing_id")
    if not drawing_id_str:
        raise HTTPException(422, detail="drawing_id is required")
    try:
        drawing_id = uuid.UUID(drawing_id_str)
    except (ValueError, AttributeError):
        raise HTTPException(422, detail="drawing_id must be a valid UUID")
    batch_size = int(payload.get("batch_size", 1))
    tp_type = payload.get("tp_type", "единичный")
    created_by = payload.get("created_by", "sveta")

    drawing = await db.get(Drawing, drawing_id)
    if not drawing:
        # Helpful guidance if the agent mistakenly passed a chat attachment document_id
        from app.db.models import Document

        doc_match = await db.get(Document, drawing_id)
        if doc_match is not None:
            raise HTTPException(
                422,
                detail=(
                    "Переданный UUID принадлежит вложению Document, а не оцифрованному CAD-чертежу (Drawing). "
                    "Для файлов чертежей из чата используйте tech.synthesize_tp_from_drawing(body={'document_id': ...}) "
                    "либо tech.analyze_drawing_document(body={'document_id': ...}) → tech.create_manual_tp(body={'document_id': ..., 'custom_operations': ...})."
                ),
            )
        raise HTTPException(404, detail="Drawing not found")

    title_block = drawing.title_block or {}

    plan_id_str = payload.get("plan_id")
    if plan_id_str:
        plan_id = uuid.UUID(plan_id_str)
        plan = await db.get(ManufacturingProcessPlan, plan_id)
        if not plan:
            raise HTTPException(404, detail="ProcessPlan not found")
    else:
        plan = ManufacturingProcessPlan(
            product_name=title_block.get("title") or drawing.drawing_number or "Без названия",
            product_code=drawing.drawing_number,
            material=title_block.get("material"),
            drawing_id=drawing_id,
            tp_type=tp_type,
            created_by=created_by,
            status="draft",
        )
        db.add(plan)
        await db.flush()
        plan_id = plan.id

    await log_action(
        db,
        action="tech.generate_tp_from_drawing",
        entity_type="process_plan",
        entity_id=plan_id,
        user_id=created_by,
        details={"drawing_id": str(drawing_id)},
    )
    # Commit before the task is queued: the worker reads the plan row, and a
    # durable caller's effect fence decides at this commit (E24). The task was
    # queued first and the audit entry was added after the last commit, so it
    # was never written.
    await db.commit()
    task = celery_tp_task.apply_async(
        kwargs={
            "plan_id": str(plan_id),
            "drawing_id": str(drawing_id),
            "batch_size": batch_size,
            "auto_normcontrol": payload.get("auto_normcontrol", True),
            "created_by": created_by,
        }
    )

    return {"plan_id": str(plan_id), "task_id": task.id, "status": "queued"}


@router.post("/process-plans/{plan_id}/analyze-surfaces")
async def analyze_surfaces(
    plan_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.analyze_surfaces — Extract surface machining specs from drawing features."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    drawing_id = uuid.UUID(payload["drawing_id"])
    drawing = await db.get(Drawing, drawing_id, options=[selectinload(Drawing.features)])
    if not drawing:
        raise HTTPException(404, detail="Drawing not found")

    surface_dicts = extract_tp_features_from_drawing(drawing, plan_id, db)
    surface_rows = save_surface_specs(surface_dicts, db)

    material = plan.material or (drawing.title_block or {}).get("material", "Сталь 45")
    blank_data = recommend_blank(material, {}, None)

    await db.commit()

    return {
        "surfaces": [
            {
                "id": str(s.id),
                "surface_type": s.surface_type,
                "machining_method": s.machining_method,
                "machining_stage": s.machining_stage,
                "nominal_mm": s.nominal_mm,
                "roughness_ra": s.roughness_ra,
                "fit_system": s.fit_system,
                "confidence": s.confidence,
            }
            for s in surface_rows
        ],
        "blank_recommendation": blank_data,
    }


@router.post("/process-plans/{plan_id}/select-equipment")
async def select_equipment_for_op(
    plan_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.select_equipment_for_op — Select optimal machine for operation."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    operation_type = payload.get("operation_type", "turning")
    workpiece_d_mm = payload.get("workpiece_d_mm")
    tolerance_grade = payload.get("tolerance_grade")

    candidates = select_equipment(operation_type, workpiece_d_mm, tolerance_grade, db, limit=5)

    return {
        "candidates": [
            {
                "id": str(r.id),
                "name": r.name,
                "code": r.code,
                "model": r.model,
                "resource_type": r.resource_type,
                "capabilities": r.capabilities,
            }
            for r in candidates
        ]
    }


@router.post("/process-plans/{plan_id}/calculate-cutting-params")
async def calculate_cutting_params(
    plan_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.calculate_cutting_params — Calculate Vc, fz, ap, To for an operation."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    operation_type = payload.get("operation_type", "turning")
    material = payload.get("material_grade") or plan.material or "Сталь 45"
    nominal_mm = payload.get("nominal_mm")
    roughness_ra = payload.get("roughness_ra")
    batch_size = int(payload.get("batch_size", 1))

    cp = calculate_cutting_parameters(operation_type, material, nominal_mm, roughness_ra)
    norms = calculate_time_norms(operation_type, cp["to_min"], batch_size)

    if payload.get("operation_id"):
        op = await db.get(ManufacturingOperation, uuid.UUID(payload["operation_id"]))
        if op and op.process_plan_id == plan_id:
            op.cutting_parameters = cp
            op.to_minutes = cp["to_min"]
            for field, val in norms.items():
                if hasattr(op, field):
                    setattr(op, field, val)
            await db.commit()

    return {"cutting_parameters": cp, "time_norms": norms}


@router.post("/process-plans/{plan_id}/normcontrol")
async def run_normcontrol(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.normcontrol_check — Run ГОСТ ЕСТД normcontrol on process plan."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    result = await db.run_sync(lambda sync_db: _run_normcontrol_check(plan_id, sync_db))

    return result


@router.post("/process-plans/{plan_id}/normcontrol/{check_id}/resolve")
async def resolve_normcontrol_check(
    plan_id: uuid.UUID,
    check_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.normcontrol_resolve — Resolve or waive a normcontrol finding."""
    check = await db.get(NormControlCheck, check_id)
    if not check or check.process_plan_id != plan_id:
        raise HTTPException(404, detail="Check not found")

    resolution = payload.get("resolution", "fixed")
    if resolution not in ("fixed", "waived"):
        raise HTTPException(422, detail="resolution must be 'fixed' or 'waived'")

    check.status = "resolved" if resolution == "fixed" else "waived"
    check.resolved_by = payload.get("resolved_by", "user")
    check.resolved_at = datetime.now(UTC)

    await db.commit()
    return {"ok": True, "check_id": str(check_id), "status": check.status}


def _normcontrol_check_out(c: NormControlCheck) -> dict:
    """Одна форма замечания для запуска проверки и для чтения её результата."""
    return {
        "id": str(c.id),
        "check_code": c.check_code,
        "gost_code": c.gost_code,
        "clause": c.clause,
        "severity": c.severity,
        "status": c.status,
        "message": c.message,
        "recommendation": c.recommendation,
        "auto_fixable": c.auto_fixable,
        "operation_id": str(c.operation_id) if c.operation_id else None,
        "form_type": c.form_type,
    }


@router.get("/process-plans/{plan_id}/normcontrol-result")
async def get_normcontrol_result(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Последний результат нормоконтроля без повторного запуска проверки.

    Раздел «Нормоконтроль» на карточке плана читал этот адрес с самого начала,
    а маршрута не было: ответ 404 гасился проверкой `if (r.ok)`, и блок всегда
    оставался пустым — без единого сообщения об ошибке.
    """
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    rows = (
        (
            await db.execute(
                select(NormControlCheck)
                .where(NormControlCheck.process_plan_id == plan_id)
                .order_by(NormControlCheck.created_at)
            )
        )
        .scalars()
        .all()
    )

    errors = [c for c in rows if c.severity == "error" and c.status == "open"]
    warnings = [c for c in rows if c.severity == "warning" and c.status == "open"]

    return {
        "status": getattr(plan, "normcontrol_status", None) or "not_checked",
        "checked_at": plan.normcontrol_checked_at.isoformat()
        if plan.normcontrol_checked_at
        else None,
        "checks": [_normcontrol_check_out(c) for c in rows],
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "total_count": len(rows),
    }


@router.post("/process-plans/{plan_id}/blank-spec")
async def set_blank_spec(
    plan_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.blank_spec_set — Set or update blank/stock specification."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    result = await db.execute(select(BlankSpec).where(BlankSpec.process_plan_id == plan_id))
    spec = result.scalar_one_or_none()
    if spec:
        for k, v in payload.items():
            if hasattr(spec, k):
                setattr(spec, k, v)
    else:
        spec = BlankSpec(
            process_plan_id=plan_id, **{k: v for k, v in payload.items() if k != "process_plan_id"}
        )
        db.add(spec)

    plan.blank_type = spec.blank_type
    await db.commit()
    await db.refresh(spec)

    return {
        "id": str(spec.id),
        "blank_type": spec.blank_type,
        "material_grade": spec.material_grade,
        "standard_gost": spec.standard_gost,
        "dimensions": spec.dimensions,
        "mass_blank_kg": spec.mass_blank_kg,
        "mass_part_kg": spec.mass_part_kg,
        "utilization_factor": spec.utilization_factor,
        "confidence": spec.confidence,
        "reasoning": spec.reasoning,
    }


def _blank_spec_out(spec: BlankSpec) -> dict:
    return {
        "id": str(spec.id),
        "blank_type": spec.blank_type,
        "material_grade": spec.material_grade,
        "standard_gost": spec.standard_gost,
        "dimensions": spec.dimensions,
        "mass_blank_kg": spec.mass_blank_kg,
        "mass_part_kg": spec.mass_part_kg,
        "utilization_factor": spec.utilization_factor,
        "confidence": spec.confidence,
        "reasoning": spec.reasoning,
    }


@router.get("/process-plans/{plan_id}/blank-spec")
async def get_blank_spec(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Чтение спецификации заготовки.

    Тот же адрес существовал только на запись (POST), а карточка плана читала
    его через GET — 405 гасился проверкой `if (r.ok)`, и блок «Заготовка» был
    пуст всегда. Возвращает null, если спецификация ещё не задана.
    """
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    spec = (
        await db.execute(select(BlankSpec).where(BlankSpec.process_plan_id == plan_id))
    ).scalar_one_or_none()
    return _blank_spec_out(spec) if spec else None


# Правка операции из карточки ревизии. Белый список: всё остальное (id,
# process_plan_id, служебные метки) через этот путь не меняется.
_OPERATION_PATCHABLE = {
    "operation_code",
    "name",
    "operation_type",
    "sequence_no",
    "setup_description",
    "transition_text",
    "control_requirements",
    "safety_requirements",
    "setup_minutes",
    "machine_minutes",
    "labor_minutes",
    "gost_operation_code",
    "department_code",
    "workplace_code",
    "to_minutes",
    "tv_minutes",
    "tob_minutes",
    "cutting_parameters",
    "tooling_list",
    "measuring_tools",
}


@router.patch("/operations/{operation_id}", response_model=OperationOut)
async def update_operation(
    operation_id: uuid.UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
):
    """Изменить поля операции техпроцесса.

    Редактор операций слал сюда PATCH с самого начала, маршрута не было, а
    ответ не проверялся — правка молча терялась: список перечитывался и
    показывал прежнее значение, будто пользователь ничего не менял.
    """
    op = await db.get(ManufacturingOperation, operation_id)
    if not op:
        raise HTTPException(404, detail="Operation not found")

    unknown = sorted(set(payload) - _OPERATION_PATCHABLE)
    if unknown:
        raise HTTPException(422, detail=f"Поля нельзя изменить здесь: {', '.join(unknown)}")
    if not payload:
        raise HTTPException(422, detail="Нечего изменять")

    for field, value in payload.items():
        setattr(op, field, value)

    await db.commit()
    await db.refresh(op)
    return op


@router.get("/process-plans/{plan_id}/surface-specs")
async def list_surface_specs(
    plan_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.surface_specs_list — List surface machining specifications for process plan."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    result = await db.execute(
        select(SurfaceMachiningSpec)
        .where(SurfaceMachiningSpec.process_plan_id == plan_id)
        .order_by(SurfaceMachiningSpec.created_at)
    )
    specs = result.scalars().all()

    return {
        "items": [
            {
                "id": str(s.id),
                "surface_type": s.surface_type,
                "machining_method": s.machining_method,
                "machining_stage": s.machining_stage,
                "nominal_mm": s.nominal_mm,
                "upper_tol": s.upper_tol,
                "lower_tol": s.lower_tol,
                "roughness_ra": s.roughness_ra,
                "fit_system": s.fit_system,
                "operation_id": str(s.operation_id) if s.operation_id else None,
                "drawing_feature_id": str(s.drawing_feature_id) if s.drawing_feature_id else None,
                "assigned_machine_id": str(s.assigned_machine_id)
                if s.assigned_machine_id
                else None,
                "confidence": s.confidence,
            }
            for s in specs
        ],
        "total": len(specs),
    }


@router.post("/process-plans/{plan_id}/export-gost")
async def export_gost_forms(
    plan_id: uuid.UUID,
    payload: dict,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_effective_user),
):
    """Skill: tech.export_gost_forms — Export ГОСТ ЕСТД forms МК (ГОСТ 3.1118) + ОК (ГОСТ 3.1404)."""
    plan = await db.get(
        ManufacturingProcessPlan,
        plan_id,
        options=[selectinload(ManufacturingProcessPlan.operations)],
    )
    if not plan:
        raise HTTPException(404, detail="ProcessPlan not found")

    forms = payload.get("forms", ["МК", "ОК"])
    fmt = str(payload.get("format", "xlsx")).lower()

    if fmt not in {"xlsx", "pdf"}:
        raise HTTPException(422, detail="Only xlsx and pdf formats are supported")

    if fmt == "pdf":
        from app.api.technology_capp import get_process_plan_studio
        from app.services.gost_forms_pdf import render_estd_package_pdf

        studio = await get_process_plan_studio(plan_id, db)
        wb_bytes = render_estd_package_pdf(studio, forms=forms)
        filename = f"TP_{plan.product_code or plan_id}_{plan.version}.pdf"
        mime_type = "application/pdf"
    else:
        from app.services.gost_forms import GostFormRenderer

        renderer = GostFormRenderer()
        wb_bytes = renderer.render_full_package_xlsx(plan, list(plan.operations), forms=forms)
        filename = f"TP_{plan.product_code or plan_id}_{plan.version}.xlsx"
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

        from fastapi.responses import JSONResponse

        from app.db.models import Document, DocumentStatus
        from app.storage import upload_file

        file_hash = hashlib.sha256(wb_bytes).hexdigest()
        storage_path = f"documents/{file_hash[:2]}/{file_hash[2:4]}/{file_hash}"
        await asyncio.to_thread(upload_file, wb_bytes, storage_path, mime_type)
        doc = Document(
            file_name=filename,
            file_hash=file_hash,
            file_size=len(wb_bytes),
            mime_type=mime_type[:100],
            storage_path=storage_path,
            source_channel="agent_generated",
            status=DocumentStatus.approved,
            owner_sub=current_user.sub,
            metadata_={"process_plan_id": str(plan_id), "forms": forms},
        )
        db.add(doc)
        await db.commit()
        file_info = {
            "document_id": str(doc.id),
            "file_name": filename,
            "file_size": len(wb_bytes),
            "mime_type": mime_type,
            "download_url": f"/api/documents/{doc.id}/download",
        }
        return JSONResponse(
            content={
                "status": "ok",
                **file_info,
                "forms": forms,
                "generated_files": [file_info],
            }
        )

    return StreamingResponse(
        iter([wb_bytes]),
        media_type=mime_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _get_or_create_process_plan_node(
    db: AsyncSession,
    plan: ManufacturingProcessPlan,
) -> KnowledgeNode:
    canonical_key = f"process_plan:{plan.id}"
    result = await db.execute(
        select(KnowledgeNode).where(KnowledgeNode.canonical_key == canonical_key)
    )
    node = result.scalar_one_or_none()
    if node:
        return node
    node = KnowledgeNode(
        node_type="process_plan",
        title=plan.product_name,
        canonical_key=canonical_key,
        entity_type="manufacturing_process_plan",
        entity_id=plan.id,
        summary=plan.route_summary,
        confidence=0.9,
        created_by=plan.created_by,
        metadata_={"status": plan.status, "standard_system": plan.standard_system},
    )
    db.add(node)
    await db.flush()
    return node


async def _get_or_create_operation_node(
    db: AsyncSession,
    operation: ManufacturingOperation,
) -> KnowledgeNode:
    canonical_key = f"operation:{operation.id}"
    result = await db.execute(
        select(KnowledgeNode).where(KnowledgeNode.canonical_key == canonical_key)
    )
    node = result.scalar_one_or_none()
    if node:
        return node
    node = KnowledgeNode(
        node_type="operation",
        title=f"{operation.sequence_no}. {operation.name}",
        canonical_key=canonical_key,
        entity_type="manufacturing_operation",
        entity_id=operation.id,
        summary=operation.transition_text,
        confidence=0.9,
        created_by="sveta",
        metadata_={"operation_type": operation.operation_type},
    )
    db.add(node)
    await db.flush()
    return node


async def _get_or_create_resource_node(
    db: AsyncSession,
    resource: ManufacturingResource,
) -> KnowledgeNode:
    canonical_key = f"{resource.resource_type}:{resource.id}"
    result = await db.execute(
        select(KnowledgeNode).where(KnowledgeNode.canonical_key == canonical_key)
    )
    node = result.scalar_one_or_none()
    if node:
        return node
    node = KnowledgeNode(
        node_type=resource.resource_type,
        title=resource.name,
        canonical_key=canonical_key,
        entity_type="manufacturing_resource",
        entity_id=resource.id,
        summary=resource.notes,
        confidence=0.9,
        created_by="sveta",
        metadata_={"code": resource.code, "model": resource.model, "standard": resource.standard},
    )
    db.add(node)
    await db.flush()
    return node


async def _get_document_node(db: AsyncSession, document_id: uuid.UUID) -> KnowledgeNode | None:
    result = await db.execute(
        select(KnowledgeNode).where(
            KnowledgeNode.entity_type == "document",
            KnowledgeNode.entity_id == document_id,
        )
    )
    return result.scalar_one_or_none()


async def _create_edge(
    db: AsyncSession,
    *,
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    edge_type: str,
    reason: str,
    source_document_id: uuid.UUID | None = None,
) -> KnowledgeEdge:
    result = await db.execute(
        select(KnowledgeEdge).where(
            KnowledgeEdge.source_node_id == source_id,
            KnowledgeEdge.target_node_id == target_id,
            KnowledgeEdge.edge_type == edge_type,
        )
    )
    edge = result.scalar_one_or_none()
    if edge:
        return edge
    edge = KnowledgeEdge(
        source_node_id=source_id,
        target_node_id=target_id,
        edge_type=edge_type,
        confidence=0.9,
        reason=reason,
        source_document_id=source_document_id,
        created_by="sveta",
        metadata_={"source": "technology_api"},
    )
    db.add(edge)
    await db.flush()
    return edge
