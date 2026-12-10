"""End-to-end VLM drawing analysis -> ГОСТ ЕСТД MK (Route Card) + OK (Operation Card) + tooling/equipment/fixtures.

Reads an attached engineering drawing image or PDF directly from MinIO storage,
auto-orients rotated GOST scans, extracts the ГОСТ 2.104 title block (high-res
zoom pass) + full-sheet geometry/tolerances/roughness via the local VLM, and builds:
  1. Structured drawing passport (part name, designation, material, ISO 513 group,
     mass, scale, blank recommendation, overall dimensions, surfaces, GD&T & ТТ).
  2. Interactive clarification assessment (`needs_clarification`, `missing_fields`,
     `clarification_questions`) when material or critical inputs are unreadable
     or missing, instead of silently guessing "Сталь 45".
  3. Route Card (Маршрутная карта, ГОСТ 3.1118) matched against enterprise
     machine passports (`ManufacturingResource`) with equipment, fixtures, and КИП.
  4. Operation Card (Операционная карта, ГОСТ 3.1702) and ready-to-publish
     `route_card_report` / `operation_card_report` tables for `workspace.general`.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
from typing import Any

from pydantic import BaseModel, Field

from app.domain.tool_selection import IsoMaterialProfile


class ExtractedSurface(BaseModel):
    name: str = "Поверхность"
    surface_type: str = "external_cylinder"
    diameter_mm: float | None = None
    end_diameter_mm: float | None = None
    depth_mm: float | None = None
    width_mm: float | None = None
    length_mm: float | None = None
    axial_z_mm: float | None = None
    center_x_mm: float | None = None
    center_y_mm: float | None = None
    pcd_mm: float | None = None
    angle_deg: float | None = None
    through: bool | None = None
    chamfer_mm: float | None = None
    fillet_radius_mm: float | None = None
    datum_ref: str | None = None
    roughness_ra: float | None = None
    tolerance: str | None = None
    thread_spec: str | None = None
    quantity: int = 1
    gdt_notes: str | None = None


class AssemblyBomItem(BaseModel):
    position: int = 1
    designation: str | None = None
    name: str = "Деталь"
    quantity: int = 1
    material_or_standard: str | None = None
    item_kind: str = "part"  # part | subassembly | standard | material


class DrawingTitleBlockPass(BaseModel):
    part_name: str | None = None
    designation: str | None = None
    material: str | None = None
    material_confidence: str = "missing"  # high | medium | low | missing
    mass_kg: float | None = None
    scale: str | None = None
    hardness_hrc: float | None = None
    heat_treatment: str | None = None
    coating: str | None = None
    general_tolerance_class: str | None = None
    general_roughness_ra: float | None = None
    technical_requirements: list[str] = Field(default_factory=list)
    notes: str = ""


class DrawingVisionAnalysis(BaseModel):
    drawing_kind: str = Field(
        default="part",
        description="part | assembly | weldment | sheet_metal | construction | scheme",
    )
    part_name: str = "Деталь по чертежу"
    designation: str | None = None
    material: str | None = None
    material_confidence: str = "high"  # high | medium | low | missing
    mass_kg: float | None = None
    scale: str | None = None
    hardness_hrc: float | None = None
    heat_treatment: str | None = None
    coating: str | None = None
    general_tolerance_class: str | None = None
    datum_bases: list[str] = Field(default_factory=list)
    part_class: str = Field(
        default="rotational",
        description="rotational (вал/втулка/фланец/кольцо) | prismatic (корпус/плита/кронштейн) | sheet",
    )
    blank_type: str | None = None
    overall_length_mm: float | None = None
    overall_diameter_mm: float | None = None
    overall_width_mm: float | None = None
    overall_height_mm: float | None = None
    sheet_thickness_mm: float | None = None
    bend_count: int | None = None
    bend_radius_mm: float | None = None
    general_roughness_ra: float | None = None
    blank_recommendation: str | None = None
    technical_requirements: list[str] = Field(default_factory=list)
    weld_joints: list[str] = Field(default_factory=list)
    bom_items: list[AssemblyBomItem] = Field(default_factory=list)
    surfaces: list[ExtractedSurface] = Field(default_factory=list)
    confidence: str = "medium"
    orientation_applied: str = "0"
    unreadable_or_missing: list[str] = Field(default_factory=list)
    notes: str = ""


_TITLE_BLOCK_ZOOM_PROMPT = """Ты — эксперт ЕСКД / ГОСТ 2.104 по чтению основной надписи (штампа) и технических требований машиностроительных чертежей.
Перед тобой увеличенный фрагмент правого нижнего угла чертежа с основной надписью (ГОСТ 2.104, форма 1) и техническими требованиями над ней.

Расположение граф в основной надписи ГОСТ 2.104 (справа от таблицы изменений):
- Графа 2 (широкая ВЕРХНЯЯ ячейка над наименованием): **Обозначение документа** (например: КП.00.16.00.01, АБВГ.711141.002).
- Графа 1 (крупная СРЕДНЯЯ ячейка под обозначением): **Наименование детали** (например: Корпус, Вал, Втулка, Фланец).
- Графа 3 (крупная НИЖНЯЯ ячейка строго ПОД наименованием!): **Материал детали и ГОСТ материала** (например: СЧ18-36 ГОСТ 1412-70, Сталь 45 ГОСТ 1050-2013, 40Х ГОСТ 4543-2016, 12Х18Н10Т, Д16Т, БрАЖ9-4).
  ВНИМАНИЕ: в рукописном чертёжном шрифте ГОСТ 2.304 буква «Ч» в марках чугуна (СЧ18-36, СЧ20, ВЧ50, КЧ35) часто похожа на цифру «4» — внимательно проверяй, если рядом ГОСТ 1412 / 7293 / 1215, это именно «СЧ» / «ВЧ» / «КЧ»!
- Графы справа от наименования: Литера (У, О, А), **Масса** (в кг, например 2,200 → 2.2), **Масштаб** (например 1:1).
- Над штампом: нумерованные **Технические требования** (1. ..., 2. ...).

Верни СТРОГО валидный JSON (без markdown-обёрток):
{
  "part_name": "наименование из графы 1 или null",
  "designation": "обозначение из графы 2 (верхняя строка) или null",
  "material": "полная марка материала и ГОСТ из графы 3 (под наименованием) или null",
  "material_confidence": "high | medium | low | missing",
  "mass_kg": число массы в кг или null,
  "scale": "масштаб (например 1:1) или null",
  "hardness_hrc": число твёрдости HRC из техтребований или null,
  "heat_treatment": "термообработка из ТТ (например: Закалка ТВЧ 42...46 HRC, Цементация h=0.8) или null",
  "coating": "покрытие из ТТ (например: Хим.Окс.прм, Ц9.хр, Ан.Окс) или null",
  "general_tolerance_class": "неуказанные предельные отклонения (например: H14, h14, ±IT14/2 ГОСТ 30893.1-m) или null",
  "general_roughness_ra": общая шероховатость Ra или null,
  "technical_requirements": ["список видимых пунктов ТТ"],
  "notes": "что удалось прочитать уверенно, а что неразборчиво"
}

КРИТИЧЕСКОЕ ПРАВИЛО:
- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО выдумывать или подставлять «Сталь 45» по умолчанию! Если графа 3 пуста или текст неразборчив — верни `"material": null` и `"material_confidence": "missing"`.
"""

_DRAWING_VLM_PROMPT = """Ты — главный технолог машиностроительного производства (ЕСКД / ГОСТ ЕСТД).
Внимательно изучи изображение машиностроительного чертежа (лист уже развёрнут в нормальное положение) и извлеки ВСЕ видимые инженерные параметры в строгий JSON.

Верни ТОЛЬКО валидный JSON следующей структуры (без markdown-обёрток и лишнего текста):
{
  "drawing_kind": "part | assembly | weldment | sheet_metal | construction | scheme",
  "part_name": "название детали (например: Корпус / Вал ступенчатый / Втулка / Фланец)",
  "designation": "обозначение из штампа или null",
  "material": "марка материала из штампа (например: СЧ18-36 ГОСТ 1412-70, Сталь 45, 40Х, 12Х18Н10Т, Д16Т) или null",
  "material_confidence": "high | medium | low | missing",
  "mass_kg": число массы в кг или null,
  "scale": "масштаб или null",
  "hardness_hrc": число твёрдости HRC из техтребований или null,
  "heat_treatment": "термообработка (закалка, отпуск, цементация, нормализация) или null",
  "coating": "покрытие (Хим.Окс.прм, Ц9.хр, окраска) или null",
  "general_tolerance_class": "неуказанные допуски (H14, h14, ±IT14/2, ГОСТ 30893.1-m) или null",
  "datum_bases": ["список обозначений технологических баз на чертеже: А, Б, В"],
  "part_class": "rotational" (тело вращения: вал, втулка, фланец, ось, шкив) или "prismatic" (корпус, плита, кронштейн, планка, литой тройник) или "sheet",
  "blank_type": "отливка | прокат | поковка | штамповка | лист | null",
  "overall_length_mm": число (наибольший габарит L) или null,
  "overall_diameter_mm": число (наружный диаметр для тел вращения) или null,
  "overall_width_mm": число или null,
  "overall_height_mm": число или null,
  "sheet_thickness_mm": толщина листа s в мм (для листовых деталей) или null,
  "bend_count": число гибов (для листовых деталей) или null,
  "bend_radius_mm": внутренний радиус гиба в мм или null,
  "general_roughness_ra": общая шероховатость Ra (в правом верхнем углу) или null,
  "blank_recommendation": "рекомендуемая заготовка с учётом материала и формы (для чугуна СЧ/ВЧ — Отливка ГОСТ 26645, для стали — круг/плита с припуском) или null",
  "technical_requirements": ["список видимых технических требований (неуказанные радиусы, термообработка, покрытие, неуказанные допуски)"],
  "weld_joints": ["обозначения сварных швов ГОСТ 5264/14771 (если сварной узел), например: ГОСТ 5264-80-Т1-Δ5"],
  "bom_items": [
    {
      "position": 1,
      "designation": "обозначение позиции спецификации или null",
      "name": "наименование детали/стандартного изделия",
      "quantity": 1,
      "material_or_standard": "материал или ГОСТ стандарта",
      "item_kind": "part | subassembly | standard | material"
    }
  ],
  "surfaces": [
    {
      "name": "краткое название поверхности (например: Наружная резьба M36x2, Внутреннее отверстие Ø28 Rz20, Штуцер Ø30/Ø22, 4 отв. Ø12 на Ø90)",
      "surface_type": "одно из: hole | blind_hole | through_hole | thread_internal | thread_external | plane | pocket | slot | groove | external_cylinder | internal_cylinder | chamfer",
      "diameter_mm": число или null,
      "end_diameter_mm": конечный диаметр (для конусов) или null,
      "depth_mm": число или null,
      "width_mm": число или null,
      "length_mm": число или null,
      "axial_z_mm": осевая координата Z начала ступени от левого торца (для тел вращения) или null,
      "center_x_mm": координата X центра отверстия/паза (для корпусных/плит) или null,
      "center_y_mm": координата Y центра отверстия/паза или null,
      "pcd_mm": диаметр окружности центров отверстий (делительный диаметр фланца) или null,
      "angle_deg": угол фаски/конуса/расположения в градусах или null,
      "through": true (сквозное) | false (глухое) | null,
      "chamfer_mm": размер фаски в мм или null,
      "fillet_radius_mm": радиус скругления/галтели в мм или null,
      "datum_ref": "обозначение базы (А, Б, В) или null",
      "roughness_ra": число Ra (если на чертеже Rz20, переводи Rz/4 ≈ 5.0; если 2,5 — это Ra 2.5) или null,
      "tolerance": "допуск/квалитет (H7, h6, ±0.05) или null",
      "thread_spec": "обозначение резьбы (M36x2, M24x2, M10x1.5, G1/2) или null",
      "quantity": целое число (по умолчанию 1),
      "gdt_notes": "допуск формы/расположения (биение, соосность, перпендикулярность) или null"
    }
  ],
  "confidence": "high" | "medium" | "low",
  "unreadable_or_missing": ["список нечитаемых или отсутствующих критичных данных, например: material, tolerances"],
  "notes": "что видно чётко, а какие размеры/штамп нечитаемы и требуют уточнения"
}

