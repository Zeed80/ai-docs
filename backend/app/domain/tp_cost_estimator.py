"""Planned Technological Cost Estimator (Плановая технологическая себестоимость детали и сборки)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BlankSpec,
    ManufacturingOperation,
    ManufacturingProcessPlan,
    ManufacturingResource,
    OperationAuxiliaryMaterial,
    OperationToolingLink,
    ShopTariffRate,
)

# Baseline material prices (RUB/kg) — user can override per plan
_MATERIAL_PRICE_RUB_KG: list[tuple[tuple[str, ...], float, float]] = [
    # (keywords, blank_price_rub_kg, scrap_return_rub_kg)
    (("вт", "титан", "ti-"), 3800.0, 450.0),
    (("12х18", "08х18", "нерж", "304", "316", "aisi"), 520.0, 95.0),
    (("д16", "амг", "амц", "ад31", "алюм", "6061", "7075"), 460.0, 130.0),
    (("бронз", "браж", "латун", "лс59"), 980.0, 420.0),
    (("40х", "30хгса", "38х2мюа", "х12мф", "легир"), 210.0, 24.0),
    (("сч", "вч", "чугун"), 145.0, 18.0),
    (("ст3", "ст20", "сталь 45", "09г2с", "сталь"), 135.0, 22.0),
]


def estimate_material_price_rub_kg(material: str | None) -> tuple[float, float]:
    m = (material or "").lower()
    for kws, price, scrap in _MATERIAL_PRICE_RUB_KG:
        if any(k in m for k in kws):
            return price, scrap
    return 150.0, 22.0


async def calculate_process_plan_cost(
    db: AsyncSession,
    plan_id: uuid.UUID,
    *,
    batch_size: int | None = None,
    material_price_override_rub_kg: float | None = None,
) -> dict[str, Any]:
    """Compute transparent unit and batch technological cost with batch-size curve."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan:
        raise ValueError("ProcessPlan not found")

    n_batch = max(1, int(batch_size or plan.batch_size_default or 10))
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
    blank = (
        await db.execute(select(BlankSpec).where(BlankSpec.process_plan_id == plan_id))
    ).scalar_one_or_none()
    aux_rows = (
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
    tooling_links = (
        (
            await db.execute(
                select(OperationToolingLink).where(OperationToolingLink.process_plan_id == plan_id)
            )
        )
        .scalars()
        .all()
    )
    tariffs = (await db.execute(select(ShopTariffRate))).scalars().all()

    tariff_by_shop_grade: dict[tuple[str, int], ShopTariffRate] = {
        (t.shop_code, t.worker_grade): t for t in tariffs
    }
    tariff_by_grade: dict[int, ShopTariffRate] = {t.worker_grade: t for t in tariffs}

    # 1. Material & scrap return
    price_kg, scrap_kg = estimate_material_price_rub_kg(
        (blank.material_grade if blank else None) or plan.material
    )
    if material_price_override_rub_kg is not None and material_price_override_rub_kg >= 0:
        price_kg = float(material_price_override_rub_kg)

    mass_blank = float(blank.mass_blank_kg) if (blank and blank.mass_blank_kg) else 0.0
    mass_part = float(blank.mass_part_kg) if (blank and blank.mass_part_kg) else 0.0
    scrap_mass = max(0.0, mass_blank - mass_part)
    material_cost = round(mass_blank * price_kg, 2)
    scrap_credit = round(scrap_mass * scrap_kg, 2)
    net_material_cost = round(max(0.0, material_cost - scrap_credit), 2)

    # 2. Auxiliary materials
    aux_cost = round(
        sum(float(a.norm_qty_per_unit or 0.0) * float(a.unit_price_rub or 0.0) for a in aux_rows),
        2,
    )

    # 3. Tooling wear / amortization per unit
    tooling_amort_cost = 0.0
    for tl in tooling_links:
        if tl.role == "cutting" and tl.estimated_cost_rub:
            # Spread required_qty_per_batch across batch
            tooling_amort_cost += (
                float(tl.estimated_cost_rub) * float(tl.required_qty_per_batch or 1.0)
            ) / max(n_batch, 1)
    tooling_amort_cost = round(tooling_amort_cost, 2)

    # 4. Machine-hours, labor, and subcontracting across operations
    machine_ids = {op.machine_resource_id for op in ops if op.machine_resource_id}
    machines_map: dict[uuid.UUID, ManufacturingResource] = {}
    if machine_ids:
        m_rows = (
            (
                await db.execute(
                    select(ManufacturingResource).where(ManufacturingResource.id.in_(machine_ids))
                )
            )
            .scalars()
            .all()
        )
        machines_map = {m.id: m for m in m_rows}

    def _compute_ops_cost(batch_n: int) -> tuple[float, float, float, float, list[dict[str, Any]]]:
        mach_total = 0.0
        labor_total = 0.0
        subcontract_total = 0.0
        norm_total_min = 0.0
        op_breakdown: list[dict[str, Any]] = []

        for op in ops:
            tsht = float(
                op.tsht_minutes
                or ((op.to_minutes or 0.0) + (op.tv_minutes or 0.0))
                or (op.labor_minutes or 0.0)
            )
            tpz = float(op.tpz_minutes or op.setup_minutes or 0.0)
            tsht_k = tsht + tpz / max(batch_n, 1)
            norm_total_min += tsht_k

            if op.is_subcontracted:
                sub_c = float(op.subcontract_cost_rub or 0.0)
                subcontract_total += sub_c
                op_breakdown.append(
                    {
                        "operation_id": str(op.id),
                        "sequence_no": op.sequence_no,
                        "name": op.name,
                        "is_subcontracted": True,
                        "tsht_k_minutes": round(tsht_k, 2),
                        "machine_cost_rub": 0.0,
                        "labor_cost_rub": 0.0,
                        "subcontract_cost_rub": round(sub_c, 2),
                        "total_rub": round(sub_c, 2),
                    }
                )
                continue

            machine = machines_map.get(op.machine_resource_id) if op.machine_resource_id else None
            machine_rate = (
                float(machine.hourly_rate_rub) if (machine and machine.hourly_rate_rub) else 1800.0
            )
            grade = int(
                op.worker_grade
                or (machine.tariff_grade_default if machine and machine.tariff_grade_default else 4)
            )
            shop = op.department_code or (machine.shop_code if machine else None) or "Ц02"
            tariff = tariff_by_shop_grade.get((shop, grade)) or tariff_by_grade.get(grade)
            wage_h = float(tariff.hourly_wage_rub) if tariff else 650.0
            social_k = float(tariff.social_tax_multiplier) if tariff else 1.302
            workers = max(1, int(op.workers_count or 1))

            hours = tsht_k / 60.0
            m_cost = round(hours * machine_rate, 2)
            l_cost = round(hours * wage_h * social_k * workers, 2)
            mach_total += m_cost
            labor_total += l_cost

            op_breakdown.append(
                {
                    "operation_id": str(op.id),
                    "sequence_no": op.sequence_no,
                    "name": op.name,
                    "is_subcontracted": False,
                    "tsht_k_minutes": round(tsht_k, 2),
                    "machine_cost_rub": m_cost,
                    "labor_cost_rub": l_cost,
                    "subcontract_cost_rub": 0.0,
                    "total_rub": round(m_cost + l_cost, 2),
                }
            )
        return (
            round(mach_total, 2),
            round(labor_total, 2),
            round(subcontract_total, 2),
            round(norm_total_min, 2),
            op_breakdown,
        )

    mach_c, labor_c, sub_c, total_min, op_rows = _compute_ops_cost(n_batch)

    # 5. Child process plans (for assembly roll-up)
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
    child_parts_cost = round(sum(float(cp.planned_unit_cost_rub or 0.0) for cp in child_plans), 2)

    unit_cost = round(
        net_material_cost
        + aux_cost
        + tooling_amort_cost
        + mach_c
        + labor_c
        + sub_c
        + child_parts_cost,
        2,
    )

    # Batch-size cost curve
    curve: list[dict[str, Any]] = []
    for qty in (1, 5, 10, 50, 100, 500, 1000):
        mc, lc, sc, tmin, _ = _compute_ops_cost(qty)
        tool_q = round(
            sum(
                (float(tl.estimated_cost_rub or 0.0) * float(tl.required_qty_per_batch or 1.0))
                / max(qty, 1)
                for tl in tooling_links
                if tl.role == "cutting"
            ),
            2,
        )
        c_qty = round(net_material_cost + aux_cost + tool_q + mc + lc + sc + child_parts_cost, 2)
        curve.append({"batch_size": qty, "unit_cost_rub": c_qty, "tsht_k_minutes": tmin})

    summary = {
        "batch_size": n_batch,
        "total_norm_minutes": total_min,
        "material_gross_rub": material_cost,
        "scrap_credit_rub": scrap_credit,
        "material_net_rub": net_material_cost,
        "auxiliary_materials_rub": aux_cost,
        "tooling_wear_rub": tooling_amort_cost,
        "machine_hours_rub": mach_c,
        "labor_with_tax_rub": labor_c,
        "subcontracting_rub": sub_c,
        "child_parts_rollup_rub": child_parts_cost,
        "planned_unit_cost_rub": unit_cost,
        "planned_batch_cost_rub": round(unit_cost * n_batch, 2),
        "batch_curve": curve,
        "operations": op_rows,
    }

    plan.planned_unit_cost_rub = unit_cost
    plan.cost_summary = summary
    plan.total_norm_minutes = total_min
    await db.commit()
    return summary
