"""Equipment, workholding fixtures, metrology (КИП), and shop ETKS tariff domain models & helpers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import AliasChoices, BaseModel, Field


class WorkEnvelopeSpec(BaseModel):
    x_mm: float | None = None
    y_mm: float | None = None
    z_mm: float | None = None
    max_d_mm: float | None = None
    max_l_mm: float | None = None
    max_weight_kg: float | None = None


class MachinePassport(BaseModel):
    operation_types: list[str] = Field(default_factory=list)
    work_envelope_mm: WorkEnvelopeSpec = Field(default_factory=WorkEnvelopeSpec)
    spindle_taper: str | None = None
    turret_interface: str | None = None
    spindle_power_kw: float | None = None
    max_rpm: int | None = None
    axes_count: int | None = None
    cnc_system: str | None = None
    accuracy_class: str | None = None
    coolant_through_spindle: bool = False


class FixturePassport(BaseModel):
    fixture_kind: str | None = None
    mounting_interface: str | None = None
    clamp_min_mm: float | None = None
    clamp_max_mm: float | None = None
    basing_scheme_gost21495: str | None = None


class MetrologyPassport(BaseModel):
    range_text: str | None = None
    resolution_mm: float | None = None
    accuracy_grade: str | None = None
    registry_number: str | None = None
    calibration_valid_until: str | None = None
    calibration_status: str | None = None


class EquipmentResourceCreate(BaseModel):
    resource_type: str = Field(..., min_length=1, max_length=50)
    # machine | fixture | measuring_tool | workplace | auxiliary_equipment
    name: str = Field(..., min_length=1, max_length=500)
    code: str | None = None
    model: str | None = None
    standard: str | None = None
    capabilities: dict[str, Any] | None = None
    location: str | None = None
    status: str = "active"
    notes: str | None = None
    shop_code: str | None = None
    section_code: str | None = None
    workplace_code: str | None = None
    inventory_number: str | None = None
    machine_passport: dict[str, Any] | None = None
    fixture_passport: dict[str, Any] | None = None
    metrology_passport: dict[str, Any] | None = None
    hourly_rate_rub: float | None = Field(None, ge=0)
    tariff_grade_default: int | None = Field(None, ge=1, le=6)
    next_maintenance_at: datetime | None = None
    metadata_: dict[str, Any] | None = Field(
        None, validation_alias=AliasChoices("metadata_", "metadata"), serialization_alias="metadata"
    )


class EquipmentResourceUpdate(BaseModel):
    resource_type: str | None = None
    name: str | None = None
    code: str | None = None
    model: str | None = None
    standard: str | None = None
    capabilities: dict[str, Any] | None = None
    location: str | None = None
    status: str | None = None
    notes: str | None = None
    shop_code: str | None = None
    section_code: str | None = None
    workplace_code: str | None = None
    inventory_number: str | None = None
    machine_passport: dict[str, Any] | None = None
    fixture_passport: dict[str, Any] | None = None
    metrology_passport: dict[str, Any] | None = None
    hourly_rate_rub: float | None = Field(None, ge=0)
    tariff_grade_default: int | None = Field(None, ge=1, le=6)
    next_maintenance_at: datetime | None = None
    metadata_: dict[str, Any] | None = Field(
        None, validation_alias=AliasChoices("metadata_", "metadata"), serialization_alias="metadata"
    )


class EquipmentResourceOut(EquipmentResourceCreate):
    id: uuid.UUID
    created_at: datetime
    calibration_alert: str | None = None
    usage_count: int = 0
    used_in_plans: list[dict[str, Any]] = Field(default_factory=list)

    model_config = {"from_attributes": True, "populate_by_name": True}


class ShopTariffCreate(BaseModel):
    shop_code: str = Field(..., min_length=1, max_length=50)
    shop_name: str = Field(..., min_length=1, max_length=200)
    profession_code: str | None = None
    profession_name: str = Field(..., min_length=1, max_length=200)
    worker_grade: int = Field(4, ge=1, le=6)
    hourly_wage_rub: float = Field(650.0, ge=0)
    overhead_multiplier: float = Field(1.65, ge=1.0)
    social_tax_multiplier: float = Field(1.302, ge=1.0)
    is_active: bool = True


class ShopTariffUpdate(BaseModel):
    shop_code: str | None = None
    shop_name: str | None = None
    profession_code: str | None = None
    profession_name: str | None = None
    worker_grade: int | None = Field(None, ge=1, le=6)
    hourly_wage_rub: float | None = Field(None, ge=0)
    overhead_multiplier: float | None = Field(None, ge=1.0)
    social_tax_multiplier: float | None = Field(None, ge=1.0)
    is_active: bool | None = None


class ShopTariffOut(ShopTariffCreate):
    id: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}


class WorkpieceMatchRequest(BaseModel):
    operation_type: str = "turning"
    part_class: str | None = None
    max_d_mm: float | None = None
    max_l_mm: float | None = None
    width_mm: float | None = None
    height_mm: float | None = None
    weight_kg: float | None = None
    required_ra: float | None = None
    required_power_kw: float | None = None
    required_taper: str | None = None


def evaluate_calibration_alert(metrology_passport: dict[str, Any] | None) -> str | None:
    """Return 'expired' | 'expiring_soon' | 'valid' | None for measuring tools."""
    if not metrology_passport:
        return None
    raw_date = metrology_passport.get("calibration_valid_until")
    if not raw_date:
        return metrology_passport.get("calibration_status")
    try:
        dt_str = str(raw_date).strip()
        if len(dt_str) == 10:
            valid_until = datetime.fromisoformat(dt_str).replace(tzinfo=UTC)
        else:
            valid_until = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
            if valid_until.tzinfo is None:
                valid_until = valid_until.replace(tzinfo=UTC)
    except ValueError:
        return metrology_passport.get("calibration_status")
    now = datetime.now(UTC)
    if valid_until < now:
        return "expired"
    if valid_until <= now + timedelta(days=30):
        return "expiring_soon"
    return "valid"


def match_machine_for_workpiece(
    resource: Any,
    req: WorkpieceMatchRequest,
) -> dict[str, Any]:
    """Check geometric, kinematic, power, and spindle compatibility of a machine resource."""
    passport = resource.machine_passport or {}
    envelope = passport.get("work_envelope_mm") or {}
    op_types = [str(x).lower() for x in (passport.get("operation_types") or [])]
    reasons: list[str] = []
    compatible = True
    score = 100

    if resource.status != "active":
        compatible = False
        reasons.append(f"Станок не в строю (статус: {resource.status})")
        score -= 60

    req_op = (req.operation_type or "").lower()
    if op_types:
        if req_op not in op_types:
            compatible = False
            reasons.append(f"Не поддерживает операцию «{req.operation_type}»")
            score -= 50
    else:
        name_low = (resource.name or "").lower()
        op_keywords: dict[str, tuple[str, ...]] = {
            "turning": ("токар", "lathe", "16а20", "16к20", "st-20", "clx"),
            "milling": ("фрезер", "оц", "vf-", "cmx", "mill"),
            "drilling": ("сверл", "расточ", "фрезер", "2н135"),
            "grinding": ("шлиф", "3у131", "3л722"),
            "laser_cutting": ("лазер", "плазм"),
            "bending": ("листогиб", "гибоч"),
            "welding": ("свар", "mig", "tig"),
            "heat_treatment": ("печь", "твч", "терм"),
            "painting": ("окрас", "порошк", "камера"),
            "blank_preparation": ("ленточнопил", "пила", "отрез", "гильот"),
        }
        kws = op_keywords.get(req_op, ())
        if kws and not any(k in name_low for k in kws):
            compatible = False
            reasons.append("Тип оборудования не совпадает с операцией")
            score -= 45

    if req.max_d_mm and envelope.get("max_d_mm") and req.max_d_mm > float(envelope["max_d_mm"]):
        compatible = False
        reasons.append(f"Ø{req.max_d_mm} мм превышает макс. Ø{envelope['max_d_mm']} мм")
        score -= 40
    if req.max_l_mm and envelope.get("max_l_mm") and req.max_l_mm > float(envelope["max_l_mm"]):
        compatible = False
        reasons.append(f"Длина {req.max_l_mm} мм превышает РМЦ {envelope['max_l_mm']} мм")
        score -= 40
    if req.max_l_mm and envelope.get("x_mm") and req.max_l_mm > float(envelope["x_mm"]):
        compatible = False
        reasons.append(f"Габарит X={req.max_l_mm} мм превышает ход стола {envelope['x_mm']} мм")
        score -= 40
    if req.width_mm and envelope.get("y_mm") and req.width_mm > float(envelope["y_mm"]):
        compatible = False
        reasons.append(f"Габарит Y={req.width_mm} мм превышает ход стола {envelope['y_mm']} мм")
        score -= 40
    if req.height_mm and envelope.get("z_mm") and req.height_mm > float(envelope["z_mm"]):
        compatible = False
        reasons.append(f"Высота Z={req.height_mm} мм превышает ход Z {envelope['z_mm']} мм")
        score -= 40
    if (
        req.weight_kg
        and envelope.get("max_weight_kg")
        and req.weight_kg > float(envelope["max_weight_kg"])
    ):
        compatible = False
        reasons.append(
            f"Масса {req.weight_kg} кг превышает грузоподъёмность {envelope['max_weight_kg']} кг"
        )
        score -= 35
    if req.required_power_kw and passport.get("spindle_power_kw"):
        eff_power = float(passport["spindle_power_kw"]) * 0.85
        if req.required_power_kw > eff_power:
            compatible = False
            reasons.append(
                f"Требуемая мощность {req.required_power_kw:.1f} кВт > эффективной {eff_power:.1f} кВт"
            )
            score -= 30
    if req.required_taper:
        taper = str(passport.get("spindle_taper") or passport.get("turret_interface") or "").upper()
        if taper and req.required_taper.upper() not in taper:
            compatible = False
            reasons.append(f"Конус/интерфейс {taper} не совпадает с требуемым {req.required_taper}")
            score -= 25

    if compatible and not reasons:
        reasons.append("Полная совместимость по габаритам, мощности и оснастке")

    return {
        "id": str(resource.id),
        "code": resource.code,
        "name": resource.name,
        "model": resource.model,
        "shop_code": resource.shop_code,
        "status": resource.status,
        "hourly_rate_rub": resource.hourly_rate_rub or 1800.0,
        "spindle_taper": passport.get("spindle_taper") or passport.get("turret_interface"),
        "cnc_system": passport.get("cnc_system"),
        "compatible": compatible,
        "score": max(0, score),
        "reasons": reasons,
    }


def get_default_equipment_presets() -> list[dict[str, Any]]:
    """Standard Russian machine-building factory presets for instant one-click bootstrap."""
    valid_next_year = (datetime.now(UTC) + timedelta(days=280)).date().isoformat()
    expiring_soon = (datetime.now(UTC) + timedelta(days=18)).date().isoformat()
    expired_date = (datetime.now(UTC) - timedelta(days=12)).date().isoformat()

    return [
        # Machines
        {
            "resource_type": "machine",
            "code": "SAW-01",
            "inventory_number": "ИНВ-0101",
            "name": "Ленточнопильный станок Pilous ARG 300 Plus",
            "model": "Pilous ARG 300 Plus",
            "shop_code": "Ц01",
            "section_code": "УЧ-ЗАГ",
            "workplace_code": "РМ-01",
            "location": "Заготовительный участок",
            "hourly_rate_rub": 950.0,
            "tariff_grade_default": 3,
            "machine_passport": {
                "operation_types": ["blank_preparation"],
                "work_envelope_mm": {"max_d_mm": 300, "max_l_mm": 6000, "max_weight_kg": 800},
                "spindle_power_kw": 2.2,
                "accuracy_class": "Н",
            },
        },
        {
            "resource_type": "machine",
            "code": "LATHE-CNC-01",
            "inventory_number": "ИНВ-0201",
            "name": "Токарный обрабатывающий центр с ЧПУ Haas ST-20Y",
            "model": "Haas ST-20Y",
            "shop_code": "Ц02",
            "section_code": "УЧ-ЧПУ",
            "workplace_code": "РМ-05",
            "location": "Механический цех №2 (ЧПУ)",
            "hourly_rate_rub": 2800.0,
            "tariff_grade_default": 5,
            "machine_passport": {
                "operation_types": ["turning", "drilling", "boring"],
                "work_envelope_mm": {"max_d_mm": 381, "max_l_mm": 572, "max_weight_kg": 350},
                "turret_interface": "BMT65 / VDI40",
                "spindle_power_kw": 14.9,
                "max_rpm": 4000,
                "axes_count": 4,
                "cnc_system": "Haas NGC",
                "accuracy_class": "П",
                "coolant_through_spindle": True,
            },
        },
        {
            "resource_type": "machine",
            "code": "LATHE-UNIV-01",
            "inventory_number": "ИНВ-0202",
            "name": "Токарно-винторезный станок 16К20",
            "model": "16К20",
            "shop_code": "Ц02",
            "section_code": "УЧ-УНИВ",
            "workplace_code": "РМ-08",
            "location": "Механический цех №2",
            "hourly_rate_rub": 1400.0,
            "tariff_grade_default": 4,
            "machine_passport": {
                "operation_types": ["turning", "drilling", "boring"],
                "work_envelope_mm": {"max_d_mm": 400, "max_l_mm": 1000, "max_weight_kg": 600},
                "turret_interface": "25x25",
                "spindle_power_kw": 11.0,
                "max_rpm": 1600,
                "axes_count": 2,
                "accuracy_class": "Н",
            },
        },
        {
            "resource_type": "machine",
            "code": "MILL-CNC-01",
            "inventory_number": "ИНВ-0205",
            "name": "Вертикально-фрезерный ОЦ с ЧПУ Haas VF-2",
            "model": "Haas VF-2",
            "shop_code": "Ц02",
            "section_code": "УЧ-ЧПУ",
            "workplace_code": "РМ-12",
            "location": "Механический цех №2 (ЧПУ)",
            "hourly_rate_rub": 2900.0,
            "tariff_grade_default": 5,
            "machine_passport": {
                "operation_types": ["milling", "drilling", "boring", "reaming"],
                "work_envelope_mm": {"x_mm": 762, "y_mm": 406, "z_mm": 508, "max_weight_kg": 1360},
                "spindle_taper": "BT40",
                "spindle_power_kw": 22.4,
                "max_rpm": 8100,
                "axes_count": 3,
                "cnc_system": "Haas NGC",
                "accuracy_class": "П",
                "coolant_through_spindle": True,
            },
        },
        {
            "resource_type": "machine",
            "code": "MILL-5AX-01",
            "inventory_number": "ИНВ-0206",
            "name": "5-осевой обрабатывающий центр DMG MORI DMU 50",
            "model": "DMU 50 3rd Gen",
            "shop_code": "Ц02",
            "section_code": "УЧ-ЧПУ",
            "workplace_code": "РМ-14",
            "location": "Механический цех №2 (ЧПУ)",
            "hourly_rate_rub": 4600.0,
            "tariff_grade_default": 6,
            "machine_passport": {
                "operation_types": ["milling", "drilling", "boring", "reaming"],
                "work_envelope_mm": {"x_mm": 650, "y_mm": 520, "z_mm": 475, "max_weight_kg": 300},
                "spindle_taper": "HSK-A63",
                "spindle_power_kw": 35.0,
                "max_rpm": 15000,
                "axes_count": 5,
                "cnc_system": "Sinumerik 840D sl",
                "accuracy_class": "В",
                "coolant_through_spindle": True,
            },
        },
        {
            "resource_type": "machine",
            "code": "GRIND-CYL-01",
            "inventory_number": "ИНВ-0210",
            "name": "Круглошлифовальный станок 3У131",
            "model": "3У131",
            "shop_code": "Ц02",
            "section_code": "УЧ-ШЛИФ",
            "workplace_code": "РМ-20",
            "location": "Шлифовальный участок",
            "hourly_rate_rub": 2100.0,
            "tariff_grade_default": 5,
            "machine_passport": {
                "operation_types": ["grinding"],
                "work_envelope_mm": {"max_d_mm": 280, "max_l_mm": 710, "max_weight_kg": 150},
                "spindle_power_kw": 7.5,
                "accuracy_class": "В",
            },
        },
        {
            "resource_type": "machine",
            "code": "LASER-01",
            "inventory_number": "ИНВ-0301",
            "name": "Станок лазерной резки листа Bodor P3015 (3 кВт)",
            "model": "Bodor P3015",
            "shop_code": "Ц03",
            "section_code": "УЧ-ЛИСТ",
            "workplace_code": "РМ-01",
            "location": "Заготовительно-сварочный цех №3",
            "hourly_rate_rub": 3200.0,
            "tariff_grade_default": 4,
            "machine_passport": {
                "operation_types": ["laser_cutting", "blank_preparation"],
                "work_envelope_mm": {"x_mm": 3000, "y_mm": 1500, "z_mm": 20, "max_weight_kg": 900},
                "spindle_power_kw": 3.0,
                "cnc_system": "BodorPro 2.0",
                "accuracy_class": "П",
            },
        },
        {
            "resource_type": "machine",
            "code": "BEND-01",
            "inventory_number": "ИНВ-0302",
            "name": "Листогибочный пресс с ЧПУ Amada HFE 100-3",
            "model": "Amada HFE 100-3",
            "shop_code": "Ц03",
            "section_code": "УЧ-ЛИСТ",
            "workplace_code": "РМ-02",
            "location": "Заготовительно-сварочный цех №3",
            "hourly_rate_rub": 2400.0,
            "tariff_grade_default": 4,
            "machine_passport": {
                "operation_types": ["bending"],
                "work_envelope_mm": {"x_mm": 3100, "y_mm": 400, "z_mm": 200, "max_weight_kg": 500},
                "spindle_power_kw": 11.0,
                "cnc_system": "Amada AMNC",
                "accuracy_class": "П",
            },
        },
        {
            "resource_type": "machine",
            "code": "WELD-MIG-01",
            "inventory_number": "ИНВ-0305",
            "name": "Сварочный пост полуавтоматической сварки Kemppi FastMig X 350",
            "model": "Kemppi FastMig X 350",
            "shop_code": "Ц03",
            "section_code": "УЧ-СВАР",
            "workplace_code": "РМ-05",
            "location": "Сварочный участок цеха №3",
            "hourly_rate_rub": 1650.0,
            "tariff_grade_default": 5,
            "machine_passport": {
                "operation_types": ["welding"],
                "work_envelope_mm": {
                    "x_mm": 2400,
                    "y_mm": 1200,
                    "z_mm": 1000,
                    "max_weight_kg": 1500,
                },
                "spindle_power_kw": 14.0,
                "accuracy_class": "Н",
            },
        },
        {
            "resource_type": "machine",
            "code": "ASSY-BENCH-01",
            "inventory_number": "ИНВ-0401",
            "name": "Сборочный стенд с гидропрессом 40 т и пневмолинией",
            "model": "СТ-СБ-40",
            "shop_code": "Ц04",
            "section_code": "УЧ-СБОР",
            "workplace_code": "РМ-01",
            "location": "Сборочный цех №4",
            "hourly_rate_rub": 1350.0,
            "tariff_grade_default": 4,
            "machine_passport": {
                "operation_types": ["assembly", "benchwork", "testing", "packaging"],
                "work_envelope_mm": {
                    "x_mm": 2000,
                    "y_mm": 1200,
                    "z_mm": 1200,
                    "max_weight_kg": 2000,
                },
                "accuracy_class": "Н",
            },
        },
        {
            "resource_type": "machine",
            "code": "PAINT-01",
            "inventory_number": "ИНВ-0410",
            "name": "Камера порошковой окраски и полимеризации 3000×1500×1800",
            "model": "КПН-3000",
            "shop_code": "Ц04",
            "section_code": "УЧ-ОКР",
            "workplace_code": "РМ-10",
            "location": "Участок покрытий цеха №4",
            "hourly_rate_rub": 1900.0,
            "tariff_grade_default": 4,
            "machine_passport": {
                "operation_types": ["painting"],
                "work_envelope_mm": {
                    "x_mm": 3000,
                    "y_mm": 1500,
                    "z_mm": 1800,
                    "max_weight_kg": 500,
                },
            },
        },
        # Fixtures
        {
            "resource_type": "fixture",
            "code": "FIX-CHUCK-250",
            "inventory_number": "ОСН-0101",
            "name": "Патрон токарный 3-кулачковый самоцентрирующий Ø250 (сырые и калёные кулачки)",
            "model": "Bison 3204-250",
            "standard": "ГОСТ 2675-80",
            "shop_code": "Ц02",
            "location": "Кладовая ЦИЗ №2",
            "fixture_passport": {
                "fixture_kind": "3-кулачковый патрон",
                "mounting_interface": "A2-6",
                "clamp_min_mm": 12,
                "clamp_max_mm": 240,
                "basing_scheme_gost21495": "4-1-1 (двойная направляющая + упорный торец)",
            },
        },
        {
            "resource_type": "fixture",
            "code": "FIX-VISE-160",
            "inventory_number": "ОСН-0102",
            "name": "Тиски станочные прецизионные модульные 160 мм (с комплектом параллелек)",
            "model": "Kurt DX6 / ПТ-160",
            "standard": "ГОСТ 16518-96",
            "shop_code": "Ц02",
            "location": "Кладовая ЦИЗ №2",
            "fixture_passport": {
                "fixture_kind": "Тиски прецизионные",
                "mounting_interface": "Т-паз 16 мм",
                "clamp_min_mm": 5,
                "clamp_max_mm": 220,
                "basing_scheme_gost21495": "3-2-1 (установочная плоскость + направляющая губка + упор)",
            },
        },
        {
            "resource_type": "fixture",
            "code": "FIX-WELD-TBL",
            "inventory_number": "ОСН-0301",
            "name": "Сварочно-сборочный стол 3D системы D28 (2400×1200) с комплектом струбцин и угольников",
            "model": "Siegmund D28",
            "shop_code": "Ц03",
            "location": "Сварочный участок",
            "fixture_passport": {
                "fixture_kind": "Сборочно-сварочный стапель",
                "mounting_interface": "Отверстия D28 шаг 100 мм",
                "clamp_min_mm": 10,
                "clamp_max_mm": 2400,
                "basing_scheme_gost21495": "3-2-1 по базовым угольникам и прижимам",
            },
        },
        # Measuring tools (КИП)
        {
            "resource_type": "measuring_tool",
            "code": "KIP-CAL-150",
            "inventory_number": "КИП-001",
            "name": "Штангенциркуль цифровой ШЦЦ-I-150 0.01",
            "model": "Mitutoyo 500-196-30",
            "standard": "ГОСТ 166-89",
            "shop_code": "ОТК",
            "location": "Лаборатория ОТК / Цех №2",
            "metrology_passport": {
                "range_text": "0–150 мм",
                "resolution_mm": 0.01,
                "accuracy_grade": "±0.02 мм",
                "registry_number": "ГРСИ 41355-09",
                "calibration_valid_until": valid_next_year,
                "calibration_status": "valid",
            },
        },
        {
            "resource_type": "measuring_tool",
            "code": "KIP-MIC-50",
            "inventory_number": "КИП-002",
            "name": "Микрометр гладкий МК 25–50 0.01",
            "model": "МК-50-1 кл.1",
            "standard": "ГОСТ 6507-90",
            "shop_code": "ОТК",
            "location": "Лаборатория ОТК",
            "metrology_passport": {
                "range_text": "25–50 мм",
                "resolution_mm": 0.01,
                "accuracy_grade": "±0.004 мм",
                "registry_number": "ГРСИ 6507-90",
                "calibration_valid_until": expiring_soon,
                "calibration_status": "expiring_soon",
            },
        },
        {
            "resource_type": "measuring_tool",
            "code": "KIP-TORQUE-200",
            "inventory_number": "КИП-015",
            "name": 'Ключ динамометрический предельный 40–200 Н·м (1/2")',
            "model": "Gedore Torcofix K 40-200",
            "standard": "ГОСТ Р 51254-99",
            "shop_code": "Ц04",
            "location": "Сборочный цех №4",
            "metrology_passport": {
                "range_text": "40–200 Н·м",
                "resolution_mm": 1.0,
                "accuracy_grade": "±3%",
                "registry_number": "ГРСИ 54120-13",
                "calibration_valid_until": valid_next_year,
                "calibration_status": "valid",
            },
        },
        {
            "resource_type": "measuring_tool",
            "code": "KIP-USH-3",
            "inventory_number": "КИП-021",
            "name": "Универсальный шаблон сварщика УШС-3",
            "model": "УШС-3",
            "standard": "ТУ 3936-001",
            "shop_code": "ОТК",
            "location": "Участок ВИК/УЗК",
            "metrology_passport": {
                "range_text": "Катет 0–15 мм, зазор 0–5 мм",
                "resolution_mm": 0.5,
                "accuracy_grade": "±0.2 мм",
                "registry_number": "ГРСИ 31808-06",
                "calibration_valid_until": expired_date,
                "calibration_status": "expired",
            },
        },
    ]


def get_default_shop_tariffs() -> list[dict[str, Any]]:
    """Standard Russian ETKS shop labor tariffs for automatic costing."""
    return [
        {
            "shop_code": "Ц01",
            "shop_name": "Заготовительный цех",
            "profession_code": "17902",
            "profession_name": "Резчик металла на ножницах и прессах",
            "worker_grade": 3,
            "hourly_wage_rub": 480.0,
            "overhead_multiplier": 1.55,
            "social_tax_multiplier": 1.302,
        },
        {
            "shop_code": "Ц02",
            "shop_name": "Механический цех (ЧПУ и универсалы)",
            "profession_code": "16045",
            "profession_name": "Оператор станков с ПУ",
            "worker_grade": 5,
            "hourly_wage_rub": 780.0,
            "overhead_multiplier": 1.75,
            "social_tax_multiplier": 1.302,
        },
        {
            "shop_code": "Ц02",
            "shop_name": "Механический цех (ЧПУ и универсалы)",
            "profession_code": "19149",
            "profession_name": "Токарь-универсал",
            "worker_grade": 4,
            "hourly_wage_rub": 650.0,
            "overhead_multiplier": 1.65,
            "social_tax_multiplier": 1.302,
        },
        {
            "shop_code": "Ц03",
            "shop_name": "Заготовительно-сварочный цех",
            "profession_code": "19906",
            "profession_name": "Электрогазосварщик",
            "worker_grade": 5,
            "hourly_wage_rub": 740.0,
            "overhead_multiplier": 1.65,
            "social_tax_multiplier": 1.302,
        },
        {
            "shop_code": "Ц04",
            "shop_name": "Сборочный цех",
            "profession_code": "18466",
            "profession_name": "Слесарь механосборочных работ",
            "worker_grade": 4,
            "hourly_wage_rub": 620.0,
            "overhead_multiplier": 1.60,
            "social_tax_multiplier": 1.302,
        },
        {
            "shop_code": "ОТК",
            "shop_name": "Отдел технического контроля",
            "profession_code": "12965",
            "profession_name": "Контролёр станочных и слесарных работ",
            "worker_grade": 5,
            "hourly_wage_rub": 640.0,
            "overhead_multiplier": 1.50,
            "social_tax_multiplier": 1.302,
        },
    ]