Правила:
- Перечисли КАЖДУЮ видимую обрабатываемую поверхность (наружные/внутренние цилиндры, торцы, отверстия, резьбы M.., канавки, штуцеры, выносные элементы А/Б, пазы, фаски).
- НЕ путай чертёж отдельной детали с выносными элементами А(2:1), Б(2:1) и разрезами со сборочным чертежом (сборочный имеет номера позиций на полках-выносках и спецификацию).
- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО выдумывать или подставлять «Сталь 45», если материал нечитаем или отсутствует: поставь `"material": null`, `"material_confidence": "missing"`, и добавь `"material"` в `unreadable_or_missing`.
"""

_UNCERTAIN_MATERIAL_RE = re.compile(
    r"(нечитаем|не\s+указан|не\s+видно|неизвест|уточн|предполож|отсутств|unknown|unreadable|missing|^\s*\?\s*$)",
    re.I,
)

# Common OCR confusion in cursive GOST font: СЧ18-36 -> С418-36, ВЧ50 -> В450, КЧ35 -> К435
_CAST_IRON_OCR_FIX_RE = re.compile(r"\b([СВКСсвк])4(\d{2}(?:-\d{2})?)\b")


def clean_extracted_material(
    raw_material: str | None,
    *,
    raw_designation: str | None = None,
) -> tuple[str | None, str, str | None]:
    """Sanitize VLM-extracted material string and fix common GOST cast-iron OCR confusions.

    Returns ``(clean_material, confidence, corrected_designation)``.
    If the model hallucinated a fallback while admitting the stamp is unreadable
    (e.g. ``"Сталь 45 (марка нечитаема в штампе)"``), returns ``(None, "missing", raw_designation)``.
    """
    desig = (raw_designation or "").strip() or None
    mat = (raw_material or "").strip()

    if not mat or mat.lower() in {"null", "none", "n/a", "-", "—"}:
        return None, "missing", desig

    if _UNCERTAIN_MATERIAL_RE.search(mat):
        return None, "missing", desig

    # Fix С418-36 -> СЧ18-36 when paired with cast iron GOST or standalone С4xx-xx pattern
    has_cast_iron_gost = bool(re.search(r"гост\s*(1412|7293|1215)", mat, re.I))
    if has_cast_iron_gost or re.search(r"\b[СВК]4\d{2}-\d{2}\b", mat):
        mat = _CAST_IRON_OCR_FIX_RE.sub(r"\1Ч\2", mat)

    # Sometimes VLM puts "С418-36" / "СЧ18-36" into designation and only "ГОСТ 1412-70" into material
    if has_cast_iron_gost and not re.search(r"(сч|вч|кч|чугун)", mat, re.I) and desig:
        desig_fixed = _CAST_IRON_OCR_FIX_RE.sub(r"\1Ч\2", desig)
        if re.fullmatch(r"(?:СЧ|ВЧ|КЧ)\s*\d{2}(?:-\d{2})?", desig_fixed, re.I):
            mat = f"{desig_fixed} {mat}".strip()
            desig = None

    return mat, "high", desig


def build_cad_3d_spec_from_analysis(analysis: DrawingVisionAnalysis) -> dict[str, Any]:
    """Synthesize a unified 3D CAD + GOST ESTD manufacturing spec from DrawingVisionAnalysis.

    Bridges VLM drawing extraction directly to:
      1) 3D EMG / B-Rep construction (`main_view` outer/bore sections for rotational parts,
         `body` plate/prismatic profile + holes/pockets/bends, or `assembly` BOM + welds);
      2) GOST ESTD route & operation card planning (`manufacturing_process_inputs`).
    """
    surfaces = list(analysis.surfaces or [])
    drawing_kind = (analysis.drawing_kind or "part").lower()
    part_class = (analysis.part_class or "rotational").lower()

    overall_dims = {
        "length_mm": analysis.overall_length_mm,
        "diameter_mm": analysis.overall_diameter_mm,
        "width_mm": analysis.overall_width_mm,
        "height_mm": analysis.overall_height_mm,
        "sheet_thickness_mm": analysis.sheet_thickness_mm,
    }

    spec: dict[str, Any] = {
        "drawing_kind": drawing_kind,
        "part_class": part_class,
        "part_name": analysis.part_name,
        "designation": analysis.designation,
        "material": analysis.material,
        "mass_kg": analysis.mass_kg,
        "scale": analysis.scale,
        "overall_dimensions_mm": {k: v for k, v in overall_dims.items() if v is not None},
    }

    model_3d_ready = False
    if drawing_kind in ("assembly", "weldment"):
        spec["assembly"] = {
            "bom_items": [item.model_dump() for item in (analysis.bom_items or [])],
            "weld_joints": list(analysis.weld_joints or []),
        }
        model_3d_ready = bool(analysis.bom_items)
    elif part_class == "rotational" and drawing_kind != "sheet_metal":
        outer: list[dict[str, Any]] = []
        bore: list[dict[str, Any]] = []
        bolt_holes: list[dict[str, Any]] = []
        ordered = sorted(
            enumerate(surfaces),
            key=lambda pair: (
                pair[1].axial_z_mm if pair[1].axial_z_mm is not None else float(pair[0]) * 1000.0
            ),
        )
        for _idx, s in ordered:
            stype = (s.surface_type or "").lower()
            if stype in ("external_cylinder", "thread_external") and s.diameter_mm:
                sec: dict[str, Any] = {
                    "diameter_mm": float(s.diameter_mm),
                    "length_mm": float(s.length_mm or s.depth_mm or 10.0),
                }
                if s.axial_z_mm is not None:
                    sec["axial_z_mm"] = float(s.axial_z_mm)
                if s.end_diameter_mm and abs(s.end_diameter_mm - s.diameter_mm) > 0.05:
                    sec["taper"] = {
                        "kind": "end_diameter",
                        "end_diameter_mm": float(s.end_diameter_mm),
                    }
                if s.thread_spec or stype == "thread_external":
                    sec["thread"] = {
                        "designation": s.thread_spec or f"M{s.diameter_mm:g}",
                        "nominal_diameter_mm": float(s.diameter_mm),
                        "internal": False,
                    }
                if s.chamfer_mm:
                    sec["chamfer_mm"] = float(s.chamfer_mm)
                if s.tolerance:
                    sec["tolerance"] = s.tolerance
                if s.roughness_ra is not None:
                    sec["roughness_ra"] = float(s.roughness_ra)
                outer.append(sec)
            elif (
                stype in ("internal_cylinder", "thread_internal", "through_hole", "blind_hole")
                and s.diameter_mm
                and not s.pcd_mm
            ):
                bsec: dict[str, Any] = {
                    "diameter_mm": float(s.diameter_mm),
                    "length_mm": float(
                        s.depth_mm or s.length_mm or analysis.overall_length_mm or 10.0
                    ),
                }
                if s.through is not None:
                    bsec["through"] = bool(s.through)
                if s.thread_spec or stype == "thread_internal":
                    bsec["thread"] = {
                        "designation": s.thread_spec or f"M{s.diameter_mm:g}",
                        "nominal_diameter_mm": float(s.diameter_mm),
                        "internal": True,
                    }
                if s.tolerance:
                    bsec["tolerance"] = s.tolerance
                bore.append(bsec)
            elif s.pcd_mm and s.diameter_mm:
                qty = max(1, int(s.quantity or 1))
                radius = float(s.pcd_mm) / 2.0
                start_deg = float(s.angle_deg or 0.0)
                for k in range(qty):
                    ang = math.radians(start_deg + (360.0 * k / qty))
                    bolt_holes.append(
                        {
                            "center_x_mm": round(radius * math.cos(ang), 3),
                            "center_y_mm": round(radius * math.sin(ang), 3),
                            "diameter_mm": float(s.diameter_mm),
                            "depth_mm": float(s.depth_mm) if s.depth_mm else None,
                            "through": s.through
                            if s.through is not None
                            else (stype == "through_hole"),
                            "pcd_mm": float(s.pcd_mm),
                        }
                    )

        if not outer and analysis.overall_diameter_mm and analysis.overall_length_mm:
            outer.append(
                {
                    "diameter_mm": float(analysis.overall_diameter_mm),
                    "length_mm": float(analysis.overall_length_mm),
                }
            )
        spec["main_view"] = {
            "outer": outer,
            "bore": bore,
            **({"bolt_circle_holes": bolt_holes} if bolt_holes else {}),
        }
        model_3d_ready = bool(outer)
    else:
        holes: list[dict[str, Any]] = []
        pockets: list[dict[str, Any]] = []
        for s in surfaces:
            stype = (s.surface_type or "").lower()
            if stype in ("hole", "through_hole", "blind_hole", "thread_internal") and s.diameter_mm:
                if s.pcd_mm and (s.quantity or 1) > 1:
                    qty = max(1, int(s.quantity))
                    rad = float(s.pcd_mm) / 2.0
                    start_deg = float(s.angle_deg or 0.0)
                    for k in range(qty):
                        ang = math.radians(start_deg + (360.0 * k / qty))
                        holes.append(
                            {
                                "center_x_mm": round(rad * math.cos(ang), 3),
                                "center_y_mm": round(rad * math.sin(ang), 3),
                                "diameter_mm": float(s.diameter_mm),
                                "depth_mm": float(s.depth_mm) if s.depth_mm else None,
                                "thread_spec": s.thread_spec,
                                "through": s.through
                                if s.through is not None
                                else (stype == "through_hole"),
                            }
                        )
                else:
                    holes.append(
                        {
                            "center_x_mm": float(s.center_x_mm or 0.0),
                            "center_y_mm": float(s.center_y_mm or 0.0),
                            "diameter_mm": float(s.diameter_mm),
                            "depth_mm": float(s.depth_mm) if s.depth_mm else None,
                            "quantity": int(s.quantity or 1),
                            "thread_spec": s.thread_spec,
                            "through": s.through
                            if s.through is not None
                            else (stype == "through_hole"),
                        }
                    )
            elif stype in ("pocket", "slot", "groove"):
                pockets.append(
                    {
                        "name": s.name,
                        "kind": stype,
                        "width_mm": float(s.width_mm) if s.width_mm else None,
                        "length_mm": float(s.length_mm) if s.length_mm else None,
                        "depth_mm": float(s.depth_mm) if s.depth_mm else None,
                        "center_x_mm": float(s.center_x_mm) if s.center_x_mm is not None else None,
                        "center_y_mm": float(s.center_y_mm) if s.center_y_mm is not None else None,
                    }
                )
        thickness = analysis.sheet_thickness_mm or analysis.overall_height_mm
        body_type = (
            "sheet_metal"
            if (drawing_kind == "sheet_metal" or part_class == "sheet")
            else "prismatic"
        )
        spec["body"] = {
            "type": body_type,
            "length_mm": analysis.overall_length_mm,
            "width_mm": analysis.overall_width_mm,
            "thickness_mm": thickness,
            "holes": holes,
            "pockets": pockets,
            **(
                {
                    "bends": {
                        "count": analysis.bend_count,
                        "radius_mm": analysis.bend_radius_mm,
                    }
                }
                if (analysis.bend_count or analysis.bend_radius_mm)
                else {}
            ),
        }
        model_3d_ready = bool(
            analysis.overall_length_mm and (analysis.overall_width_mm or thickness)
        )

    spec["manufacturing_process_inputs"] = {
        "blank_type": analysis.blank_type or analysis.blank_recommendation,
        "heat_treatment": analysis.heat_treatment,
        "hardness_hrc": analysis.hardness_hrc,
        "coating": analysis.coating,
        "general_tolerance_class": analysis.general_tolerance_class,
        "general_roughness_ra": analysis.general_roughness_ra,
        "datum_bases": list(analysis.datum_bases or []),
        "requires_thermal_op": bool(analysis.heat_treatment or analysis.hardness_hrc),
        "requires_coating_op": bool(analysis.coating),
        "requires_welding_op": bool(analysis.weld_joints or drawing_kind == "weldment"),
        "requires_assembly_op": bool(analysis.bom_items or drawing_kind == "assembly"),
        "requires_sheet_bending_op": bool(analysis.bend_count and analysis.bend_count > 0),
    }
    spec["model_3d_ready"] = model_3d_ready
    spec["tech_process_ready"] = bool(
        analysis.material and (surfaces or analysis.bom_items or analysis.overall_length_mm)
    )
    return spec


def _extract_json_block(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _pdf_to_png_pages(pdf_bytes: bytes, max_pages: int = 2) -> list[bytes]:
    try:
        import fitz  # type: ignore[import-untyped]
    except ImportError:
        return []
    out: list[bytes] = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        matrix = fitz.Matrix(200 / 72, 200 / 72)
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            out.append(pix.tobytes("png"))
        doc.close()
    except Exception:  # noqa: BLE001
        return []
    return out


def _prepare_oriented_sheet_and_stamp(
    raw_image_bytes: bytes,
    *,
    max_sheet_edge: int = 2560,
) -> tuple[bytes, bytes | None, str]:
    """Auto-orient a drawing page and produce (upright_sheet_bytes, zoomed_stamp_bytes, rotation_label)."""
    from PIL import Image

    from app.ai.drawing_preprocessor import (
        crop_gost_title_block_and_notes,
        normalize_gost_sheet_orientation,
    )

    try:
        img = Image.open(io.BytesIO(raw_image_bytes))
        if img.mode == "RGBA":
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        img, rotation = normalize_gost_sheet_orientation(img)
        stamp_bytes = crop_gost_title_block_and_notes(img, min_long_edge=1800)

        w, h = img.size
        long_edge = max(w, h)
        if long_edge > max_sheet_edge:
            ratio = max_sheet_edge / long_edge
            resample = Image.LANCZOS if hasattr(Image, "LANCZOS") else Image.ANTIALIAS
            img = img.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), resample)

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), stamp_bytes, rotation
    except Exception:  # noqa: BLE001
        return raw_image_bytes, None, "0"


def _parse_user_hint_overrides(user_hint: str | None) -> dict[str, Any]:
    """Extract explicit material / blank_type / batch_size hints if the user answered in text."""
    out: dict[str, Any] = {}
    if not user_hint or not user_hint.strip():
        return out
    text = user_hint.strip()
    mat_m = re.search(
        r"(?:материал|сталь|чугун|сплав)\s*[:=—-]?\s*([А-ЯA-Z0-9][^\n,;]{1,60})",
        text,
        re.I,
    )
    if mat_m:
        candidate = mat_m.group(1).strip()
        if not _UNCERTAIN_MATERIAL_RE.search(candidate):
            out["material"] = candidate
    batch_m = re.search(r"(?:парти[яию]|тираж|batch)\s*[:=—-]?\s*(\d{1,6})", text, re.I)
    if batch_m:
        out["batch_size"] = int(batch_m.group(1))
    if re.search(r"отливк|лить[ёе]", text, re.I):
        out["blank_type"] = "отливка"
    elif re.search(r"поковк", text, re.I):
        out["blank_type"] = "поковка"
    elif re.search(r"штамповк", text, re.I):
        out["blank_type"] = "штамповка"
    elif re.search(r"прокат|пруток|круг|плит", text, re.I):
        out["blank_type"] = "прокат"
    return out


async def read_drawing_with_vlm(
    file_bytes: bytes,
    *,
    mime_type: str | None = None,
    file_name: str | None = None,
    user_hint: str | None = None,
) -> tuple[DrawingVisionAnalysis, str]:
    """Two-pass orientation-aware VLM drawing reader (compatible with single-image VLMs).

    Pass 1: High-res zoomed GOST 2.104 title block + technical requirements.
    Pass 2: Upright full drawing sheet for views, sections, dimensions, threads, roughness.
    """
    from app.ai.router import ai_router
    from app.ai.schemas import AIRequest, AITask

    is_pdf = (mime_type or "").lower().endswith("pdf") or (file_name or "").lower().endswith(".pdf")
    raw_pages = _pdf_to_png_pages(file_bytes, max_pages=2) if is_pdf else [file_bytes]
    if not raw_pages:
        return (
            DrawingVisionAnalysis(
                part_name=file_name or "Деталь по чертежу",
                material=None,
                material_confidence="missing",
                confidence="low",
                unreadable_or_missing=["material", "surfaces"],
                notes="Не удалось растеризовать PDF для визуального анализа.",
            ),
            "none",
        )

    sheet_bytes, stamp_bytes, rotation = _prepare_oriented_sheet_and_stamp(raw_pages[0])

    # ── Pass 1: Dedicated GOST 2.104 Title Block & Technical Requirements ──
    tb = DrawingTitleBlockPass()
    model = "vlm"
    if stamp_bytes:
        try:
            tb_resp = await ai_router.run(
                AIRequest(
                    task=AITask.DRAWING_ANALYSIS_VLM,
                    prompt=_TITLE_BLOCK_ZOOM_PROMPT,
                    images=[base64.b64encode(stamp_bytes).decode("ascii")],
                    response_schema=DrawingTitleBlockPass,
                    thinking=False,
                    temperature=0.0,
                    max_output_tokens=1536,
                )
            )
            model = str(getattr(tb_resp, "model", None) or model)
            if isinstance(getattr(tb_resp, "data", None), DrawingTitleBlockPass):
                tb = tb_resp.data
            elif isinstance(getattr(tb_resp, "data", None), dict) and tb_resp.data:
                tb = DrawingTitleBlockPass.model_validate(tb_resp.data)
            else:
                parsed_tb = _extract_json_block(getattr(tb_resp, "text", "") or "")
                if parsed_tb:
                    tb = DrawingTitleBlockPass.model_validate(parsed_tb)
        except Exception:  # noqa: BLE001
            pass

    tb_mat, tb_mat_conf, tb_desig = clean_extracted_material(
        tb.material, raw_designation=tb.designation
    )
    tb.material = tb_mat
    tb.material_confidence = tb_mat_conf if tb_mat else "missing"
    tb.designation = tb_desig

    # ── Pass 2: Full Upright Sheet Geometry, Surfaces, Threads & Tolerances ──
    prompt = _DRAWING_VLM_PROMPT
    stamp_context_parts: list[str] = []
    if tb.part_name:
        stamp_context_parts.append(f"Наименование из штампа: {tb.part_name}")
    if tb.designation:
        stamp_context_parts.append(f"Обозначение из штампа: {tb.designation}")
    if tb.material:
        stamp_context_parts.append(
            f"Материал из штампа (подтверждён крупным кропом): {tb.material}"
        )
    if tb.mass_kg is not None:
        stamp_context_parts.append(f"Масса: {tb.mass_kg} кг")
    if tb.scale:
        stamp_context_parts.append(f"Масштаб: {tb.scale}")
    if tb.technical_requirements:
        stamp_context_parts.append(
            f"Технические требования: {'; '.join(tb.technical_requirements)}"
        )
    if stamp_context_parts:
        prompt += (
            "\n\nДанные, предварительно считанные с увеличенного кропа основной надписи:\n- "
            + "\n- ".join(stamp_context_parts)
        )
    if user_hint and user_hint.strip():
        prompt += f"\n\nДополнительный контекст от пользователя: {user_hint.strip()[:500]}"

    resp = await ai_router.run(
        AIRequest(
            task=AITask.DRAWING_ANALYSIS_VLM,
            prompt=prompt,
            images=[base64.b64encode(sheet_bytes).decode("ascii")],
            response_schema=DrawingVisionAnalysis,
            thinking=False,
            temperature=0.1,
            max_output_tokens=6144,
        )
    )
    model = str(getattr(resp, "model", None) or model)

    analysis: DrawingVisionAnalysis | None = None
    if isinstance(getattr(resp, "data", None), DrawingVisionAnalysis):
        analysis = resp.data
    elif isinstance(getattr(resp, "data", None), dict) and resp.data:
        try:
            analysis = DrawingVisionAnalysis.model_validate(resp.data)
        except Exception:  # noqa: BLE001
            analysis = None

    if analysis is None:
        raw_text = (getattr(resp, "text", "") or "").strip()
        data = _extract_json_block(raw_text)
        if not data:
            analysis = DrawingVisionAnalysis(
                part_name=tb.part_name or file_name or "Деталь по чертежу",
                designation=tb.designation,
                material=tb.material,
                material_confidence=tb.material_confidence,
                mass_kg=tb.mass_kg,
                scale=tb.scale,
                technical_requirements=tb.technical_requirements,
                confidence="low",
                orientation_applied=rotation,
                unreadable_or_missing=["surfaces"] + ([] if tb.material else ["material"]),
                notes=f"VLM вернула неструктурированный ответ: {raw_text[:400]}",
            )
            return analysis, model

        raw_surfaces = data.get("surfaces")
        clean_surfaces: list[dict[str, Any]] = []
        if isinstance(raw_surfaces, list):
            for item in raw_surfaces:
                if not isinstance(item, dict):
                    continue
                try:
                    clean_surfaces.append(ExtractedSurface.model_validate(item).model_dump())
                except Exception:  # noqa: BLE001
                    continue
        data["surfaces"] = clean_surfaces
        if not isinstance(data.get("technical_requirements"), list):
            data["technical_requirements"] = []
        else:
            data["technical_requirements"] = [str(x) for x in data["technical_requirements"] if x]
        try:
            analysis = DrawingVisionAnalysis.model_validate(data)
        except Exception:  # noqa: BLE001
            analysis = DrawingVisionAnalysis(
                part_name=str(
                    data.get("part_name") or tb.part_name or file_name or "Деталь по чертежу"
                ),
                designation=data.get("designation") or tb.designation,
                material=data.get("material") or tb.material,
                surfaces=[ExtractedSurface(**s) for s in clean_surfaces],
                confidence="low",
                notes=str(data.get("notes") or ""),
            )

    # ── Merge verified Pass-1 title block facts + sanitize material ──
    sheet_mat, sheet_mat_conf, sheet_desig = clean_extracted_material(
        analysis.material, raw_designation=analysis.designation
    )
    if tb.material:
        # High-res title-block zoom takes precedence for material
        analysis.material = tb.material
        analysis.material_confidence = tb.material_confidence
    else:
        analysis.material = sheet_mat
        analysis.material_confidence = sheet_mat_conf

    if tb.part_name and (not analysis.part_name or analysis.part_name == "Деталь по чертежу"):
        analysis.part_name = tb.part_name
    if tb.designation:
        analysis.designation = tb.designation
    else:
        analysis.designation = sheet_desig
    if analysis.mass_kg is None and tb.mass_kg is not None:
        analysis.mass_kg = tb.mass_kg
    if not analysis.scale and tb.scale:
        analysis.scale = tb.scale
    if analysis.hardness_hrc is None and tb.hardness_hrc is not None:
        analysis.hardness_hrc = tb.hardness_hrc
    if analysis.general_roughness_ra is None and tb.general_roughness_ra is not None:
        analysis.general_roughness_ra = tb.general_roughness_ra
    if tb.technical_requirements:
        existing_tt = {t.strip().lower() for t in analysis.technical_requirements}
        for note in tb.technical_requirements:
            if note.strip() and note.strip().lower() not in existing_tt:
                analysis.technical_requirements.append(note.strip())

    # Apply any explicit user_hint overrides for missing fields
    hint_ov = _parse_user_hint_overrides(user_hint)
    if not analysis.material and hint_ov.get("material"):
        analysis.material = hint_ov["material"]
        analysis.material_confidence = "high"
    if not analysis.blank_type and hint_ov.get("blank_type"):
        analysis.blank_type = hint_ov["blank_type"]

    # Normalize missing/unreadable list
    missing_set = set(analysis.unreadable_or_missing or [])
    if not analysis.material:
        missing_set.add("material")
        analysis.material_confidence = "missing"
    else:
        missing_set.discard("material")
    if not analysis.surfaces:
        missing_set.add("surfaces")
    analysis.unreadable_or_missing = sorted(missing_set)
    analysis.orientation_applied = rotation

    return analysis, model


def build_clarification_assessment(
    analysis: DrawingVisionAnalysis,
    iso: IsoMaterialProfile,
    *,
    batch_size: int | None = None,
    blank_type_override: str | None = None,
) -> dict[str, Any]:
    """Build interactive clarification diagnostics for Sveta (`clarify` tool).

    Critical missing data (like unreadable/absent material or empty surface extraction)
    sets ``needs_clarification=True`` so Sveta stops and asks the user instead of
    silently inventing "Сталь 45" and picking the wrong machines/blank.
    """
    missing_fields: list[str] = []
    optional_clarifications: list[str] = []
    clarification_questions: list[dict[str, Any]] = []

    if not analysis.material or analysis.material_confidence in {"missing", "low"}:
        missing_fields.append("material")
    if not analysis.surfaces:
        missing_fields.append("surfaces")

    effective_blank = (blank_type_override or analysis.blank_type or "").strip().lower()
    if not effective_blank:
        optional_clarifications.append("blank_type")
    if batch_size is None:
        optional_clarifications.append("batch_size")

    # Summary of what WAS read cleanly so the question feels smart & grounded
    recognized_bits: list[str] = []
    if analysis.part_name:
        recognized_bits.append(f"деталь «{analysis.part_name}»")
    if analysis.designation:
        recognized_bits.append(f"обозначение {analysis.designation}")
    if analysis.mass_kg is not None:
        recognized_bits.append(f"масса {analysis.mass_kg:g} кг")
    if analysis.surfaces:
        recognized_bits.append(f"распознано {len(analysis.surfaces)} поверхностей")
    recognized_prefix = (
        f"С чертежа считано: {', '.join(recognized_bits)}. " if recognized_bits else ""
    )

    if "material" in missing_fields:
        clarification_questions.append(
            {
                "field": "material",
                "question": (
                    f"{recognized_prefix}Не удалось достоверно прочитать марку материала в штампе чертежа — "
                    "от материала зависят выбор заготовки (отливка/прокат), станки и режимы резания. "
                    "Укажите, пожалуйста, материал детали (и при желании вид заготовки и размер партии):"
                ),
                "options": [
                    {
                        "label": "Серый чугун СЧ20 / СЧ18-36 ГОСТ 1412 (отливка)",
                        "value": "Материал: СЧ20 ГОСТ 1412, заготовка: отливка",
                    },
                    {
                        "label": "Сталь 45 ГОСТ 1050 (прокат / поковка)",
                        "value": "Материал: Сталь 45 ГОСТ 1050, заготовка: прокат",
                    },
                    {
                        "label": "Сталь 40Х ГОСТ 4543 (легированная)",
                        "value": "Материал: Сталь 40Х ГОСТ 4543, заготовка: прокат",
                    },
                    {
                        "label": "Нержавеющая сталь 12Х18Н10Т / AISI 304",
                        "value": "Материал: 12Х18Н10Т, заготовка: прокат",
                    },
                    {
                        "label": "Алюминиевый сплав Д16Т / АК7ч",
                        "value": "Материал: Д16Т, заготовка: прокат",
                    },
                ],
                "recommended": False,
            }
        )
    elif "surfaces" in missing_fields:
        clarification_questions.append(
            {
                "field": "surfaces",
                "question": (
                    f"{recognized_prefix}Чертёж низкого качества или без читаемых размеров поверхностей. "
                    "Загрузите более чёткий скан/PDF или перечислите основные обрабатываемые размеры и допуски:"
                ),
                "options": [],
                "recommended": False,
            }
        )

    needs_clarification = len(missing_fields) > 0
    equipment_selection_status = (
        "provisional_missing_material" if "material" in missing_fields else "matched"
    )

    # Smart default blank recommendation when material IS known
    inferred_blank = effective_blank
    if not inferred_blank and analysis.material:
        if iso.group == "K":
            inferred_blank = "отливка"
        elif (analysis.part_class or "").lower() == "sheet":
            inferred_blank = "лист"
        else:
            inferred_blank = "прокат"

    return {
        "needs_clarification": needs_clarification,
        "missing_fields": missing_fields,
        "optional_clarifications": optional_clarifications,
        "clarification_questions": clarification_questions,
        "equipment_selection_status": equipment_selection_status,
        "inferred_blank_type": inferred_blank or None,
    }


def _estimate_rpm(vc_range: str, diameter_mm: float | None) -> str:
    if not diameter_mm or diameter_mm <= 0:
        return "по диаметру"
    nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", vc_range or "")]
    if not nums:
        return "по каталогу"
    vc_mid = (nums[0] + nums[1]) / 2 if len(nums) >= 2 else nums[0]
    rpm = int(round((1000.0 * vc_mid) / (math.pi * diameter_mm)))
    rpm = max(80, min(rpm, 18000))
    return f"~{rpm} об/мин"


def _recommend_equipment_and_fixtures(
    analysis: DrawingVisionAnalysis,
    iso: IsoMaterialProfile,
    db_resources: list[Any],
    *,
    blank_type: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Build ГОСТ 3.1118 Route Card (МК), matched against enterprise machine passports."""
    from app.domain.equipment import WorkpieceMatchRequest, match_machine_for_workpiece

    pclass = (analysis.part_class or "rotational").lower()
    surfaces = analysis.surfaces
    has_turning = pclass == "rotational" or any(
        s.surface_type in {"external_cylinder", "internal_cylinder", "groove", "thread_external"}
        for s in surfaces
    )
    has_milling = pclass == "prismatic" or any(
        s.surface_type in {"plane", "pocket", "slot"} for s in surfaces
    )
    has_holes = any(
        s.surface_type in {"hole", "blind_hole", "through_hole", "thread_internal"}
        for s in surfaces
    )
    has_grinding = any(s.roughness_ra is not None and s.roughness_ra <= 0.8 for s in surfaces)
    has_heat_treat = (analysis.hardness_hrc is not None and analysis.hardness_hrc >= 35) or any(
        re.search(r"закал|термо|hrc|цемент|азотир", t, re.I)
        for t in analysis.technical_requirements
    )
    has_threads = any(
        s.surface_type in {"thread_internal", "thread_external"} or s.thread_spec for s in surfaces
    )
    has_tight_tol = any(
        s.tolerance and re.search(r"[hH][5-7]|IT[5-7]|±0[.,]0[0-3]", s.tolerance) for s in surfaces
    )

    is_casting = (blank_type or analysis.blank_type or "").lower() in {
        "отливка",
        "casting",
        "литьё",
        "литье",
    } or iso.group == "K"

    machines = [
        r
        for r in db_resources
        if (
            getattr(r, "resource_type", None)
            or (r.get("resource_type") if isinstance(r, dict) else "")
        )
        == "machine"
    ]
    fixtures_db = [
        r
        for r in db_resources
        if (
            getattr(r, "resource_type", None)
            or (r.get("resource_type") if isinstance(r, dict) else "")
        )
        == "fixture"
    ]
    kips_db = [
        r
        for r in db_resources
        if (
            getattr(r, "resource_type", None)
            or (r.get("resource_type") if isinstance(r, dict) else "")
        )
        == "measuring_tool"
    ]

    def _pick_db_machine(
        op_type: str,
        keywords: tuple[str, ...],
        fallback: str,
    ) -> tuple[str, str | None]:
        # 1. Rank real ORM ManufacturingResource objects via passport matching
        orm_machines = [m for m in machines if not isinstance(m, dict)]
        if orm_machines:
            req = WorkpieceMatchRequest(
                operation_type=op_type,
                max_d_mm=analysis.overall_diameter_mm or analysis.overall_width_mm,
                max_l_mm=analysis.overall_length_mm or analysis.overall_height_mm,
                width_mm=analysis.overall_width_mm,
            )
            ranked = [match_machine_for_workpiece(m, req) for m in orm_machines]
            compat = [x for x in ranked if x.get("compatible")]
            if compat:
                compat.sort(key=lambda x: (-x["score"], x["hourly_rate_rub"]))
                best = compat[0]
                rid = best.get("id") or best.get("resource_id")
                return f"{best['name']} (в парке предприятия)", str(rid) if rid else None
        # 2. Keyword fallback on dict or ORM resources
        for res in machines or db_resources:
            name = str(
                getattr(res, "name", None)
                or (res.get("name") if isinstance(res, dict) else "")
                or ""
            )
            rid = str(
                getattr(res, "id", None) or (res.get("id") if isinstance(res, dict) else "") or ""
            )
            if any(k in name.lower() for k in keywords):
                return f"{name} (в парке предприятия)", rid or None
        return fallback, None

    def _pick_db_aux(pool: list[Any], keywords: tuple[str, ...]) -> str | None:
        for res in pool:
            name = str(
                getattr(res, "name", None)
                or (res.get("name") if isinstance(res, dict) else "")
                or ""
            ).lower()
            if any(k in name for k in keywords):
                rid = getattr(res, "id", None) or (res.get("id") if isinstance(res, dict) else None)
                return str(rid) if rid else None
        return None

    route_card: list[dict[str, Any]] = []
    op_no = 5

    def _add_op(
        name: str,
        op_type: str,
        gost_code: str,
        shop: str,
        equipment: str,
        machine_id: str | None,
        fixtures: str,
        fixture_id: str | None,
        measuring: str,
        measuring_id: str | None,
        content: str,
    ) -> None:
        nonlocal op_no
        route_card.append(
            {
                "op_number": f"{op_no:03d}",
                "operation": name,
                "operation_type": op_type,
                "gost_operation_code": gost_code,
                "shop": shop,
                "equipment": equipment,
                "machine_resource_id": machine_id,
                "fixtures": fixtures,
                "fixture_resource_id": fixture_id,
                "measuring_tools": measuring,
                "measuring_resource_id": measuring_id,
                "content": content,
            }
        )
        op_no += 5

    # 005 Заготовительная
    mat_label = analysis.material or "уточнить марку"
    if is_casting:
        mass_part = f", масса детали {analysis.mass_kg:g} кг" if analysis.mass_kg else ""
        blank_desc = (
            analysis.blank_recommendation
            if analysis.blank_recommendation and "отливк" in analysis.blank_recommendation.lower()
            else f"Отливка по ГОСТ 26645 ({mat_label}{mass_part}, припуск на мехобработку 3–4 мм)"
        )
        _add_op(
            "Заготовительная (входной контроль отливки)",
            "blank_preparation",
            "0210",
            "Заготовительный участок",
            "Плита разметочная, стол входного контроля / дробемётная очистка",
            None,
            "Призмы разметочные, домкраты винтовые",
            None,
            "Штангенциркуль ШЦ-II-250, штангенрейсмас, шаблон контроля припусков",
            _pick_db_aux(kips_db, ("штангенциркуль",)),
            f"Входной контроль заготовки: {blank_desc}. Проверка отсутствия раковин и трещин, обрубка литников, контроль припусков.",
        )
    else:
        blank_desc = analysis.blank_recommendation or (
            f"Пруток/круг Ø{int((analysis.overall_diameter_mm or 50) + 5)} мм, "
            f"L={int((analysis.overall_length_mm or 100) + 6)} мм ({mat_label})"
            if pclass == "rotational"
            else f"Плита/прокат с припуском 3–5 мм на сторону ({mat_label})"
        )
        eq, eq_id = _pick_db_machine(
            "blank_preparation",
            ("ленточнопил", "пила", "отрез"),
            "Ленточнопильный станок (типа Bomar / Pilous / 8Г531)",
        )
        _add_op(
            "Заготовительная",
            "blank_preparation",
            "0210",
            "Заготовительный участок",
            eq,
            eq_id,
            "Тиски ленточнопильного станка, упор мерный",
            None,
            "Рулетка измерительная 2 м, штангенциркуль ШЦ-II-250",
            _pick_db_aux(kips_db, ("штангенциркуль",)),
            f"Отрезать заготовку: {blank_desc}. Зачистить торцы.",
        )

    # Токарная ЧПУ
    if has_turning:
        long_shaft = (
            analysis.overall_length_mm
            and analysis.overall_diameter_mm
            and analysis.overall_length_mm / max(analysis.overall_diameter_mm, 1.0) >= 4
        )
        fix = (
            "Специальные мягкие/кулачковые тиски или 4-кулачковый патрон для отливки"
            if is_casting
            else (
                "3-кулачковый патрон + вращающийся задний центр + люнет"
                if long_shaft
                else "3-кулачковый самоцентрирующий патрон (VDI30/VDI40), мягкие кулачки на 2-й установ"
            )
        )
        meas = "Штангенциркуль ШЦ-I-150 (0.05), микрометр МК 0-100 (0.01)"
        if has_tight_tol:
            meas += ", нутромер индикаторный НИ, калибр-пробка/скоба"
        if has_threads:
            meas += ", резьбовой калибр-кольцо/пробка"
        eq, eq_id = _pick_db_machine(
            "turning",
            ("токар", "lathe", "16а20", "haas st", "dmg"),
            "Токарный обрабатывающий центр с ЧПУ (типа Haas ST-20Y / DMG CLX 350 / 16А20Ф3)",
        )
        _add_op(
            "Токарная с ЧПУ",
            "turning",
            "4110",
            "Механический цех (ЧПУ)",
            eq,
            eq_id,
            fix,
            _pick_db_aux(fixtures_db, ("патрон", "цанг", "люнет")),
            meas,
            _pick_db_aux(kips_db, ("микрометр", "штангенциркуль", "нутромер")),
            "Подрезка торцов, черновое и чистовое точение/растачивание соосных цилиндрических поверхностей, канавок, фасок, нарезание наружных и внутренних резьб.",
        )

    # Фрезерная / Сверлильно-расточная ЧПУ
    if has_milling or (has_holes and not has_turning) or (is_casting and has_holes):
        eq, eq_id = _pick_db_machine(
            "milling",
            ("фрезер", "обрабатывающий центр", "haas vf", "dmg cmx", "mill"),
            "Вертикально-фрезерный ОЦ с ЧПУ 3/4 оси (типа Haas VF-2 / DMG CMX 600V)",
        )
        _add_op(
            "Фрезерная с ЧПУ",
            "milling",
            "4130",
            "Механический цех (ЧПУ)",
            eq,
            eq_id,
            "Тиски станочные прецизионные / приспособление УСП с прихватами; оправки BT40/HSK-A63, цанговый патрон ER32",
            _pick_db_aux(fixtures_db, ("тиски", "усп", "прижим", "делительн")),
            "Штангенциркуль ШЦ-I-150, глубиномер, нутромер, индикатор ИРБ",
            _pick_db_aux(kips_db, ("штангенциркуль", "нутромер", "глубиномер")),
            "Фрезерование базовых плоскостей, приливов, ушков и пазов; сверление, зенкерование, растачивание внеосевых отверстий и нарезание резьб.",
        )

    # Сверлильно-расточная (если токарная без фрезерной, но есть отверстия)
    if has_turning and has_holes and not has_milling and not is_casting:
        eq, eq_id = _pick_db_machine(
            "drilling",
            ("сверл", "расточ", "2н135", "фрезер"),
            "Вертикально-сверлильный / координатно-расточной станок или ОЦ с ЧПУ",
        )
        _add_op(
            "Сверлильно-расточная",
            "drilling",
            "4140",
            "Механический цех",
            eq,
            eq_id,
            "Кондуктор / делительная головка УДГ-250 / призма с прихватами",
            _pick_db_aux(fixtures_db, ("тиски", "призм", "кондуктор")),
            "Нутромер, калибр-пробка H7, резьбомер",
            _pick_db_aux(kips_db, ("нутромер", "калибр", "штангенциркуль")),
            "Сверление, зенкерование, развёртывание отверстий и нарезание резьб.",
        )

    # Термическая обработка
    if has_heat_treat:
        eq, eq_id = _pick_db_machine(
            "heat_treatment",
            ("печь", "терм", "твч"),
            "Камерная электропечь / установка ТВЧ + закалочный бак",
        )
        _add_op(
            "Термическая",
            "heat_treatment",
            "0500",
            "Термический участок",
            eq,
            eq_id,
            "Приспособление для подвески/укладки в печь",
            None,
            "Твердомер Роквелла (HRC)",
            None,
            f"Термообработка до заданной твёрдости ({analysis.hardness_hrc or 'по ТТ чертежа'} HRC) и отпуск.",
        )

    # Шлифовальная
    if has_grinding:
        eq, eq_id = _pick_db_machine(
            "grinding",
            ("шлиф", "3у131", "3л722"),
            "Круглошлифовальный станок (типа 3У131 / Studer)"
            if pclass == "rotational"
            else "Плоскошлифовальный станок (типа 3Л722 / Okamoto)",
        )
        _add_op(
            "Шлифовальная",
            "grinding",
            "4150",
            "Шлифовальный участок",
            eq,
            eq_id,
            "Центры упорные + хомутик поводковый"
            if pclass == "rotational"
            else "Магнитная плита плоскошлифовального станка",
            _pick_db_aux(fixtures_db, ("центр", "магнит", "призм")),
            "Микрометр МК (0.001/0.01), профилометр Ra, скоба рычажная",
            _pick_db_aux(kips_db, ("микрометр", "профилометр")),
            "Чистовое шлифование точных поверхностей с Ra ≤ 0.8 мкм и прецизионными допусками.",
        )

    # Слесарная
    _add_op(
        "Слесарная",
        "benchwork",
        "5010",
        "Слесарный участок",
        "Верстак слесарный, пневмошлифмашинка",
        None,
        "Тиски слесарные с медными губками",
        None,
        "Лупа 4×, визуальный контроль",
        None,
        "Снятие заусенцев, притупление острых кромок 0.5×45°, прогонка резьб, промывка, консервация.",
    )

    # Контроль ОТК
    otk_meas = "Штангенциркуль, микрометр, калибры, резьбовые пробки/кольца"
    if any(s.roughness_ra is not None and s.roughness_ra <= 1.6 for s in surfaces):
        otk_meas += ", профилометр Ra"
    _add_op(
        "Контрольная (ОТК)",
        "quality_control",
        "0900",
        "ОТК",
        "Поверочная плита / КИМ (при жёстких GD&T)",
        _pick_db_machine("quality_control", ("ким", "отк", "плита повероч"), "")[1],
        "Призмы поверочные, стойка магнитная с индикатором ИЧ-10",
        None,
        otk_meas,
        _pick_db_aux(kips_db, ("штангенциркуль", "микрометр", "индикатор")),
        "Окончательный контроль размеров, резьб, допусков формы/расположения и шероховатости по чертежу.",
    )

    fixtures_summary = [
        {
            "category": "Станочная оснастка",
            "items": [
                op["fixtures"]
                for op in route_card
                if op["op_number"] in {"010", "015", "020", "025"}
            ],
        },
        {
            "category": "Контрольно-измерительный инструмент (КИП)",
            "items": list(dict.fromkeys(op["measuring_tools"] for op in route_card)),
        },
    ]
    advisories: list[str] = []
    if not analysis.material:
        advisories.append(
            "Материал детали не считан со штампа — требуется уточнение у пользователя через clarify перед окончательным подбором оборудования, заготовки и режимов резания."
        )
    if not machines:
        advisories.append(
            "В базе предприятия (manufacturing_resources) пока нет внесённых станков — указаны типовые модели оборудования для подбора."
        )
    return route_card, fixtures_summary, advisories


