"""Equipment, fixtures, metrology (КИП), and shop ETKS tariffs API (/api/equipment)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import log_action
from app.db.models import (
    ManufacturingOperation,
    ManufacturingProcessPlan,
    ManufacturingResource,
    OperationSetup,
    OperationToolingLink,
    OperationTransition,
    ShopTariffRate,
)
from app.db.session import get_db
from app.domain.equipment import (
    EquipmentResourceCreate,
    EquipmentResourceOut,
    EquipmentResourceUpdate,
    ShopTariffCreate,
    ShopTariffOut,
    ShopTariffUpdate,
    WorkpieceMatchRequest,
    evaluate_calibration_alert,
    get_default_equipment_presets,
    get_default_shop_tariffs,
    match_machine_for_workpiece,
)

router = APIRouter()


def _serialize_resource(res: ManufacturingResource) -> EquipmentResourceOut:
    alert = (
        evaluate_calibration_alert(res.metrology_passport)
        if res.resource_type == "measuring_tool"
        else None
    )
    out = EquipmentResourceOut.model_validate(res)
    out.calibration_alert = alert
    return out


@router.get("/resources")
async def list_equipment_resources(
    resource_type: str | None = Query(None),
    shop_code: str | None = Query(None),
    status: str | None = Query(None),
    q: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.list_equipment — List enterprise machines, fixtures, measuring tools, and workplaces."""
    stmt = select(ManufacturingResource)
    if resource_type:
        stmt = stmt.where(ManufacturingResource.resource_type == resource_type)
    if shop_code:
        stmt = stmt.where(ManufacturingResource.shop_code == shop_code)
    if status:
        stmt = stmt.where(ManufacturingResource.status == status)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                ManufacturingResource.name.ilike(like),
                ManufacturingResource.code.ilike(like),
                ManufacturingResource.model.ilike(like),
                ManufacturingResource.inventory_number.ilike(like),
                ManufacturingResource.location.ilike(like),
            )
        )
    resource_type_order = case(
        (ManufacturingResource.resource_type == "machine", 0),
        (ManufacturingResource.resource_type == "workplace", 1),
        (ManufacturingResource.resource_type == "fixture", 2),
        else_=3,
    )
    stmt = stmt.order_by(
        resource_type_order, ManufacturingResource.code, ManufacturingResource.name
    )
    rows = (await db.execute(stmt)).scalars().all()
    items = [_serialize_resource(r) for r in rows]

    # Batch-compute Where-Used (Применяемость в ТП) across operations, setups, transitions & tooling links
    res_ids = [r.id for r in rows]
    usage_map: dict[uuid.UUID, list[dict[str, Any]]] = {}
    if res_ids:

        def _add_usage(rid: uuid.UUID | None, entry: dict[str, Any]) -> None:
            if not rid:
                return
            bucket = usage_map.setdefault(rid, [])
            key = (entry["plan_id"], entry["operation_id"], entry["role"])
            if not any((x["plan_id"], x["operation_id"], x["role"]) == key for x in bucket):
                bucket.append(entry)

        op_rows = (
            await db.execute(
                select(
                    ManufacturingOperation.id,
                    ManufacturingOperation.operation_code,
                    ManufacturingOperation.sequence_no,
                    ManufacturingOperation.name,
                    ManufacturingOperation.machine_resource_id,
                    ManufacturingOperation.fixture_resource_id,
                    ManufacturingProcessPlan.id.label("plan_id"),
                    ManufacturingProcessPlan.product_name,
                    ManufacturingProcessPlan.product_code,
                )
                .join(
                    ManufacturingProcessPlan,
                    ManufacturingProcessPlan.id == ManufacturingOperation.process_plan_id,
                )
                .where(
                    or_(
                        ManufacturingOperation.machine_resource_id.in_(res_ids),
                        ManufacturingOperation.fixture_resource_id.in_(res_ids),
                    )
                )
            )
        ).all()
        for row in op_rows:
            base = {
                "plan_id": str(row.plan_id),
                "product_name": row.product_name,
                "product_code": row.product_code,
                "operation_id": str(row.id),
                "operation_code": row.operation_code or f"{row.sequence_no:03d}",
                "operation_name": row.name,
            }
            if row.machine_resource_id in res_ids:
                _add_usage(row.machine_resource_id, {**base, "role": "machine"})
            if row.fixture_resource_id in res_ids:
                _add_usage(row.fixture_resource_id, {**base, "role": "fixture"})

        setup_rows = (
            await db.execute(
                select(
                    OperationSetup.fixture_resource_id,
                    ManufacturingOperation.id.label("op_id"),
                    ManufacturingOperation.operation_code,
                    ManufacturingOperation.sequence_no,
                    ManufacturingOperation.name,
                    ManufacturingProcessPlan.id.label("plan_id"),
                    ManufacturingProcessPlan.product_name,
                    ManufacturingProcessPlan.product_code,
                )
                .join(
                    ManufacturingOperation, ManufacturingOperation.id == OperationSetup.operation_id
                )
                .join(
                    ManufacturingProcessPlan,
                    ManufacturingProcessPlan.id == OperationSetup.process_plan_id,
                )
                .where(OperationSetup.fixture_resource_id.in_(res_ids))
            )
        ).all()
        for row in setup_rows:
            _add_usage(
                row.fixture_resource_id,
                {
                    "plan_id": str(row.plan_id),
                    "product_name": row.product_name,
                    "product_code": row.product_code,
                    "operation_id": str(row.op_id),
                    "operation_code": row.operation_code or f"{row.sequence_no:03d}",
                    "operation_name": row.name,
                    "role": "fixture",
                },
            )

        link_rows = (
            await db.execute(
                select(
                    OperationToolingLink.resource_id,
                    OperationToolingLink.role,
                    ManufacturingOperation.id.label("op_id"),
                    ManufacturingOperation.operation_code,
                    ManufacturingOperation.sequence_no,
                    ManufacturingOperation.name,
                    ManufacturingProcessPlan.id.label("plan_id"),
                    ManufacturingProcessPlan.product_name,
                    ManufacturingProcessPlan.product_code,
                )
                .join(
                    ManufacturingOperation,
                    ManufacturingOperation.id == OperationToolingLink.operation_id,
                )
                .join(
                    ManufacturingProcessPlan,
                    ManufacturingProcessPlan.id == OperationToolingLink.process_plan_id,
                )
                .where(OperationToolingLink.resource_id.in_(res_ids))
            )
        ).all()
        for row in link_rows:
            _add_usage(
                row.resource_id,
                {
                    "plan_id": str(row.plan_id),
                    "product_name": row.product_name,
                    "product_code": row.product_code,
                    "operation_id": str(row.op_id),
                    "operation_code": row.operation_code or f"{row.sequence_no:03d}",
                    "operation_name": row.name,
                    "role": row.role or "measuring",
                },
            )

        tr_rows = (
            await db.execute(
                select(
                    OperationTransition.measuring_resource_id,
                    ManufacturingOperation.id.label("op_id"),
                    ManufacturingOperation.operation_code,
                    ManufacturingOperation.sequence_no,
                    ManufacturingOperation.name,
                    ManufacturingProcessPlan.id.label("plan_id"),
                    ManufacturingProcessPlan.product_name,
                    ManufacturingProcessPlan.product_code,
                )
                .join(
                    ManufacturingOperation,
                    ManufacturingOperation.id == OperationTransition.operation_id,
                )
                .join(
                    ManufacturingProcessPlan,
                    ManufacturingProcessPlan.id == OperationTransition.process_plan_id,
                )
                .where(OperationTransition.measuring_resource_id.in_(res_ids))
            )
        ).all()
        for row in tr_rows:
            _add_usage(
                row.measuring_resource_id,
                {
                    "plan_id": str(row.plan_id),
                    "product_name": row.product_name,
                    "product_code": row.product_code,
                    "operation_id": str(row.op_id),
                    "operation_code": row.operation_code or f"{row.sequence_no:03d}",
                    "operation_name": row.name,
                    "role": "measuring",
                },
            )

    for item in items:
        used = usage_map.get(item.id, [])
        item.usage_count = len(used)
        item.used_in_plans = used

    # Compute KPI summary
    machines_active = sum(1 for r in rows if r.resource_type == "machine" and r.status == "active")
    machines_down = sum(1 for r in rows if r.resource_type == "machine" and r.status != "active")
    fixtures_count = sum(1 for r in rows if r.resource_type == "fixture")
    kip_alerts = sum(
        1
        for item in items
        if item.resource_type == "measuring_tool"
        and item.calibration_alert in {"expired", "expiring_soon"}
    )
    bound_in_tp_count = sum(1 for item in items if item.usage_count > 0)
    return {
        "items": [i.model_dump(by_alias=True) for i in items],
        "total": len(items),
        "summary": {
            "machines_active": machines_active,
            "machines_down": machines_down,
            "fixtures_count": fixtures_count,
            "kip_alerts": kip_alerts,
            "bound_in_tp_count": bound_in_tp_count,
        },
    }


