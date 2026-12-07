"""Unified tooling registry domain schemas, assembly validation, batch consumption & presets."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any

from pydantic import AliasChoices, BaseModel, Field


class ToolingItemCreate(BaseModel):
    category: str = Field(..., min_length=1, max_length=60)
    iso_code: str | None = None
    name: str = Field(..., min_length=1, max_length=500)
    brand: str | None = None
    manufacturer_part_no: str | None = None
    gost_standard: str | None = None
    iso_material_groups: list[str] | None = None
    geometry_spec: dict[str, Any] | None = None
    availability_source: str = "in_stock"
    # in_stock | catalog_orderable | web_sourced | custom_manufacture
    inventory_item_id: uuid.UUID | None = None
    catalog_entry_id: uuid.UUID | None = None
    preferred_supplier_id: uuid.UUID | None = None
    supplier_name_hint: str | None = None
    source_url: str | None = None
    stock_qty_cached: float = Field(0.0, ge=0)
    storage_cell: str | None = None
    unit_price_rub: float | None = Field(None, ge=0)
    lead_time_days: int | None = Field(None, ge=0)
    tool_life_minutes: float = Field(30.0, gt=0)
    cutting_edges_count: int = Field(1, ge=1)
    regrind_allowed: bool = False
    analog_group_code: str | None = None
    notes: str | None = None
    status: str = "active"
    created_by: str = "user"
    metadata_: dict[str, Any] | None = Field(
        None, validation_alias=AliasChoices("metadata_", "metadata"), serialization_alias="metadata"
    )


class ToolingItemUpdate(BaseModel):
    category: str | None = None
    iso_code: str | None = None
    name: str | None = None
    brand: str | None = None
    manufacturer_part_no: str | None = None
    gost_standard: str | None = None
    iso_material_groups: list[str] | None = None
    geometry_spec: dict[str, Any] | None = None
    availability_source: str | None = None
    inventory_item_id: uuid.UUID | None = None
    catalog_entry_id: uuid.UUID | None = None
    preferred_supplier_id: uuid.UUID | None = None
    supplier_name_hint: str | None = None
    source_url: str | None = None
    stock_qty_cached: float | None = Field(None, ge=0)
    storage_cell: str | None = None
    unit_price_rub: float | None = Field(None, ge=0)
    lead_time_days: int | None = Field(None, ge=0)
    tool_life_minutes: float | None = Field(None, gt=0)
    cutting_edges_count: int | None = Field(None, ge=1)
    regrind_allowed: bool | None = None
    analog_group_code: str | None = None
    notes: str | None = None
    status: str | None = None
    metadata_: dict[str, Any] | None = Field(
        None, validation_alias=AliasChoices("metadata_", "metadata"), serialization_alias="metadata"
    )


class ToolingItemOut(ToolingItemCreate):
    id: uuid.UUID
    created_at: datetime
    usage_count: int = 0
    used_in_plans: list[dict[str, Any]] = Field(default_factory=list)

    model_config = {"from_attributes": True, "populate_by_name": True}


class ToolAssemblyComponent(BaseModel):
    role: str = "cutter"  # holder | collet | extension | cutter | insert
    tooling_item_id: str | None = None
    name: str
    iso_code: str | None = None
    qty: int = Field(1, ge=1)
    shank_or_taper: str | None = None
    length_mm: float | None = None
    diameter_mm: float | None = None


class ToolAssemblyCreate(BaseModel):
    code: str | None = None
    name: str = Field(..., min_length=1, max_length=500)
    machine_interface: str | None = None
    gage_length_mm: float | None = Field(None, gt=0)
    overhang_mm: float | None = Field(None, gt=0)
    cutting_diameter_mm: float | None = Field(None, gt=0)
    max_safe_rpm: int | None = Field(None, gt=0)
    coolant_through: bool = False
    components: list[dict[str, Any]] = Field(default_factory=list)
    compatible_operation_types: list[str] | None = None
    status: str = "active"
    notes: str | None = None
    created_by: str = "user"


class ToolAssemblyOut(ToolAssemblyCreate):
    id: uuid.UUID
    l_d_ratio: float | None = None
    created_at: datetime
    usage_count: int = 0
    used_in_plans: list[dict[str, Any]] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class ValidateAssemblyRequest(BaseModel):
    machine_interface: str | None = None
    overhang_mm: float | None = None
    cutting_diameter_mm: float | None = None
    components: list[dict[str, Any]] = Field(default_factory=list)


class DeficitPurchaseRequestPayload(BaseModel):
    process_plan_ids: list[uuid.UUID] = Field(default_factory=list)
    tooling_item_ids: list[uuid.UUID] = Field(default_factory=list)
    batch_size: int = Field(10, ge=1)
    title: str | None = None
    notes: str | None = None
    requested_by: str = "user"


def validate_tool_assembly_geometry(req: ValidateAssemblyRequest) -> dict[str, Any]:
    """Check L/D overhang ratio, spindle taper match, and component completeness."""
    warnings: list[str] = []
    errors: list[str] = []

    l_d: float | None = None
    if req.overhang_mm and req.cutting_diameter_mm and req.cutting_diameter_mm > 0:
        l_d = round(req.overhang_mm / req.cutting_diameter_mm, 2)
        if l_d >= 6.0:
            warnings.append(
                f"Высокий вылет L/D = {l_d}: рекомендуется демпфированная (антивибрационная) оправка и внутренний подвод СОЖ."
            )
        elif l_d >= 4.0:
            warnings.append(
                f"Вылет L/D = {l_d}: снизьте подачу на 20–30% для предотвращения вибраций."
            )

    roles = {str(c.get("role") or "") for c in req.components}
    if req.components and "cutter" not in roles and "insert" not in roles:
        warnings.append("В сборке не указана режущая часть (фреза/сверло/пластина).")

    if req.machine_interface:
        req_iface = req.machine_interface.upper().strip()
        for comp in req.components:
            if comp.get("role") == "holder" and comp.get("shank_or_taper"):
                holder_taper = str(comp["shank_or_taper"]).upper().strip()
                if req_iface not in holder_taper and holder_taper not in req_iface:
                    errors.append(
                        f"Несовместимость конусов: станок «{req_iface}», а оправка «{holder_taper}»."
                    )

    return {
        "valid": len(errors) == 0,
        "l_d_ratio": l_d,
        "errors": errors,
        "warnings": warnings,
    }


def calculate_tool_batch_consumption(
    cutting_minutes_per_part: float,
    batch_size: int,
    tool_life_minutes: float = 30.0,
    cutting_edges_count: int = 1,
    safety_factor: float = 1.15,
) -> int:
    """Calculate required tool/insert count for a batch based on cutting time and edge life."""
    if cutting_minutes_per_part <= 0 or batch_size <= 0:
        return 1
    total_cutting_min = cutting_minutes_per_part * batch_size * safety_factor
    life_per_item = max(5.0, tool_life_minutes) * max(1, cutting_edges_count)
    return max(1, int(math.ceil(total_cutting_min / life_per_item)))


def get_default_tooling_presets() -> list[dict[str, Any]]:
    """Realistic starter tooling catalog mixing in-stock ЦИЗ items and orderable catalog items."""
    return [
        # In-stock (ЦИЗ)
        {
            "category": "turning_holder",
            "iso_code": "PCLNR 2525M12",
            "name": "Державка токарная проходная 95° PCLNR 2525M12 (под пластину CNMG 1204)",
            "brand": "ZCC-CT",
            "manufacturer_part_no": "PCLNR2525M12",
            "gost_standard": "ISO 5610",
            "iso_material_groups": ["P", "M", "K"],
            "geometry_spec": {
                "shank_or_taper": "25x25",
                "insert_seat_code": "CNMG 1204",
                "overall_length_mm": 150,
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 6.0,
            "storage_cell": "ЦИЗ-А1-04",
            "unit_price_rub": 4800.0,
            "tool_life_minutes": 4000.0,
            "cutting_edges_count": 1,
            "analog_group_code": "PCLNR-2525M12",
        },
        {
            "category": "turning_insert",
            "iso_code": "CNMG 120408-PM YBC252",
            "name": "Пластина токарная СМП CNMG 120408-PM сплав YBC252 (получистовая/черновая сталь)",
            "brand": "ZCC-CT",
            "manufacturer_part_no": "CNMG120408-PM-YBC252",
            "gost_standard": "ISO 1832",
            "iso_material_groups": ["P", "K"],
            "geometry_spec": {"corner_radius_mm": 0.8, "insert_seat_code": "CNMG 1204"},
            "availability_source": "in_stock",
            "stock_qty_cached": 40.0,
            "storage_cell": "ЦИЗ-Б2-11",
            "unit_price_rub": 460.0,
            "tool_life_minutes": 25.0,
            "cutting_edges_count": 4,
            "analog_group_code": "CNMG-120408-P",
            "notes": "Аналог Sandvik CNMG 120408-PM 4425 / Korloy CNMG 120408-HM NC3220",
        },
        {
            "category": "turning_insert",
            "iso_code": "DCMT 11T304-PF YBM253",
            "name": "Пластина токарная чистовая DCMT 11T304-PF (сталь / нержавейка Ra 0.8–1.6)",
            "brand": "ZCC-CT",
            "manufacturer_part_no": "DCMT11T304-PF-YBM253",
            "gost_standard": "ISO 1832",
            "iso_material_groups": ["P", "M"],
            "geometry_spec": {"corner_radius_mm": 0.4, "insert_seat_code": "DCMT 11T3"},
            "availability_source": "in_stock",
            "stock_qty_cached": 20.0,
            "storage_cell": "ЦИЗ-Б2-14",
            "unit_price_rub": 520.0,
            "tool_life_minutes": 22.0,
            "cutting_edges_count": 2,
            "analog_group_code": "DCMT-11T304-PM",
        },
        {
            "category": "solid_endmill",
            "iso_code": "EM-4F-D12-AlTiN",
            "name": "Фреза концевая твердосплавная Ø12 Z=4 L=75 l=26 AlTiN (сталь / нержавейка)",
            "brand": "Gesac / ZCC-CT",
            "manufacturer_part_no": "GM-4E-D12.0",
            "iso_material_groups": ["P", "M", "K"],
            "geometry_spec": {
                "diameter_mm": 12.0,
                "cutting_length_mm": 26.0,
                "overall_length_mm": 75.0,
                "flutes_count": 4,
                "shank_or_taper": "Ø12 HA",
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 8.0,
            "storage_cell": "ЦИЗ-В1-03",
            "unit_price_rub": 2650.0,
            "tool_life_minutes": 45.0,
            "cutting_edges_count": 1,
            "regrind_allowed": True,
            "analog_group_code": "ENDMILL-4F-D12",
        },
        {
            "category": "indexable_mill",
            "iso_code": "BAP400R-50-22-4T",
            "name": "Фреза торцевая Ø50 Z=4 под пластины APMT 1604 (насадная Ø22)",
            "brand": "ZCC-CT",
            "manufacturer_part_no": "BAP400R-50-22-4T",
            "iso_material_groups": ["P", "M", "K", "N"],
            "geometry_spec": {
                "diameter_mm": 50.0,
                "flutes_count": 4,
                "shank_or_taper": "Насадная Ø22",
                "insert_seat_code": "APMT 1604",
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 3.0,
            "storage_cell": "ЦИЗ-В2-01",
            "unit_price_rub": 9400.0,
            "tool_life_minutes": 3000.0,
            "cutting_edges_count": 1,
        },
        {
            "category": "drill",
            "iso_code": "DRILL-SC-D8.5-5D-IC",
            "name": "Сверло твердосплавное Ø8.5 5×D с внутренним подводом СОЖ (под резьбу M10)",
            "brand": "Korloy",
            "manufacturer_part_no": "TPDC0850-5D",
            "iso_material_groups": ["P", "M", "K"],
            "geometry_spec": {
                "diameter_mm": 8.5,
                "cutting_length_mm": 47.0,
                "overall_length_mm": 89.0,
                "shank_or_taper": "Ø10 HA",
                "coolant_internal": True,
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 5.0,
            "storage_cell": "ЦИЗ-Г1-08",
            "unit_price_rub": 4100.0,
            "tool_life_minutes": 40.0,
            "cutting_edges_count": 1,
            "regrind_allowed": True,
        },
        {
            "category": "tap",
            "iso_code": "TAP-M10x1.5-HSSE-SPI",
            "name": "Метчик машинный спиральный M10×1.5 6H HSSE-TiN (глухие отверстия)",
            "brand": "Guhring / YG-1",
            "manufacturer_part_no": "T2399426",
            "gost_standard": "DIN 371 / ГОСТ 3266",
            "iso_material_groups": ["P", "M", "N"],
            "geometry_spec": {
                "diameter_mm": 10.0,
                "pitch_mm": 1.5,
                "shank_or_taper": "Ø10 квадрат 8",
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 7.0,
            "storage_cell": "ЦИЗ-Г2-10",
            "unit_price_rub": 1850.0,
            "tool_life_minutes": 35.0,
            "cutting_edges_count": 1,
        },
        {
            "category": "tool_holder",
            "iso_code": "BT40-ER32-70",
            "name": "Патрон цанговый BT40-ER32-70 балансировка G2.5 25000 об/мин",
            "brand": "SYIC / Kintek",
            "manufacturer_part_no": "BT40-ER32-70",
            "gost_standard": "MAS 403 BT40",
            "iso_material_groups": ["P", "M", "K", "N", "S", "H"],
            "geometry_spec": {
                "shank_or_taper": "BT40",
                "overall_length_mm": 70.0,
                "coolant_internal": True,
            },
            "availability_source": "in_stock",
            "stock_qty_cached": 10.0,
            "storage_cell": "ЦИЗ-ОПР-01",
            "unit_price_rub": 6200.0,
            "tool_life_minutes": 10000.0,
            "cutting_edges_count": 1,
        },
        # Orderable (Под заказ — нет на складе, но можно заложить в ТП и заказать!)
        {
            "category": "solid_endmill",
            "iso_code": "EM-3F-D16-ALU-DLC",
            "name": "Фреза концевая Ø16 Z=3 по алюминию DLC-покрытие (Д16Т / АМг6, высокоскоростная)",
            "brand": "TaeguTec / ZCC-CT",
            "manufacturer_part_no": "AL-3E-D16.0-DLC",
            "iso_material_groups": ["N"],
            "geometry_spec": {
                "diameter_mm": 16.0,
                "cutting_length_mm": 38.0,
                "overall_length_mm": 92.0,
                "flutes_count": 3,
                "shank_or_taper": "Ø16 HA",
            },
            "availability_source": "catalog_orderable",
            "supplier_name_hint": "ООО «ПромИнструмент-РФ»",
            "stock_qty_cached": 0.0,
            "unit_price_rub": 4950.0,
            "lead_time_days": 5,
            "tool_life_minutes": 90.0,
            "cutting_edges_count": 1,
            "analog_group_code": "ENDMILL-3F-D16-ALU",
            "notes": "Поставка под заказ 3–5 рабочих дней. Аналог Sandvik CoroMill Plura 1P230-1600.",
        },
        {
            "category": "boring_bar",
            "iso_code": "S25S-SCLCR 09-AV",
            "name": "Расточная антивибрационная державка Ø25 L=250 (L/D до 8) под CCMT 09T3",
            "brand": "Sandvik / Korloy",
            "manufacturer_part_no": "A25T-SCLCR09-AV",
            "iso_material_groups": ["P", "M", "K", "S"],
            "geometry_spec": {
                "diameter_mm": 25.0,
                "overall_length_mm": 250.0,
                "shank_or_taper": "Ø25",
                "insert_seat_code": "CCMT 09T3",
                "coolant_internal": True,
            },
            "availability_source": "catalog_orderable",
            "supplier_name_hint": "ТД «СтанкоИнструмент»",
            "stock_qty_cached": 0.0,
            "unit_price_rub": 34500.0,
            "lead_time_days": 10,
            "tool_life_minutes": 5000.0,
            "cutting_edges_count": 1,
            "analog_group_code": "BORING-AV-D25-CCMT09",
        },
        {
            "category": "reamer",
            "iso_code": "REAM-SC-D20-H7",
            "name": "Развёртка машинная твердосплавная Ø20 H7 (чистовая обработка отверстий Ra 0.8)",
            "brand": "Guhring",
            "manufacturer_part_no": "HR500-20.000-H7",
            "gost_standard": "DIN 8093 / ГОСТ 1672",
            "iso_material_groups": ["P", "M", "K"],
            "geometry_spec": {
                "diameter_mm": 20.0,
                "cutting_length_mm": 30.0,
                "overall_length_mm": 150.0,
                "shank_or_taper": "Ø20 HA",
            },
            "availability_source": "catalog_orderable",
            "supplier_name_hint": "ООО «Инструмент-Снаб»",
            "stock_qty_cached": 0.0,
            "unit_price_rub": 11200.0,
            "lead_time_days": 7,
            "tool_life_minutes": 50.0,
            "cutting_edges_count": 1,
        },
        {
            "category": "turning_insert",
            "iso_code": "CNGA 120408-CBN",
            "name": "Пластина кубический нитрид бора CBN CNGA 120408 (твёрдое точение 55–62 HRC)",
            "brand": "КЗТС / ZCC-CT",
            "manufacturer_part_no": "CNGA120408-YCB012",
            "gost_standard": "ISO 1832",
            "iso_material_groups": ["H"],
            "geometry_spec": {"corner_radius_mm": 0.8, "insert_seat_code": "CNGA 1204"},
            "availability_source": "catalog_orderable",
            "supplier_name_hint": "АО «КЗТС»",
            "stock_qty_cached": 0.0,
            "unit_price_rub": 3850.0,
            "lead_time_days": 4,
            "tool_life_minutes": 35.0,
            "cutting_edges_count": 4,
            "analog_group_code": "CNGA-120408-CBN",
        },
    ]