def build_drawing_process_reports(
    analysis: DrawingVisionAnalysis,
    iso: IsoMaterialProfile,
    route_card: list[dict[str, Any]],
    operation_card: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build ready-to-publish workspace.general tables for MK and OK."""
    mk_report = {
        "title": f"Маршрутная карта (МК): {analysis.part_name}"
        + (f" ({analysis.designation})" if analysis.designation else ""),
        "columns": [
            {"key": "op_number", "label": "№ оп.", "type": "text"},
            {"key": "operation", "label": "Операция", "type": "text"},
            {"key": "equipment", "label": "Оборудование", "type": "text"},
            {"key": "fixtures", "label": "Оснастка", "type": "text"},
            {"key": "measuring_tools", "label": "КИП", "type": "text"},
            {"key": "content", "label": "Содержание", "type": "text"},
        ],
        "rows": route_card,
    }
    ok_report = {
        "title": f"Операционная карта и инструмент (ОК): {analysis.part_name} [{iso.group}]",
        "columns": [
            {"key": "transition", "label": "Переход", "type": "text"},
            {"key": "surface", "label": "Поверхность", "type": "text"},
            {"key": "tool", "label": "Режущий инструмент", "type": "text"},
            {"key": "catalog_or_web", "label": "Позиция / поставщик", "type": "text"},
            {"key": "regimes", "label": "Режимы (Vc / n)", "type": "text"},
            {"key": "link", "label": "Ссылка", "type": "link"},
        ],
        "rows": operation_card,
    }
    return {"route_card_report": mk_report, "operation_card_report": ok_report}


# ── Strict LLM CAPP Synthesis Schemas (no optional defaults for local LLM JSON) ──


class AISynthesizedTransition(BaseModel):
    transition_no: int
    text: str
    operational_dimension_text: str
    allowance_mm: float
    vc_m_min: float
    spindle_rpm: int
    feed_mm_rev_or_tooth: float
    depth_mm: float
    cutting_tool_hint: str
    to_minutes: float


class AISynthesizedOperation(BaseModel):
    op_number: str
    name: str
    operation_type: str
    gost_operation_code: str
    department_code: str
    worker_grade: int
    machine_code: str
    fixture_hint: str
    measuring_hint: str
    basing_description: str
    deprived_dof_scheme: str
    to_minutes: float
    tv_minutes: float
    tpz_minutes: float
    transitions: list[AISynthesizedTransition]


class AITechProcessSynthesisSchema(BaseModel):
    product_name: str
    product_code: str
    part_class: str
    blank_type: str
    blank_standard_gost: str
    blank_dimensions_text: str
    blank_mass_kg: float
    technologist_notes: str
    operations: list[AISynthesizedOperation]


_RASTER_OR_PDF_FORMATS = frozenset({"pdf", "png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif"})

_ALLOWED_OP_TYPES = frozenset(
    {
        "blank_preparation",
        "turning",
        "milling",
        "drilling",
        "boring",
        "grinding",
        "heat_treatment",
        "benchwork",
        "quality_control",
        "laser_cutting",
        "bending",
        "painting",
        "welding",
        "assembly",
    }
)


def _analysis_from_drawing_records(drawing: Any) -> DrawingVisionAnalysis:
    """Reconstruct DrawingVisionAnalysis from Drawing.title_block, bounding_box, and features."""
    tb = drawing.title_block if isinstance(drawing.title_block, dict) else {}
    raw_mat, mat_conf, corr_desig = clean_extracted_material(
        tb.get("material"),
        raw_designation=drawing.drawing_number or tb.get("drawing_number"),
    )
    surfaces: list[ExtractedSurface] = []
    for feat in getattr(drawing, "features", None) or []:
        ai_raw = getattr(feat, "ai_raw", None)
        if isinstance(ai_raw, dict) and ai_raw.get("surface_type"):
            try:
                surfaces.append(ExtractedSurface.model_validate(ai_raw))
                continue
            except Exception:  # noqa: BLE001
                pass
        ftype = getattr(feat.feature_type, "value", str(feat.feature_type))
        stype_map = {
            "hole": "hole",
            "thread": "thread_internal",
            "pocket": "pocket",
            "slot": "slot",
            "groove": "groove",
            "chamfer": "chamfer",
            "surface": "plane",
            "contour": "external_cylinder",
        }
        diam = None
        length = None
        tol = None
        for dim in getattr(feat, "dimensions", None) or []:
            dtype = getattr(dim.dim_type, "value", str(dim.dim_type))
            if dtype == "diameter" and diam is None:
                diam = dim.nominal
            elif dtype in {"linear", "length"} and length is None:
                length = dim.nominal
            if dim.fit_system and not tol:
                tol = dim.fit_system
        ra = None
        for sf in getattr(feat, "surfaces", None) or []:
            rtype = getattr(sf.roughness_type, "value", str(sf.roughness_type))
            if rtype == "Ra":
                ra = sf.value
                break
        surfaces.append(
            ExtractedSurface(
                name=feat.name or ftype,
                surface_type=stype_map.get(ftype, "plane"),
                diameter_mm=diam,
                length_mm=length,
                roughness_ra=ra,
                tolerance=tol,
                gdt_notes=feat.description,
            )
        )

    bb = drawing.bounding_box if isinstance(drawing.bounding_box, dict) else {}
    overall_l = None
    overall_w = None
    overall_h = None
    if bb:
        try:
            if "x_max" in bb and "x_min" in bb:
                overall_l = round(abs(float(bb["x_max"]) - float(bb["x_min"])), 2)
            if "y_max" in bb and "y_min" in bb:
                overall_w = round(abs(float(bb["y_max"]) - float(bb["y_min"])), 2)
            if "z_max" in bb and "z_min" in bb:
                overall_h = round(abs(float(bb["z_max"]) - float(bb["z_min"])), 2)
        except (TypeError, ValueError):
            pass

    raw_pclass = (drawing.part_class or "").lower()
    if raw_pclass in {"rotational", "shaft", "flange", "bushing", "gear"}:
        pclass = "rotational"
    elif raw_pclass in {"sheet", "bracket"}:
        pclass = "sheet"
    elif raw_pclass in {"prismatic", "housing", "plate"}:
        pclass = "prismatic"
    else:
        pclass = (
            "prismatic"
            if any(s.surface_type in {"plane", "pocket"} for s in surfaces)
            else "rotational"
        )

    tt_raw = tb.get("technical_requirements")
    tt = [str(x) for x in tt_raw if x] if isinstance(tt_raw, list) else []

    missing: list[str] = []
    if not raw_mat:
        missing.append("material")
    if not surfaces:
        missing.append("surfaces")

    mass_val = tb.get("mass_kg") if tb.get("mass_kg") is not None else tb.get("mass")
    try:
        mass_kg = float(mass_val) if mass_val is not None else None
    except (TypeError, ValueError):
        mass_kg = None

    return DrawingVisionAnalysis(
        part_name=str(
            tb.get("title") or drawing.drawing_number or drawing.filename or "Деталь по чертежу"
        ),
        designation=corr_desig,
        material=raw_mat,
        material_confidence=mat_conf if raw_mat else "missing",
        mass_kg=mass_kg,
        scale=tb.get("scale"),
        hardness_hrc=tb.get("hardness_hrc"),
        part_class=pclass,
        overall_length_mm=overall_l,
        overall_width_mm=overall_w,
        overall_height_mm=overall_h,
        general_roughness_ra=tb.get("general_roughness_ra"),
        technical_requirements=tt,
        surfaces=surfaces,
        confidence="high" if raw_mat and surfaces else ("medium" if surfaces else "low"),
        orientation_applied=str((drawing.metadata_ or {}).get("orientation_applied") or "0"),
        unreadable_or_missing=missing,
    )


async def resolve_drawing_vision_analysis(
    drawing: Any,
    doc: Any | None = None,
    *,
    force_reanalyze: bool = False,
    user_hint: str | None = None,
) -> tuple[DrawingVisionAnalysis, str, bool]:
    """Return ``(analysis, vlm_model, ran_live_vlm)`` using cached VLM data when complete,
    or running live 2-pass VLM on MinIO bytes when missing or forced."""
    import asyncio as _asyncio

    from app.storage import download_file

    meta = drawing.metadata_ if isinstance(drawing.metadata_, dict) else {}
    cached_vlm = meta.get("vlm_analysis")
    if (
        not force_reanalyze
        and isinstance(cached_vlm, dict)
        and (cached_vlm.get("material") or cached_vlm.get("surfaces"))
    ):
        try:
            analysis = DrawingVisionAnalysis.model_validate(cached_vlm)
            return analysis, str(meta.get("vlm_model") or "vlm_cached"), False
        except Exception:  # noqa: BLE001
            pass

    tb = drawing.title_block if isinstance(drawing.title_block, dict) else {}
    feats = getattr(drawing, "features", None) or []
    has_ai_raw_feats = any(
        isinstance(getattr(f, "ai_raw", None), dict) and f.ai_raw.get("surface_type") for f in feats
    )
    if not force_reanalyze and tb.get("material") and has_ai_raw_feats:
        return _analysis_from_drawing_records(drawing), "cached_drawing_features", False

    fmt = (getattr(drawing, "format", None) or "").lower().lstrip(".")
    if not fmt and getattr(drawing, "filename", None) and "." in drawing.filename:
        fmt = drawing.filename.rsplit(".", 1)[-1].lower()
    storage_path = meta.get("storage_path") or (getattr(doc, "storage_path", None) if doc else None)

    if fmt in _RASTER_OR_PDF_FORMATS and storage_path:
        try:
            file_bytes = await _asyncio.to_thread(download_file, storage_path)
            if file_bytes:
                mime_map = {
                    "pdf": "application/pdf",
                    "png": "image/png",
                    "jpg": "image/jpeg",
                    "jpeg": "image/jpeg",
                    "webp": "image/webp",
                    "bmp": "image/bmp",
                    "tiff": "image/tiff",
                    "tif": "image/tiff",
                }
                mime_type = (getattr(doc, "mime_type", None) if doc else None) or mime_map.get(fmt)
                analysis, vlm_model = await read_drawing_with_vlm(
                    file_bytes,
                    mime_type=mime_type,
                    file_name=drawing.filename,
                    user_hint=user_hint,
                )
                return analysis, vlm_model, True
        except Exception:  # noqa: BLE001
            pass

    return _analysis_from_drawing_records(drawing), "drawing_records", False


_CAPP_LLM_SYNTHESIS_PROMPT = """Ты — главный технолог машиностроительного производства (ЕСКД / ГОСТ ЕСТД 3.1118, 3.1404, 3.1702, 21495).
Разработай полноценный технологический процесс (маршрутную и операционные карты) на изготовление детали по результатам анализа чертежа и реальному парку оборудования предприятия.

Данные чертежа:
{drawing_json}

Параметры производства:
- Размер партии: {batch_size} шт.
- Годовая программа: {annual_program_qty} шт.
- Литера ЕСТД: {estd_litera}
{user_hint_block}

Доступный парк оборудования предприятия (используй точный `code` станка в поле `machine_code`, если станок подходит; для ручных/заготовительных/ОТК операций без станка ставь ""):
{machines_json}

Доступная оснастка:
{fixtures_json}

Доступный КИП:
{kips_json}

Доступный режущий инструмент:
{tooling_json}

ТРЕБОВАНИЯ К РАЗРАБОТКЕ ТП:
1. Выбери оптимальную заготовку (`blank_type`, `blank_standard_gost`, `blank_dimensions_text`, `blank_mass_kg`):
   - Для серого/высокопрочного чугуна (СЧ/ВЧ/КЧ, ISO K) — отливка по ГОСТ 26645 с припуском 3–4 мм на обрабатываемые поверхности.
   - Для стальных валов/втулок/фланцев — прокат круг ГОСТ 2590 или поковка ГОСТ 8479.
   - Для корпусов из стали/алюминия — плита/прокат или поковка.
2. Построй логичную последовательность операций ГОСТ (`005`, `010`, `015`, ...):
   - Заготовительная (`0210`, `blank_preparation`)
   - Основные механические операции (`turning` `4110`, `milling` `4130`, `drilling` `4140`, `boring` `4110`, `grinding` `4150`) — в каждом переходе `transitions` ЯВНО ссылайся на конкретные поверхности, диаметры, резьбы, допуски и шероховатости с чертежа!
   - Термическая (`0500`, `heat_treatment`) — только если указана твёрдость HRC или термообработка в ТТ.
   - Слесарная (`5010`, `benchwork` — снятие заусенцев, промывка, притупление кромок).
   - Контрольная ОТК (`0900`, `quality_control`).
3. Для каждой механической операции укажи:
   - `machine_code` из списка оборудования предприятия (наиболее подходящий по типу операции и габаритам),
   - схему базирования по ГОСТ 21495 (`basing_description`, `deprived_dof_scheme`),
   - реалистичные переходы `transitions` с операционными размерами, припуском, режимами резания (`vc_m_min`, `spindle_rpm`, `feed_mm_rev_or_tooth`, `depth_mm`) для группы материала {iso_group},
   - нормы времени `to_minutes`, `tv_minutes`, `tpz_minutes` (в минутах, > 0).
4. В поле `technologist_notes` кратко обоснуй выбор заготовки, маршрута, баз и станков для этой конкретной детали.

Верни СТРОГО валидный JSON без markdown-обёрток, заполнив все поля схемы."""


def _match_resource_id(
    hint: str | None,
    pool: list[Any],
    *,
    fallback_keywords: tuple[str, ...] = (),
) -> str | None:
    text = (hint or "").strip().lower()
    if text:
        for r in pool:
            code = str(getattr(r, "code", None) or "").strip().lower()
            rid = str(getattr(r, "id", None) or "").strip().lower()
            name = str(getattr(r, "name", None) or "").strip().lower()
            if text == code or text == rid or text == name:
                return str(r.id)
        for r in pool:
            code = str(getattr(r, "code", None) or "").strip().lower()
            name = str(getattr(r, "name", None) or "").strip().lower()
            if (code and code in text) or (name and (text in name or name in text)):
                return str(r.id)
    if fallback_keywords:
        for r in pool:
            name = str(getattr(r, "name", None) or "").lower()
            if any(k in name for k in fallback_keywords):
                return str(r.id)
    return None


async def synthesize_tp_route_with_ai(
    analysis: DrawingVisionAnalysis,
    iso: IsoMaterialProfile,
    db_resources: list[Any],
    db_tooling: list[Any],
    *,
    batch_size: int = 10,
    annual_program_qty: int = 100,
    estd_litera: str = "П",
    blank_type_override: str | None = None,
    user_hint: str | None = None,
) -> dict[str, Any]:
    """Run LLM Chief-Technologist synthesis (`AITask.ENGINEERING_REASONING`) grounded
    in the VLM drawing analysis and real enterprise equipment/tooling catalog."""
    from app.ai.router import ai_router
    from app.ai.schemas import AIRequest, AITask
    from app.domain.equipment import WorkpieceMatchRequest, match_machine_for_workpiece

    machines = [
        r for r in db_resources if getattr(r, "resource_type", None) in {"machine", "workplace"}
    ]
    fixtures = [r for r in db_resources if getattr(r, "resource_type", None) == "fixture"]
    kips = [r for r in db_resources if getattr(r, "resource_type", None) == "measuring_tool"]

    machines_brief = [
        {
            "code": m.code or str(m.id)[:8],
            "name": m.name,
            "shop_code": m.shop_code or "Ц02",
            "operation_types": (m.machine_passport or {}).get("operation_types", [])
            if isinstance(m.machine_passport, dict)
            else [],
            "work_envelope": {
                k: v
                for k, v in (m.machine_passport or {}).items()
                if k
                in {
                    "max_diameter_mm",
                    "max_length_mm",
                    "x_travel_mm",
                    "y_travel_mm",
                    "z_travel_mm",
                    "spindle_taper",
                }
            }
            if isinstance(m.machine_passport, dict)
            else {},
        }
        for m in machines[:25]
    ]
    fixtures_brief = [{"code": f.code or "", "name": f.name} for f in fixtures[:20]]
    kips_brief = [{"code": k.code or "", "name": k.name} for k in kips[:20]]
    tooling_brief = [
        {
            "name": t.name,
            "iso_code": t.iso_code or "",
            "category": t.category,
            "stock": t.availability_source,
        }
        for t in db_tooling[:25]
    ]

    drawing_payload = {
        "part_name": analysis.part_name,
        "designation": analysis.designation,
        "material": analysis.material,
        "iso_group": f"ISO {iso.group} ({iso.label})",
        "mass_kg": analysis.mass_kg,
        "part_class": analysis.part_class,
        "blank_type_hint": blank_type_override
        or analysis.blank_type
        or analysis.blank_recommendation,
        "overall_dimensions_mm": {
            "length": analysis.overall_length_mm,
            "diameter": analysis.overall_diameter_mm,
            "width": analysis.overall_width_mm,
            "height": analysis.overall_height_mm,
        },
        "general_roughness_ra": analysis.general_roughness_ra,
        "hardness_hrc": analysis.hardness_hrc,
        "technical_requirements": analysis.technical_requirements[:10],
        "surfaces": [s.model_dump(exclude_none=True) for s in analysis.surfaces[:16]],
    }

    prompt = _CAPP_LLM_SYNTHESIS_PROMPT.format(
        drawing_json=json.dumps(drawing_payload, ensure_ascii=False, indent=2),
        batch_size=batch_size,
        annual_program_qty=annual_program_qty,
        estd_litera=estd_litera,
        user_hint_block=f"- Пожелания инженера: {user_hint.strip()[:400]}"
        if user_hint and user_hint.strip()
        else "",
        machines_json=json.dumps(machines_brief, ensure_ascii=False),
        fixtures_json=json.dumps(fixtures_brief, ensure_ascii=False),
        kips_json=json.dumps(kips_brief, ensure_ascii=False),
        tooling_json=json.dumps(tooling_brief, ensure_ascii=False),
        iso_group=f"ISO {iso.group} ({iso.label})",
    )

    def _pick_passport_machine_id(op_type: str) -> str | None:
        if op_type in {"blank_preparation", "benchwork", "quality_control", "heat_treatment"}:
            return None
        req = WorkpieceMatchRequest(
            operation_type=op_type,
            max_d_mm=analysis.overall_diameter_mm or analysis.overall_width_mm,
            max_l_mm=analysis.overall_length_mm or analysis.overall_height_mm,
            width_mm=analysis.overall_width_mm,
        )
        ranked = [match_machine_for_workpiece(m, req) for m in machines]
        compat = [x for x in ranked if x.get("compatible")]
        if compat:
            compat.sort(key=lambda x: (-x["score"], x["hourly_rate_rub"]))
            rid = compat[0].get("id") or compat[0].get("resource_id")
            return str(rid) if rid else None
        return None

    llm_model = ""
    parsed: AITechProcessSynthesisSchema | None = None
    try:
        resp = await ai_router.run(
            AIRequest(
                task=AITask.ENGINEERING_REASONING,
                prompt=prompt,
                response_schema=AITechProcessSynthesisSchema,
                thinking=False,
                temperature=0.1,
                max_output_tokens=4096,
            )
        )
        llm_model = str(getattr(resp, "model", None) or "llm")
        if isinstance(getattr(resp, "data", None), AITechProcessSynthesisSchema):
            parsed = resp.data
        elif isinstance(getattr(resp, "data", None), dict) and resp.data:
            parsed = AITechProcessSynthesisSchema.model_validate(resp.data)
        else:
            raw_obj = _extract_json_block(getattr(resp, "text", "") or "")
            if raw_obj and raw_obj.get("operations"):
                parsed = AITechProcessSynthesisSchema.model_validate(raw_obj)
    except Exception:  # noqa: BLE001
        parsed = None

    if parsed is not None and parsed.operations:
        grounded_ops: list[dict[str, Any]] = []
        for idx, op in enumerate(parsed.operations):
            op_type = op.operation_type if op.operation_type in _ALLOWED_OP_TYPES else "milling"
            machine_id = _match_resource_id(op.machine_code, machines)
            if not machine_id and op_type not in {
                "blank_preparation",
                "benchwork",
                "quality_control",
            }:
                machine_id = _pick_passport_machine_id(op_type)
            fixture_id = _match_resource_id(
                op.fixture_hint,
                fixtures,
                fallback_keywords=("патрон",)
                if op_type == "turning"
                else (("тиски", "усп") if op_type == "milling" else ()),
            )
            measuring_id = _match_resource_id(
                op.measuring_hint,
                kips,
                fallback_keywords=("микрометр", "штангенциркуль", "нутромер"),
            )
            transitions_out: list[dict[str, Any]] = []
            for t_idx, tr in enumerate(op.transitions or [], start=1):
                modes: dict[str, Any] = {}
                if tr.vc_m_min > 0:
                    modes["vc_m_min"] = round(float(tr.vc_m_min), 1)
                if tr.spindle_rpm > 0:
                    modes["n_rpm"] = int(tr.spindle_rpm)
                if tr.feed_mm_rev_or_tooth > 0:
                    modes["feed_mm"] = round(float(tr.feed_mm_rev_or_tooth), 3)
                if tr.depth_mm > 0:
                    modes["ap_mm"] = round(float(tr.depth_mm), 2)
                if tr.cutting_tool_hint:
                    modes["tool_hint"] = tr.cutting_tool_hint
                transitions_out.append(
                    {
                        "transition_no": tr.transition_no or t_idx,
                        "text": tr.text.strip() or f"Выполнить переход {t_idx}",
                        "operational_dimension_text": tr.operational_dimension_text.strip() or None,
                        "allowance_mm": float(tr.allowance_mm) if tr.allowance_mm > 0 else None,
                        "cutting_or_process_modes": modes or None,
                        "cutting_tool_hint": tr.cutting_tool_hint.strip() or None,
                        "to_minutes": max(0.2, round(float(tr.to_minutes or 1.0), 2)),
                    }
                )
            to_m = max(
                0.5,
                round(
                    float(op.to_minutes or sum(t["to_minutes"] for t in transitions_out) or 5.0), 2
                ),
            )
            tv_m = max(0.5, round(float(op.tv_minutes or 1.5), 2))
            tpz_m = max(0.0, round(float(op.tpz_minutes or 15.0), 2))
            grounded_ops.append(
                {
                    "op_number": op.op_number or f"{(idx + 1) * 5:03d}",
                    "name": op.name.strip() or f"Операция {(idx + 1) * 5:03d}",
                    "operation_type": op_type,
                    "gost_operation_code": op.gost_operation_code or "4130",
                    "department_code": op.department_code or "Ц02",
                    "worker_grade": max(2, min(6, int(op.worker_grade or 4))),
                    "machine_resource_id": machine_id,
                    "fixture_resource_id": fixture_id,
                    "measuring_resource_id": measuring_id,
                    "basing_description": op.basing_description.strip()
                    or "Базирование по ГОСТ 21495",
                    "deprived_dof_scheme": op.deprived_dof_scheme.strip() or "3-2-1",
                    "to_minutes": to_m,
                    "tv_minutes": tv_m,
                    "tpz_minutes": tpz_m,
                    "transition_text": "\n".join(
                        f"{t['transition_no']}. {t['text']}" for t in transitions_out
                    )
                    or f"Выполнить операцию «{op.name}» по чертежу.",
                    "transitions": transitions_out,
                }
            )
        blank_mass = (
            float(parsed.blank_mass_kg)
            if parsed.blank_mass_kg and parsed.blank_mass_kg > 0
            else (round(float(analysis.mass_kg) * 1.35, 3) if analysis.mass_kg else None)
        )
        kim = (
            round(min(0.95, float(analysis.mass_kg) / blank_mass), 3)
            if analysis.mass_kg and blank_mass and blank_mass > 0
            else 0.65
        )
        return {
            "synthesis_source": "vlm_plus_llm",
            "llm_model": llm_model,
            "product_name": parsed.product_name.strip() or analysis.part_name,
            "product_code": parsed.product_code.strip() or analysis.designation or None,
            "part_class": parsed.part_class.strip() or analysis.part_class,
            "blank_type": blank_type_override
            or parsed.blank_type.strip()
            or analysis.blank_type
            or "прокат",
            "blank_spec": {
                "blank_type": blank_type_override
                or parsed.blank_type.strip()
                or analysis.blank_type
                or "прокат",
                "material_grade": analysis.material or "",
                "standard_gost": parsed.blank_standard_gost.strip() or None,
                "dimensions": {"text": parsed.blank_dimensions_text.strip()}
                if parsed.blank_dimensions_text.strip()
                else None,
                "mass_blank_kg": blank_mass,
                "mass_part_kg": analysis.mass_kg,
                "utilization_factor": kim,
            },
            "technologist_notes": parsed.technologist_notes.strip(),
            "operations": grounded_ops,
        }

    # Resilient fallback: passport-grounded route + VLM surfaces
    effective_blank = (
        blank_type_override or analysis.blank_type or ("отливка" if iso.group == "K" else "прокат")
    )
    route_card, _fixtures_sum, advisories = _recommend_equipment_and_fixtures(
        analysis, iso, db_resources, blank_type=effective_blank
    )
    fallback_ops: list[dict[str, Any]] = []
    for op in route_card:
        op_type = op["operation_type"]
        matching_surfs = [
            s
            for s in analysis.surfaces
            if (
                op_type == "turning"
                and s.surface_type
                in {
                    "external_cylinder",
                    "internal_cylinder",
                    "groove",
                    "thread_external",
                    "chamfer",
                }
            )
            or (
                op_type == "milling"
                and s.surface_type
                in {
                    "plane",
                    "pocket",
                    "slot",
                    "hole",
                    "blind_hole",
                    "through_hole",
                    "thread_internal",
                }
            )
            or (
                op_type == "drilling"
                and s.surface_type in {"hole", "blind_hole", "through_hole", "thread_internal"}
            )
            or (op_type == "grinding" and s.roughness_ra is not None and s.roughness_ra <= 0.8)
        ]
        transitions_fb: list[dict[str, Any]] = []
        if matching_surfs:
            for t_i, sf in enumerate(matching_surfs[:8], start=1):
                dim_bits = []
                if sf.diameter_mm:
                    dim_bits.append(f"Ø{sf.diameter_mm:g}")
                if sf.thread_spec:
                    dim_bits.append(sf.thread_spec)
                if sf.tolerance:
                    dim_bits.append(sf.tolerance)
                if sf.roughness_ra:
                    dim_bits.append(f"Ra {sf.roughness_ra:g}")
                transitions_fb.append(
                    {
                        "transition_no": t_i,
                        "text": f"Обработать «{sf.name}» ({', '.join(dim_bits) or 'по чертежу'})",
                        "operational_dimension_text": " ".join(dim_bits) or None,
                        "allowance_mm": None,
                        "cutting_or_process_modes": None,
                        "cutting_tool_hint": None,
                        "to_minutes": 3.0,
                    }
                )
        else:
            transitions_fb.append(
                {
                    "transition_no": 1,
                    "text": op["content"],
                    "operational_dimension_text": None,
                    "allowance_mm": None,
                    "cutting_or_process_modes": None,
                    "cutting_tool_hint": None,
                    "to_minutes": 4.0
                    if op_type not in {"blank_preparation", "quality_control"}
                    else 2.5,
                }
            )
        to_sum = round(sum(t["to_minutes"] for t in transitions_fb), 2)
        fallback_ops.append(
            {
                "op_number": op["op_number"],
                "name": op["operation"],
                "operation_type": op_type,
                "gost_operation_code": op["gost_operation_code"],
                "department_code": "ОТК"
                if op_type == "quality_control"
                else ("Ц01" if op_type == "blank_preparation" else "Ц02"),
                "worker_grade": 4,
                "machine_resource_id": op.get("machine_resource_id"),
                "fixture_resource_id": op.get("fixture_resource_id"),
                "measuring_resource_id": op.get("measuring_resource_id"),
                "basing_description": "Базирование по ГОСТ 21495",
                "deprived_dof_scheme": "3-2-1",
                "to_minutes": to_sum,
                "tv_minutes": 1.5,
                "tpz_minutes": 15.0 if op_type not in {"benchwork", "quality_control"} else 5.0,
                "transition_text": op["content"],
                "transitions": transitions_fb,
            }
        )
    blank_mass = round(float(analysis.mass_kg) * 1.35, 3) if analysis.mass_kg else None
    return {
        "synthesis_source": "vlm_plus_passport_rules",
        "llm_model": llm_model or "fallback",
        "product_name": analysis.part_name,
        "product_code": analysis.designation,
        "part_class": analysis.part_class,
        "blank_type": effective_blank,
        "blank_spec": {
            "blank_type": effective_blank,
            "material_grade": analysis.material or "",
            "standard_gost": "ГОСТ 26645" if effective_blank == "отливка" else "ГОСТ 2590",
            "dimensions": None,
            "mass_blank_kg": blank_mass,
            "mass_part_kg": analysis.mass_kg,
            "utilization_factor": 0.7 if blank_mass else None,
        },
        "technologist_notes": "; ".join(advisories)
        or f"Маршрут сформирован по VLM-анализу чертежа ({len(analysis.surfaces)} поверхностей) и паспортам станков предприятия.",
        "operations": fallback_ops,
    }