@router.post("/resources/{resource_id}/assign-to-operation")
async def assign_equipment_to_operation(
    resource_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Bind a machine, fixture, or measuring gauge directly to a TP operation."""
    res = await db.get(ManufacturingResource, resource_id)
    if not res:
        raise HTTPException(404, detail="Оборудование или оснастка не найдены")
    raw_op_id = payload.get("operation_id")
    if not raw_op_id:
        raise HTTPException(422, detail="Не указан operation_id")
    op = await db.get(ManufacturingOperation, uuid.UUID(str(raw_op_id)))
    if not op:
        raise HTTPException(404, detail="Операция техпроцесса не найдена")

    requested_role = str(payload.get("role") or "").strip().lower()
    if requested_role not in {"machine", "fixture", "measuring"}:
        if res.resource_type in {"machine", "workplace"}:
            requested_role = "machine"
        elif res.resource_type == "fixture":
            requested_role = "fixture"
        else:
            requested_role = "measuring"

    if requested_role == "machine":
        op.machine_resource_id = res.id
        if not op.department_code and res.shop_code:
            op.department_code = res.shop_code
    elif requested_role == "fixture":
        op.fixture_resource_id = res.id
        first_setup = (
            await db.execute(
                select(OperationSetup)
                .where(OperationSetup.operation_id == op.id)
                .order_by(OperationSetup.sequence_no)
                .limit(1)
            )
        ).scalar_one_or_none()
        if first_setup:
            first_setup.fixture_resource_id = res.id
        else:
            db.add(
                OperationSetup(
                    process_plan_id=op.process_plan_id,
                    operation_id=op.id,
                    setup_code="А",
                    sequence_no=1,
                    basing_description=(res.fixture_passport or {}).get("basing_scheme_gost21495")
                    or "Базирование по ГОСТ 21495",
                    deprived_dof_scheme="3-2-1",
                    fixture_resource_id=res.id,
                )
            )
    else:
        existing_link = (
            await db.execute(
                select(OperationToolingLink).where(
                    OperationToolingLink.operation_id == op.id,
                    OperationToolingLink.resource_id == res.id,
                )
            )
        ).scalar_one_or_none()
        if not existing_link:
            db.add(
                OperationToolingLink(
                    process_plan_id=op.process_plan_id,
                    operation_id=op.id,
                    role="measuring",
                    resource_id=res.id,
                    display_name=res.name,
                    iso_or_gost_code=res.code or res.standard,
                    required_qty_per_batch=1.0,
                    available_qty=1.0,
                    provision_status="in_stock",
                )
            )

    await db.commit()
    return {
        "status": "ok",
        "resource_id": str(res.id),
        "process_plan_id": str(op.process_plan_id),
        "operation_id": str(op.id),
        "role": requested_role,
    }


@router.post("/resources", response_model=EquipmentResourceOut, status_code=201)
async def create_equipment_resource(
    payload: EquipmentResourceCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a machine, fixture, measuring tool, or workplace with digital passport."""
    res = ManufacturingResource(
        resource_type=payload.resource_type,
        name=payload.name,
        code=payload.code,
        model=payload.model,
        standard=payload.standard,
        capabilities=payload.capabilities,
        location=payload.location,
        status=payload.status,
        notes=payload.notes,
        shop_code=payload.shop_code,
        section_code=payload.section_code,
        workplace_code=payload.workplace_code,
        inventory_number=payload.inventory_number,
        machine_passport=payload.machine_passport,
        fixture_passport=payload.fixture_passport,
        metrology_passport=payload.metrology_passport,
        hourly_rate_rub=payload.hourly_rate_rub,
        tariff_grade_default=payload.tariff_grade_default,
        next_maintenance_at=payload.next_maintenance_at,
        metadata_=payload.metadata_,
    )
    db.add(res)
    await db.flush()
    await log_action(
        db,
        action="equipment.create",
        entity_type="manufacturing_resource",
        entity_id=res.id,
        details={"resource_type": res.resource_type, "code": res.code, "name": res.name},
    )
    await db.commit()
    await db.refresh(res)
    return _serialize_resource(res)


@router.patch("/resources/{resource_id}", response_model=EquipmentResourceOut)
async def update_equipment_resource(
    resource_id: uuid.UUID,
    payload: EquipmentResourceUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update equipment, fixture, or measuring tool passport fields."""
    res = await db.get(ManufacturingResource, resource_id)
    if not res:
        raise HTTPException(404, detail="Оборудование или оснастка не найдены")
    data = payload.model_dump(exclude_unset=True)
    for field, val in data.items():
        setattr(res, field, val)
    await log_action(
        db,
        action="equipment.update",
        entity_type="manufacturing_resource",
        entity_id=res.id,
        details={"updated_fields": sorted(data.keys())},
    )
    await db.commit()
    await db.refresh(res)
    return _serialize_resource(res)


@router.delete("/resources/{resource_id}")
async def delete_equipment_resource(
    resource_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Archive or delete a resource (soft-deactivates if referenced by operations)."""
    res = await db.get(ManufacturingResource, resource_id)
    if not res:
        raise HTTPException(404, detail="Оборудование или оснастка не найдены")
    try:
        await db.delete(res)
        await db.commit()
        return {"status": "deleted", "id": str(resource_id)}
    except Exception:  # noqa: BLE001
        await db.rollback()
        res = await db.get(ManufacturingResource, resource_id)
        if res:
            res.status = "retired"
            await db.commit()
        return {"status": "retired", "id": str(resource_id)}


@router.post("/seed-presets")
async def seed_equipment_presets(db: AsyncSession = Depends(get_db)):
    """Idempotently populate typical Russian machine-building equipment, fixtures, KIP, and ETKS tariffs."""
    existing_codes = {
        c
        for c in (
            await db.execute(
                select(ManufacturingResource.code).where(ManufacturingResource.code.is_not(None))
            )
        )
        .scalars()
        .all()
    }
    created_resources = 0
    for item in get_default_equipment_presets():
        if item["code"] in existing_codes:
            continue
        db.add(ManufacturingResource(**item))
        created_resources += 1

    existing_tariffs = {
        (t.shop_code, t.profession_name, t.worker_grade)
        for t in (await db.execute(select(ShopTariffRate))).scalars().all()
    }
    created_tariffs = 0
    for t in get_default_shop_tariffs():
        key = (t["shop_code"], t["profession_name"], t["worker_grade"])
        if key in existing_tariffs:
            continue
        db.add(ShopTariffRate(**t))
        created_tariffs += 1

    await db.commit()
    return {
        "status": "ok",
        "created_resources": created_resources,
        "created_tariffs": created_tariffs,
    }


@router.post("/match-workpiece")
async def match_equipment_for_workpiece(
    req: WorkpieceMatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Rank enterprise machines by workpiece envelope, spindle taper, power, and operation compatibility."""
    rows = (
        (
            await db.execute(
                select(ManufacturingResource).where(
                    ManufacturingResource.resource_type == "machine"
                )
            )
        )
        .scalars()
        .all()
    )
    evaluated = [match_machine_for_workpiece(r, req) for r in rows]
    evaluated.sort(key=lambda x: (not x["compatible"], -x["score"], x["hourly_rate_rub"]))
    return {
        "items": evaluated,
        "compatible_count": sum(1 for x in evaluated if x["compatible"]),
        "total": len(evaluated),
    }


@router.get("/metrology-alerts")
async def list_metrology_alerts(db: AsyncSession = Depends(get_db)):
    """Return measuring tools (КИП) with expired or expiring (<30 days) calibration."""
    rows = (
        (
            await db.execute(
                select(ManufacturingResource).where(
                    ManufacturingResource.resource_type == "measuring_tool"
                )
            )
        )
        .scalars()
        .all()
    )
    alerts: list[dict[str, Any]] = []
    for r in rows:
        alert = evaluate_calibration_alert(r.metrology_passport)
        if alert in {"expired", "expiring_soon"}:
            alerts.append(
                {
                    "id": str(r.id),
                    "code": r.code,
                    "name": r.name,
                    "inventory_number": r.inventory_number,
                    "shop_code": r.shop_code,
                    "calibration_valid_until": (r.metrology_passport or {}).get(
                        "calibration_valid_until"
                    ),
                    "alert": alert,
                }
            )
    return {"items": alerts, "total": len(alerts)}


# ── Shop Tariffs (ETKS) ───────────────────────────────────────────────────────


@router.get("/tariffs")
async def list_shop_tariffs(db: AsyncSession = Depends(get_db)):
    rows = (
        (
            await db.execute(
                select(ShopTariffRate).order_by(
                    ShopTariffRate.shop_code, ShopTariffRate.worker_grade
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [ShopTariffOut.model_validate(r).model_dump() for r in rows],
        "total": len(rows),
    }


@router.post("/tariffs", response_model=ShopTariffOut, status_code=201)
async def create_shop_tariff(payload: ShopTariffCreate, db: AsyncSession = Depends(get_db)):
    row = ShopTariffRate(**payload.model_dump())
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return ShopTariffOut.model_validate(row)


@router.patch("/tariffs/{tariff_id}", response_model=ShopTariffOut)
async def update_shop_tariff(
    tariff_id: uuid.UUID,
    payload: ShopTariffUpdate,
    db: AsyncSession = Depends(get_db),
):
    row = await db.get(ShopTariffRate, tariff_id)
    if not row:
        raise HTTPException(404, detail="Тарифная ставка не найдена")
    for field, val in payload.model_dump(exclude_unset=True).items():
        setattr(row, field, val)
    await db.commit()
    await db.refresh(row)
    return ShopTariffOut.model_validate(row)


@router.delete("/tariffs/{tariff_id}")
async def delete_shop_tariff(tariff_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    row = await db.get(ShopTariffRate, tariff_id)
    if not row:
        raise HTTPException(404, detail="Тарифная ставка не найдена")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "id": str(tariff_id)}
