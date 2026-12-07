"""Unified Tooling Registry API (/api/tooling): in-stock ЦИЗ + orderable catalog/web + assemblies + deficit RFQ."""

from __future__ import annotations

import math
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import log_action
from app.db.models import (
    ManufacturingOperation,
    ManufacturingProcessPlan,
    OperationToolingLink,
    OperationTransition,
    PurchaseRequest,
    ToolAssembly,
    ToolCatalogEntry,
    ToolingItem,
)
from app.db.session import get_db
from app.domain.tooling_registry import (
    DeficitPurchaseRequestPayload,
    ToolAssemblyCreate,
    ToolAssemblyOut,
    ToolingItemCreate,
    ToolingItemOut,
    ToolingItemUpdate,
    ValidateAssemblyRequest,
    calculate_tool_batch_consumption,
    get_default_tooling_presets,
    validate_tool_assembly_geometry,
)

router = APIRouter()


@router.get("/items")
async def list_tooling_items(
    availability_source: str | None = Query(None),
    category: str | None = Query(None),
    iso_group: str | None = Query(None),
    q: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.search_tooling — Search unified tooling registry (in-stock ЦИЗ and orderable)."""
    stmt = select(ToolingItem).where(ToolingItem.status != "deleted")
    if availability_source:
        if availability_source == "orderable":
            stmt = stmt.where(
                ToolingItem.availability_source.in_(
                    ["catalog_orderable", "web_sourced", "custom_manufacture"]
                )
            )
        else:
            stmt = stmt.where(ToolingItem.availability_source == availability_source)
    if category:
        stmt = stmt.where(ToolingItem.category == category)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                ToolingItem.name.ilike(like),
                ToolingItem.iso_code.ilike(like),
                ToolingItem.brand.ilike(like),
                ToolingItem.manufacturer_part_no.ilike(like),
                ToolingItem.analog_group_code.ilike(like),
                ToolingItem.supplier_name_hint.ilike(like),
            )
        )
    stmt = stmt.order_by(ToolingItem.availability_source, ToolingItem.category, ToolingItem.name)
    rows = (await db.execute(stmt)).scalars().all()
    if iso_group:
        grp = iso_group.upper().strip()
        rows = [r for r in rows if grp in [str(x).upper() for x in (r.iso_material_groups or [])]]

    in_stock_count = sum(
        1 for r in rows if r.availability_source == "in_stock" and (r.stock_qty_cached or 0) > 0
    )
    orderable_count = sum(
        1 for r in rows if r.availability_source != "in_stock" or (r.stock_qty_cached or 0) <= 0
    )

    # Batch-compute Where-Used (Применяемость в ТП)
    item_ids = [r.id for r in rows]
    usage_map: dict[uuid.UUID, list[dict[str, Any]]] = {}
    if item_ids:
        link_rows = (
            await db.execute(
                select(
                    OperationToolingLink.tooling_item_id,
                    OperationToolingLink.provision_status,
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
                .where(OperationToolingLink.tooling_item_id.in_(item_ids))
            )
        ).all()
        for row in link_rows:
            if not row.tooling_item_id:
                continue
            bucket = usage_map.setdefault(row.tooling_item_id, [])
            entry = {
                "plan_id": str(row.plan_id),
                "product_name": row.product_name,
                "product_code": row.product_code,
                "operation_id": str(row.op_id),
                "operation_code": row.operation_code or f"{row.sequence_no:03d}",
                "operation_name": row.name,
                "provision_status": row.provision_status,
            }
            if not any(
                x["plan_id"] == entry["plan_id"] and x["operation_id"] == entry["operation_id"]
                for x in bucket
            ):
                bucket.append(entry)

    out_items = []
    for r in rows:
        item_out = ToolingItemOut.model_validate(r)
        used = usage_map.get(r.id, [])
        item_out.usage_count = len(used)
        item_out.used_in_plans = used
        out_items.append(item_out.model_dump(by_alias=True))

    return {
        "items": out_items,
        "total": len(out_items),
        "summary": {
            "in_stock_count": in_stock_count,
            "orderable_count": orderable_count,
            "bound_in_tp_count": sum(1 for x in out_items if x["usage_count"] > 0),
        },
    }


@router.post("/items/{item_id}/assign-to-operation")
async def assign_tooling_to_operation(
    item_id: uuid.UUID,
    payload: dict[str, Any],
    db: AsyncSession = Depends(get_db),
):
    """Bind an in-stock or orderable cutting tool directly to a TP operation (and optional transition)."""
    ti = await db.get(ToolingItem, item_id)
    if not ti or ti.status == "deleted":
        raise HTTPException(404, detail="Инструмент не найден")
    raw_op_id = payload.get("operation_id")
    if not raw_op_id:
        raise HTTPException(422, detail="Не указан operation_id")
    op = await db.get(ManufacturingOperation, uuid.UUID(str(raw_op_id)))
    if not op:
        raise HTTPException(404, detail="Операция техпроцесса не найдена")

    req_qty = float(payload.get("required_qty_per_batch") or 1.0)
    avail_qty = float(ti.stock_qty_cached or 0.0)
    if ti.availability_source == "in_stock" and avail_qty >= req_qty:
        prov = "in_stock"
    elif ti.availability_source == "in_stock" and avail_qty > 0:
        prov = "shortage"
    else:
        prov = "to_order"

    tr_id = uuid.UUID(str(payload["transition_id"])) if payload.get("transition_id") else None
    link = OperationToolingLink(
        process_plan_id=op.process_plan_id,
        operation_id=op.id,
        transition_id=tr_id,
        role=str(payload.get("role") or "cutting"),
        tooling_item_id=ti.id,
        display_name=ti.name,
        iso_or_gost_code=ti.iso_code or ti.gost_standard,
        required_qty_per_batch=req_qty,
        available_qty=avail_qty,
        provision_status=prov,
        estimated_cost_rub=ti.unit_price_rub,
        supplier_hint=ti.supplier_name_hint or ti.brand,
    )
    db.add(link)
    if tr_id:
        tr = await db.get(OperationTransition, tr_id)
        if tr:
            tr.tooling_item_id = ti.id
    await db.commit()
    return {
        "status": "ok",
        "link_id": str(link.id),
        "process_plan_id": str(op.process_plan_id),
        "operation_id": str(op.id),
        "provision_status": prov,
    }


@router.post("/items", response_model=ToolingItemOut, status_code=201)
async def create_tooling_item(
    payload: ToolingItemCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a tooling item (in-stock or orderable from catalog/supplier/web)."""
    item = ToolingItem(
        category=payload.category,
        iso_code=payload.iso_code,
        name=payload.name,
        brand=payload.brand,
        manufacturer_part_no=payload.manufacturer_part_no,
        gost_standard=payload.gost_standard,
        iso_material_groups=payload.iso_material_groups,
        geometry_spec=payload.geometry_spec,
        availability_source=payload.availability_source,
        inventory_item_id=payload.inventory_item_id,
        catalog_entry_id=payload.catalog_entry_id,
        preferred_supplier_id=payload.preferred_supplier_id,
        supplier_name_hint=payload.supplier_name_hint,
        source_url=payload.source_url,
        stock_qty_cached=payload.stock_qty_cached,
        storage_cell=payload.storage_cell,
        unit_price_rub=payload.unit_price_rub,
        lead_time_days=payload.lead_time_days,
        tool_life_minutes=payload.tool_life_minutes,
        cutting_edges_count=payload.cutting_edges_count,
        regrind_allowed=payload.regrind_allowed,
        analog_group_code=payload.analog_group_code,
        notes=payload.notes,
        status=payload.status,
        created_by=payload.created_by,
        metadata_=payload.metadata_,
    )
    db.add(item)
    await db.flush()
    await log_action(
        db,
        action="tooling.create_item",
        entity_type="tooling_item",
        entity_id=item.id,
        details={"iso_code": item.iso_code, "availability_source": item.availability_source},
    )
    await db.commit()
    await db.refresh(item)
    return ToolingItemOut.model_validate(item)


@router.patch("/items/{item_id}", response_model=ToolingItemOut)
async def update_tooling_item(
    item_id: uuid.UUID,
    payload: ToolingItemUpdate,
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(ToolingItem, item_id)
    if not item:
        raise HTTPException(404, detail="Инструмент не найден")
    for field, val in payload.model_dump(exclude_unset=True).items():
        setattr(item, field, val)
    await db.commit()
    await db.refresh(item)
    return ToolingItemOut.model_validate(item)


@router.delete("/items/{item_id}")
async def delete_tooling_item(item_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    item = await db.get(ToolingItem, item_id)
    if not item:
        raise HTTPException(404, detail="Инструмент не найден")
    item.status = "deleted"
    await db.commit()
    return {"status": "deleted", "id": str(item_id)}


@router.post(
    "/import-from-catalog/{catalog_entry_id}", response_model=ToolingItemOut, status_code=201
)
async def import_from_supplier_catalog(
    catalog_entry_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Promote a supplier catalog position into the unified tooling registry as orderable."""
    entry = await db.get(ToolCatalogEntry, catalog_entry_id)
    if not entry:
        raise HTTPException(404, detail="Позиция каталога поставщика не найдена")

    existing = (
        await db.execute(
            select(ToolingItem).where(
                ToolingItem.catalog_entry_id == catalog_entry_id,
                ToolingItem.status != "deleted",
            )
        )
    ).scalar_one_or_none()
    if existing:
        return ToolingItemOut.model_validate(existing)

    item = ToolingItem(
        category=str(getattr(entry, "tool_type", None) or "special"),
        iso_code=getattr(entry, "article", None) or getattr(entry, "code", None),
        name=getattr(entry, "name", None) or "Позиция из каталога",
        brand=getattr(entry, "brand", None),
        manufacturer_part_no=getattr(entry, "article", None),
        iso_material_groups=["P", "M", "K"],
        geometry_spec=getattr(entry, "parameters", None) or {},
        availability_source="catalog_orderable",
        catalog_entry_id=entry.id,
        unit_price_rub=float(entry.price) if getattr(entry, "price", None) else None,
        lead_time_days=7,
        created_by="catalog_import",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return ToolingItemOut.model_validate(item)


@router.post("/seed-presets")
async def seed_tooling_presets(db: AsyncSession = Depends(get_db)):
    """Idempotently populate starter in-stock ЦИЗ and orderable tooling catalog + sample assembly."""
    existing_codes = {
        c
        for c in (
            await db.execute(select(ToolingItem.iso_code).where(ToolingItem.iso_code.is_not(None)))
        )
        .scalars()
        .all()
    }
    created_items = 0
    for preset in get_default_tooling_presets():
        if preset["iso_code"] in existing_codes:
            continue
        db.add(ToolingItem(**preset))
        created_items += 1

    existing_asm = (
        await db.execute(select(ToolAssembly).where(ToolAssembly.code == "ASM-BT40-EM12"))
    ).scalar_one_or_none()
    created_assemblies = 0
    if not existing_asm:
        db.add(
            ToolAssembly(
                code="ASM-BT40-EM12",
                name="Наладка фрезерная BT40-ER32 + Фреза ТС Ø12 Z=4",
                machine_interface="BT40",
                gage_length_mm=118.0,
                overhang_mm=42.0,
                cutting_diameter_mm=12.0,
                l_d_ratio=3.5,
                max_safe_rpm=12000,
                coolant_through=True,
                compatible_operation_types=["milling"],
                components=[
                    {
                        "role": "holder",
                        "name": "Патрон BT40-ER32-70",
                        "iso_code": "BT40-ER32-70",
                        "shank_or_taper": "BT40",
                        "qty": 1,
                    },
                    {"role": "collet", "name": "Цанга ER32-12", "iso_code": "ER32-12", "qty": 1},
                    {
                        "role": "cutter",
                        "name": "Фреза концевая ТС Ø12 Z=4 AlTiN",
                        "iso_code": "EM-4F-D12-AlTiN",
                        "diameter_mm": 12.0,
                        "qty": 1,
                    },
                ],
                created_by="system",
            )
        )
        created_assemblies = 1

    await db.commit()
    return {
        "status": "ok",
        "created_items": created_items,
        "created_assemblies": created_assemblies,
    }


# ── Tool Assemblies (Оправка + Цанга + Инструмент) ───────────────────────────


@router.get("/assemblies")
async def list_tool_assemblies(db: AsyncSession = Depends(get_db)):
    rows = (
        (
            await db.execute(
                select(ToolAssembly)
                .where(ToolAssembly.status != "deleted")
                .order_by(ToolAssembly.code, ToolAssembly.name)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [ToolAssemblyOut.model_validate(r).model_dump() for r in rows],
        "total": len(rows),
    }


@router.post("/assemblies", response_model=ToolAssemblyOut, status_code=201)
async def create_tool_assembly(payload: ToolAssemblyCreate, db: AsyncSession = Depends(get_db)):
    l_d = None
    if payload.overhang_mm and payload.cutting_diameter_mm and payload.cutting_diameter_mm > 0:
        l_d = round(payload.overhang_mm / payload.cutting_diameter_mm, 2)
    asm = ToolAssembly(
        code=payload.code,
        name=payload.name,
        machine_interface=payload.machine_interface,
        gage_length_mm=payload.gage_length_mm,
        overhang_mm=payload.overhang_mm,
        cutting_diameter_mm=payload.cutting_diameter_mm,
        l_d_ratio=l_d,
        max_safe_rpm=payload.max_safe_rpm,
        coolant_through=payload.coolant_through,
        components=payload.components,
        compatible_operation_types=payload.compatible_operation_types,
        status=payload.status,
        notes=payload.notes,
        created_by=payload.created_by,
    )
    db.add(asm)
    await db.commit()
    await db.refresh(asm)
    return ToolAssemblyOut.model_validate(asm)


@router.delete("/assemblies/{assembly_id}")
async def delete_tool_assembly(assembly_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    asm = await db.get(ToolAssembly, assembly_id)
    if not asm:
        raise HTTPException(404, detail="Инструментальная сборка не найдена")
    asm.status = "deleted"
    await db.commit()
    return {"status": "deleted", "id": str(assembly_id)}


@router.post("/validate-assembly")
async def validate_assembly(req: ValidateAssemblyRequest):
    return validate_tool_assembly_geometry(req)


# ── Batch Need & Deficit Purchase Request -> /procurement ─────────────────────


@router.get("/deficit")
async def list_tooling_deficit(
    process_plan_id: uuid.UUID | None = Query(None),
    batch_size: int = Query(10, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate tooling deficit across a process plan (or all orderable items)."""
    deficit_rows: list[dict[str, Any]] = []
    if process_plan_id:
        links = (
            (
                await db.execute(
                    select(OperationToolingLink).where(
                        OperationToolingLink.process_plan_id == process_plan_id,
                        OperationToolingLink.provision_status.in_(["shortage", "to_order"]),
                    )
                )
            )
            .scalars()
            .all()
        )
        for link in links:
            shortage = max(
                1.0, float(link.required_qty_per_batch or 1.0) - float(link.available_qty or 0.0)
            )
            deficit_rows.append(
                {
                    "source": "process_plan",
                    "link_id": str(link.id),
                    "tooling_item_id": str(link.tooling_item_id) if link.tooling_item_id else None,
                    "name": link.display_name,
                    "iso_code": link.iso_or_gost_code,
                    "required_qty": link.required_qty_per_batch,
                    "available_qty": link.available_qty,
                    "order_qty": math.ceil(shortage),
                    "unit_price_rub": link.estimated_cost_rub,
                    "supplier_hint": link.supplier_hint,
                    "provision_status": link.provision_status,
                }
            )
    else:
        items = (
            (
                await db.execute(
                    select(ToolingItem).where(
                        ToolingItem.status == "active",
                        or_(
                            ToolingItem.availability_source != "in_stock",
                            ToolingItem.stock_qty_cached <= 0,
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for item in items:
            est_qty = calculate_tool_batch_consumption(
                cutting_minutes_per_part=4.0,
                batch_size=batch_size,
                tool_life_minutes=item.tool_life_minutes or 30.0,
                cutting_edges_count=item.cutting_edges_count or 1,
            )
            deficit_rows.append(
                {
                    "source": "registry",
                    "tooling_item_id": str(item.id),
                    "name": item.name,
                    "iso_code": item.iso_code,
                    "required_qty": est_qty,
                    "available_qty": item.stock_qty_cached,
                    "order_qty": est_qty,
                    "unit_price_rub": item.unit_price_rub,
                    "supplier_hint": item.supplier_name_hint or item.brand,
                    "lead_time_days": item.lead_time_days,
                    "provision_status": "to_order",
                }
            )
    total_cost = sum(
        (r.get("unit_price_rub") or 0.0) * (r.get("order_qty") or 1) for r in deficit_rows
    )
    return {
        "items": deficit_rows,
        "total": len(deficit_rows),
        "estimated_total_rub": round(total_cost, 2),
    }


@router.post("/create-deficit-purchase-request", status_code=201)
async def create_deficit_purchase_request(
    payload: DeficitPurchaseRequestPayload,
    db: AsyncSession = Depends(get_db),
):
    """Skill: tech.create_tooling_deficit_request — Create PurchaseRequest in /procurement for missing tooling."""
    pr_items: list[dict[str, Any]] = []
    plan_names: list[str] = []

    if payload.process_plan_ids:
        for pid in payload.process_plan_ids:
            plan = await db.get(ManufacturingProcessPlan, pid)
            if plan:
                plan_names.append(f"{plan.product_name} ({plan.product_code or 'б/н'})")
            links = (
                (
                    await db.execute(
                        select(OperationToolingLink).where(
                            OperationToolingLink.process_plan_id == pid,
                            OperationToolingLink.provision_status.in_(["shortage", "to_order"]),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for link in links:
                order_qty = max(
                    1,
                    int(
                        round(
                            max(
                                1.0,
                                (link.required_qty_per_batch or 1.0) - (link.available_qty or 0.0),
                            )
                        )
                    ),
                )
                pr_items.append(
                    {
                        "name": f"{link.display_name}"
                        + (f" [{link.iso_or_gost_code}]" if link.iso_or_gost_code else ""),
                        "qty": order_qty,
                        "unit": "шт.",
                        "target_price": link.estimated_cost_rub,
                        "canonical_item_id": None,
                    }
                )

    if payload.tooling_item_ids:
        for tid in payload.tooling_item_ids:
            item = await db.get(ToolingItem, tid)
            if not item:
                continue
            qty = calculate_tool_batch_consumption(
                cutting_minutes_per_part=4.0,
                batch_size=payload.batch_size,
                tool_life_minutes=item.tool_life_minutes or 30.0,
                cutting_edges_count=item.cutting_edges_count or 1,
            )
            pr_items.append(
                {
                    "name": f"{item.name}" + (f" [{item.iso_code}]" if item.iso_code else ""),
                    "qty": qty,
                    "unit": "шт.",
                    "target_price": item.unit_price_rub,
                    "canonical_item_id": None,
                }
            )

    if not pr_items:
        raise HTTPException(
            422, detail="Нет дефицитных или заказных позиций инструмента для включения в заявку."
        )

    title = payload.title or (
        f"Закупка инструмента и оснастки по ТП: {', '.join(plan_names[:2])}"
        if plan_names
        else f"Закупка инструмента (партия {payload.batch_size} шт.)"
    )
    pr = PurchaseRequest(
        title=title[:500],
        requested_by=payload.requested_by,
        status="draft",
        items=pr_items,
        notes=payload.notes
        or "Сформировано автоматически из дефицитной ведомости инструмента (САПР ТП).",
    )
    db.add(pr)
    await db.flush()
    await log_action(
        db,
        action="tooling.create_deficit_purchase_request",
        entity_type="purchase_request",
        entity_id=pr.id,
        user_id=payload.requested_by,
        details={
            "items_count": len(pr_items),
            "process_plan_ids": [str(x) for x in payload.process_plan_ids],
        },
    )
    await db.commit()
    await db.refresh(pr)
    return {
        "status": "created",
        "purchase_request_id": str(pr.id),
        "title": pr.title,
        "items_count": len(pr_items),
        "url": "/procurement",
    }
