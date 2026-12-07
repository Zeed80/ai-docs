"""Automatic matching & binding of enterprise equipment, fixtures, tooling, and KIP to Process Plan operations."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ManufacturingOperation,
    ManufacturingProcessPlan,
    ManufacturingResource,
    OperationSetup,
    OperationToolingLink,
    OperationTransition,
    ToolingItem,
)
from app.domain.equipment import evaluate_calibration_alert
from app.domain.tp_cost_estimator import calculate_process_plan_cost

_OP_TYPE_MACHINE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "blank_preparation": ("пила", "ленточн", "отрез", "загот", "saw"),
    "turning": ("токар", "lathe", "cnc", "чпу"),
    "milling": ("фрезер", "обрабатывающ", "оц", "mill", "vmc", "haas"),
    "grinding": ("шлиф", "grind"),
    "laser_cutting": ("лазер", "laser", "резк"),
    "bending": ("гиб", "листогиб", "press", "bend"),
    "welding": ("свар", "mig", "mag", "tig", "weld"),
    "assembly": ("сбор", "слесар", "верстак", "стенд", "assembly"),
    "benchwork": ("слесар", "верстак", "зачист", "bench"),
    "painting": ("окрас", "порошк", "покрыт", "камер", "paint"),
    "quality_control": ("отк", "ким", "контрол", "плита повероч", "qc", "cmm"),
}

_OP_TYPE_FIXTURE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "turning": ("патрон", "люнет", "цанг", "центр", "chuck"),
    "milling": ("тиски", "делительн", "прижим", "усп", "vise"),
    "grinding": ("центр", "призм", "оправк", "магнит"),
    "welding": ("стапель", "стол свароч", "кондуктор", "струбцин", "прихват"),
    "assembly": ("стенд", "стапель", "тиски", "кондуктор"),
    "quality_control": ("призм", "плита", "стойка"),
}

_OP_TYPE_TOOL_CATEGORIES: dict[str, tuple[str, ...]] = {
    "turning": ("turning_holder", "insert", "boring_bar", "grooving", "threading", "drill"),
    "milling": ("solid_endmill", "indexable_mill", "drill", "tap", "reamer", "insert"),
    "drilling": ("drill", "tap", "reamer"),
    "grinding": ("grinding_wheel", "special"),
}

_OP_TYPE_KIP_KEYWORDS: dict[str, tuple[str, ...]] = {
    "turning": ("микрометр", "штангенциркуль", "нутромер", "калибр"),
    "milling": ("штангенциркуль", "нутромер", "глубиномер", "калибр", "индикатор"),
    "grinding": ("микрометр", "индикатор", "профилометр", "нутромер"),
    "welding": ("ушс", "шаблон свар", "линейк", "штангенциркуль"),
    "assembly": ("динамометр", "ключ", "щуп", "штангенциркуль"),
    "quality_control": ("штангенциркуль", "микрометр", "индикатор", "калибр"),
}


def _op_key(op: ManufacturingOperation) -> str:
    raw = (op.operation_type or "").lower().strip()
    if raw in _OP_TYPE_MACHINE_KEYWORDS:
        return raw
    name = (op.name or "").lower()
    if "токар" in name:
        return "turning"
    if "фрез" in name or "расточ" in name:
        return "milling"
    if "шлиф" in name:
        return "grinding"
    if "лазер" in name:
        return "laser_cutting"
    if "гиб" in name:
        return "bending"
    if "свар" in name:
        return "welding"
    if "окрас" in name or "покрыт" in name:
        return "painting"
    if "контрол" in name or "отк" in name:
        return "quality_control"
    if "загот" in name or "отрез" in name:
        return "blank_preparation"
    if "сбор" in name:
        return "assembly"
    if "слесар" in name or "зачист" in name:
        return "benchwork"
    return raw or "milling"


def _pick_machine(
    op_key: str,
    machines: list[ManufacturingResource],
) -> ManufacturingResource | None:
    # 1. Exact match on machine_passport.operation_types
    for m in machines:
        passport = m.machine_passport or {}
        ops = [str(x).lower() for x in (passport.get("operation_types") or [])]
        if op_key in ops:
            return m
    # 2. Keyword match on name / model / capabilities
    kws = _OP_TYPE_MACHINE_KEYWORDS.get(op_key, ())
    for m in machines:
        hay = f"{m.name} {m.model or ''} {m.code or ''}".lower()
        if any(k in hay for k in kws):
            return m
    return None


def _pick_fixture(
    op_key: str,
    fixtures: list[ManufacturingResource],
) -> ManufacturingResource | None:
    kws = _OP_TYPE_FIXTURE_KEYWORDS.get(op_key, ())
    for fx in fixtures:
        hay = f"{fx.name} {fx.code or ''} {(fx.fixture_passport or {}).get('basing_scheme_gost21495', '')}".lower()
        if any(k in hay for k in kws):
            return fx
    return None


def _pick_measuring_tool(
    op_key: str,
    kips: list[ManufacturingResource],
) -> ManufacturingResource | None:
    # Prefer tools with valid calibration (not expired)
    def _rank(r: ManufacturingResource) -> tuple[int, str]:
        alert = evaluate_calibration_alert(r.metrology_passport)
        score = (
            0 if alert == "ok" else (1 if alert == "expiring_soon" else (2 if alert is None else 3))
        )
        return (score, r.name)

    ordered = sorted(kips, key=_rank)
    kws = _OP_TYPE_KIP_KEYWORDS.get(op_key, ("штангенциркуль",))
    for k in ordered:
        hay = f"{k.name} {k.code or ''} {k.standard or ''}".lower()
        if any(kw in hay for kw in kws):
            return k
    return ordered[0] if ordered else None


def _pick_cutting_tool(
    op_key: str,
    tools: list[ToolingItem],
) -> ToolingItem | None:
    cats = _OP_TYPE_TOOL_CATEGORIES.get(op_key)
    if not cats:
        return None

    # Prefer in-stock tools with positive stock, then orderable catalog items
    def _rank(t: ToolingItem) -> tuple[int, int, str]:
        in_stock = (
            0 if (t.availability_source == "in_stock" and (t.stock_qty_cached or 0) > 0) else 1
        )
        cat_idx = cats.index(t.category) if t.category in cats else 99
        return (in_stock, cat_idx, t.name)

    matching = [t for t in tools if t.category in cats]
    if not matching:
        return None
    matching.sort(key=_rank)
    return matching[0]


async def auto_equip_process_plan(
    db: AsyncSession,
    plan_id: uuid.UUID,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Automatically bind enterprise machines, fixtures, cutting tools, and KIP to operations of a TP."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        return {"error": "plan_not_found"}

    operations = (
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

    resources = (
        (
            await db.execute(
                select(ManufacturingResource).where(ManufacturingResource.status != "retired")
            )
        )
        .scalars()
        .all()
    )
    machines = [
        r for r in resources if r.resource_type in {"machine", "workplace"} and r.status == "active"
    ]
    if not machines:
        machines = [r for r in resources if r.resource_type in {"machine", "workplace"}]
    fixtures = [r for r in resources if r.resource_type == "fixture"]
    kips = [r for r in resources if r.resource_type == "measuring_tool"]

    tools = (
        (await db.execute(select(ToolingItem).where(ToolingItem.status != "deleted")))
        .scalars()
        .all()
    )

    existing_links = (
        (
            await db.execute(
                select(OperationToolingLink).where(OperationToolingLink.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    links_by_op: dict[uuid.UUID, list[OperationToolingLink]] = {}
    for lnk in existing_links:
        links_by_op.setdefault(lnk.operation_id, []).append(lnk)

    existing_setups = (
        (await db.execute(select(OperationSetup).where(OperationSetup.process_plan_id == plan_id)))
        .scalars()
        .all()
    )
    setups_by_op: dict[uuid.UUID, list[OperationSetup]] = {}
    for st in existing_setups:
        setups_by_op.setdefault(st.operation_id, []).append(st)

    existing_transitions = (
        (
            await db.execute(
                select(OperationTransition).where(OperationTransition.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    tr_by_op: dict[uuid.UUID, list[OperationTransition]] = {}
    for tr in existing_transitions:
        tr_by_op.setdefault(tr.operation_id, []).append(tr)

    machines_bound = 0
    fixtures_bound = 0
    tooling_links_added = 0
    kip_bound = 0

    for op in operations:
        if op.is_subcontracted:
            continue
        key = _op_key(op)

        # 1. Machine binding
        if overwrite or op.machine_resource_id is None:
            m = _pick_machine(key, machines)
            if m:
                op.machine_resource_id = m.id
                if not op.department_code and m.shop_code:
                    op.department_code = m.shop_code
                machines_bound += 1

        # 2. Fixture binding + OperationSetup sync
        if overwrite or op.fixture_resource_id is None:
            fx = _pick_fixture(key, fixtures)
            if fx:
                op.fixture_resource_id = fx.id
                op_setups = setups_by_op.get(op.id) or []
                if op_setups:
                    if overwrite or op_setups[0].fixture_resource_id is None:
                        op_setups[0].fixture_resource_id = fx.id
                        if not op_setups[0].basing_description and fx.fixture_passport:
                            op_setups[0].basing_description = fx.fixture_passport.get(
                                "basing_scheme_gost21495"
                            )
                else:
                    basing = (fx.fixture_passport or {}).get(
                        "basing_scheme_gost21495"
                    ) or "Базирование по ГОСТ 21495"
                    st = OperationSetup(
                        process_plan_id=plan.id,
                        operation_id=op.id,
                        setup_code="А",
                        sequence_no=1,
                        basing_description=basing,
                        deprived_dof_scheme="3-2-1",
                        fixture_resource_id=fx.id,
                    )
                    db.add(st)
                    setups_by_op.setdefault(op.id, []).append(st)
                fixtures_bound += 1

        op_links = links_by_op.get(op.id) or []
        has_cutting = any(item.role in {"cutting", "auxiliary"} for item in op_links)
        has_measuring = any(item.role == "measuring" for item in op_links)

        # 3. Cutting tool binding
        if overwrite or not has_cutting:
            ti = _pick_cutting_tool(key, tools)
            if ti and not any(item.tooling_item_id == ti.id for item in op_links):
                avail = float(ti.stock_qty_cached or 0.0)
                prov = (
                    "in_stock"
                    if (ti.availability_source == "in_stock" and avail >= 1.0)
                    else "to_order"
                )
                lnk = OperationToolingLink(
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
                db.add(lnk)
                op_links.append(lnk)
                tooling_links_added += 1
                # Bind first main transition if unset
                for tr in tr_by_op.get(op.id) or []:
                    if tr.tooling_item_id is None:
                        tr.tooling_item_id = ti.id
                        break

        # 4. Measuring tool (КИП) binding
        if overwrite or not has_measuring:
            kip = _pick_measuring_tool(key, kips)
            if kip and not any(item.resource_id == kip.id for item in op_links):
                lnk = OperationToolingLink(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    role="measuring",
                    resource_id=kip.id,
                    display_name=kip.name,
                    iso_or_gost_code=kip.code or kip.standard,
                    required_qty_per_batch=1.0,
                    available_qty=1.0,
                    provision_status="in_stock",
                )
                db.add(lnk)
                op_links.append(lnk)
                kip_bound += 1
                for tr in tr_by_op.get(op.id) or []:
                    if tr.measuring_resource_id is None:
                        tr.measuring_resource_id = kip.id
                        break

    batch_size = int(plan.batch_size_default or 10)
    await db.commit()
    cost = await calculate_process_plan_cost(db, plan_id, batch_size=batch_size)
    return {
        "status": "ok",
        "plan_id": str(plan_id),
        "machines_bound": machines_bound,
        "fixtures_bound": fixtures_bound,
        "tooling_links_added": tooling_links_added,
        "kip_bound": kip_bound,
        "planned_unit_cost_rub": cost.get("planned_unit_cost_rub"),
    }
