"""Surface-driven cutting tool selection, ISO 513 material mapping, and web fallback.

Turns an engineering surface specification (geometry, diameter/depth/length,
tolerance/IT grade, roughness Ra, workpiece material & hardness) into:
1. ISO 513 material group (P / M / K / N / S / H) with substrate, coating, and
   baseline cutting speed (Vc) & feed guidance.
2. Multi-stage machining chain (roughing → semi-finishing → finishing) with
   engineering warnings (e.g. deep hole L/D >= 5 internal coolant, Ra <= 0.4
   grinding advisory, anti-vibration boring bar for L/D >= 4).
3. Matching tools from the local ``ToolCatalogEntry`` database + live warehouse
   stock check (``InventoryItem``) + optional web-search fallback when local
   catalogs lack candidates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class IsoMaterialProfile:
    group: str  # P, M, K, N, S, H
    label: str
    substrate: str
    coatings: tuple[str, ...]
    vc_milling: str
    vc_turning: str
    vc_drilling: str
    notes: str


_ISO_PROFILES: dict[str, IsoMaterialProfile] = {
    "P": IsoMaterialProfile(
        group="P",
        label="Стали конструкционные/легированные (ISO P)",
        substrate="твёрдый сплав (или HSS-Co для малых партий)",
        coatings=("TiAlN", "AlTiN", "TiCN", "TiN"),
        vc_milling="100–180 м/мин",
        vc_turning="160–280 м/мин",
        vc_drilling="45–90 м/мин (тв. сплав) / 20–35 (HSS)",
        notes="Стандартная стружка, умеренный нагрев.",
    ),
    "M": IsoMaterialProfile(
        group="M",
        label="Нержавеющие стали (ISO M)",
        substrate="мелкозернистый твёрдый сплав / HSS-Co",
        coatings=("AlTiN", "TiAlN", "PVD"),
        vc_milling="70–130 м/мин",
        vc_turning="110–200 м/мин",
        vc_drilling="35–65 м/мин (тв. сплав) / 12–20 (HSS-Co)",
        notes="Склонность к наклёпу и наростообразованию — острая положительная геометрия и обильная СОЖ.",
    ),
    "K": IsoMaterialProfile(
        group="K",
        label="Чугуны (ISO K)",
        substrate="твёрдый сплав / керамика",
        coatings=("TiCN", "Al2O3", "TiAlN"),
        vc_milling="120–220 м/мин",
        vc_turning="180–320 м/мин",
        vc_drilling="55–100 м/мин",
        notes="Короткая абразивная стружка; возможна обработка всухую или сжатым воздухом.",
    ),
    "N": IsoMaterialProfile(
        group="N",
        label="Цветные металлы и алюминий (ISO N)",
        substrate="твёрдый сплав без покрытия полированный / PCD",
        coatings=("DLC", "ZrN", "uncoated"),
        vc_milling="250–600 м/мин",
        vc_turning="300–700 м/мин",
        vc_drilling="100–200 м/мин",
        notes="Полированные канавки (2–3 зуба), высокий угол подъёма спирали для отвода стружки.",
    ),
    "S": IsoMaterialProfile(
        group="S",
        label="Титановые и жаропрочные сплавы (ISO S)",
        substrate="субмикронный твёрдый сплав",
        coatings=("AlTiN", "TiAlN", "PVD"),
        vc_milling="30–70 м/мин",
        vc_turning="40–90 м/мин",
        vc_drilling="15–35 м/мин",
        notes="Низкая теплопроводность — низкие Vc, жёсткая оснастка, подача СОЖ под давлением.",
    ),
    "H": IsoMaterialProfile(
        group="H",
        label="Закалённые стали >45 HRC (ISO H)",
        substrate="твёрдый сплав для закалённых / CBN",
        coatings=("AlTiSiN", "AlTiN", "TiSiN"),
        vc_milling="50–110 м/мин",
        vc_turning="80–160 м/мин (CBN)",
        vc_drilling="20–45 м/мин",
        notes="Малые припуски и глубины резания, высокая жёсткость системы СПИД.",
    ),
}

_MAT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("H", re.compile(r"(закал|hardened|шх15|х12мф|65г.*закал|cbn|hrc\s*(?:4[5-9]|[5-7]\d))", re.I)),
    (
        "S",
        re.compile(r"(титан|вт\d|ti-?6al|inconel|инконель|жаропроч|хн\d|hastelloy|монель)", re.I),
    ),
    (
        "M",
        re.compile(r"(нержав|12х18|08х18|20х13|40х13|aisi\s*3\d\d|304|316|stainless|duplex)", re.I),
    ),
    (
        "K",
        re.compile(
            r"(чугун|сч\s*\d|вч\s*\d|кч\s*\d|гост\s*1412|гост\s*7293|гост\s*1215|cast\s*iron|ggg|gg\d)",
            re.I,
        ),
    ),
    (
        "N",
        re.compile(
            r"(алюмин|д16|амг|амц|ад31|в95|латун|лс59|бронз|браж|медь|м1|alu|brass|copper|6061|7075)",
            re.I,
        ),
    ),
)


def classify_iso_material(
    material: str | None, hardness_hrc: float | None = None
) -> IsoMaterialProfile:
    """Classify a workpiece material description into an ISO 513 group."""
    if hardness_hrc is not None and hardness_hrc >= 45:
        return _ISO_PROFILES["H"]
    text = (material or "").strip()
    for group, pattern in _MAT_RULES:
        if pattern.search(text):
            return _ISO_PROFILES[group]
    return _ISO_PROFILES["P"]


class SurfaceToolSelectRequest(BaseModel):
    surface_type: str = Field(
        ...,
        description=(
            "hole | blind_hole | through_hole | thread_internal | thread_external | "
            "plane | pocket | slot | groove | external_cylinder | internal_cylinder | chamfer"
        ),
    )
    workpiece_material: str | None = Field(default="Сталь 45", max_length=160)
    hardness_hrc: float | None = Field(default=None, ge=0, le=80)
    diameter_mm: float | None = Field(default=None, gt=0, le=2000)
    depth_mm: float | None = Field(default=None, gt=0, le=2000)
    width_mm: float | None = Field(default=None, gt=0, le=2000)
    length_mm: float | None = Field(default=None, gt=0, le=5000)
    roughness_ra: float | None = Field(default=None, gt=0, le=100)
    tolerance: str | None = Field(
        default=None, max_length=40, description="e.g. H7, h6, IT7, ±0.02"
    )
    thread_spec: str | None = Field(default=None, max_length=40, description="e.g. M10x1.5")
    max_price: float | None = Field(default=None, gt=0)
    in_stock_only: bool = False
    web_fallback: bool = True
    limit_per_stage: int = Field(5, ge=1, le=15)


class OperationStage(BaseModel):
    stage: str  # roughing | semi_finishing | finishing | pre_drill | threading
    stage_label: str
    tool_type: str  # maps to ToolTypeEnum value where possible
    tool_label: str
    diameter_target_mm: float | None = None
    diameter_min_mm: float | None = None
    diameter_max_mm: float | None = None
    search_query: str
    recommended_vc: str
    notes: str = ""


def _is_tight_tolerance(tolerance: str | None) -> bool:
    if not tolerance:
        return False
    low = tolerance.strip().lower()
    if re.search(r"(?:it|[a-z])\s*[5-7]\b", low):
        return True
    m = re.search(r"[±+-]\s*0[.,]0([0-4]\d?)", low)
    return bool(m)


def _norm_surface_type(raw: str) -> str:
    s = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "отверстие": "hole",
        "глухое_отверстие": "blind_hole",
        "сквозное_отверстие": "through_hole",
        "резьба": "thread_internal",
        "внутренняя_резьба": "thread_internal",
        "наружная_резьба": "thread_external",
        "плоскость": "plane",
        "торец": "plane",
        "face": "plane",
        "карман": "pocket",
        "паз": "slot",
        "канавка": "groove",
        "вал": "external_cylinder",
        "наружный_цилиндр": "external_cylinder",
        "наружный_контур": "external_cylinder",
        "shaft": "external_cylinder",
        "contour": "external_cylinder",
        "внутренний_цилиндр": "internal_cylinder",
        "расточка": "internal_cylinder",
        "bore": "internal_cylinder",
        "фаска": "chamfer",
    }
    return aliases.get(s, s)


def plan_operations_for_surface(
    req: SurfaceToolSelectRequest,
) -> tuple[IsoMaterialProfile, list[OperationStage], list[str]]:
    """Build the recommended machining operation chain and engineering advisories."""
    iso = classify_iso_material(req.workpiece_material, req.hardness_hrc)
    stype = _norm_surface_type(req.surface_type)
    d = req.diameter_mm
    depth = req.depth_mm or req.length_mm
    ra = req.roughness_ra
    tight = _is_tight_tolerance(req.tolerance)
    finishing_needed = (ra is not None and ra <= 1.6) or tight
    warnings: list[str] = []
    stages: list[OperationStage] = []

    if ra is not None and ra <= 0.4:
        warnings.append(
            f"Шероховатость Ra {ra} обычно требует финишного шлифования / хонингования "
            "после чистовой лезвийной обработки."
        )

    if d and depth and stype in {"hole", "blind_hole", "through_hole"} and depth / d >= 5:
        ratio = round(depth / d, 1)
        warnings.append(
            f"Глубокое отверстие (L/D = {ratio}): требуется сверло с внутренним подводом СОЖ "
            "(5xD/8xD IK) или цикл ступенчатого сверления (G83)."
        )
    if d and depth and stype == "internal_cylinder" and depth / d >= 4:
        warnings.append(
            f"Большой вылет расточки (L/D = {round(depth / d, 1)}): рекомендуется "
            "твердосплавная или демпфированная (антивибрационная) расточная оправка."
        )

    coat = iso.coatings[0]

    if stype in {"hole", "blind_hole", "through_hole"}:
        if d is not None and d > 30:
            stages.append(
                OperationStage(
                    stage="roughing",
                    stage_label="Черновая обработка отверстия",
                    tool_type="drill",
                    tool_label=f"Корпусное сверло / сверло со сменными пластинами Ø{d:g} мм",
                    diameter_target_mm=d,
                    diameter_min_mm=max(1.0, d - 2.0),
                    diameter_max_mm=d,
                    search_query=f"корпусное сверло {d:g} мм {coat}",
                    recommended_vc=iso.vc_drilling,
                    notes="Предварительное сверление с припуском 0.5–1.0 мм под расточку.",
                )
            )
            stages.append(
                OperationStage(
                    stage="finishing" if finishing_needed else "semi_finishing",
                    stage_label="Чистовая расточка" if finishing_needed else "Расточка в размер",
                    tool_type="boring_bar",
                    tool_label=f"Расточная оправка / расточная головка под Ø{d:g} мм",
                    diameter_target_mm=d,
                    diameter_min_mm=max(10.0, d * 0.5),
                    diameter_max_mm=d,
                    search_query=f"расточная оправка {d:g} мм {req.tolerance or ''}".strip(),
                    recommended_vc=iso.vc_turning,
                    notes="Обеспечивает соосность, цилиндричность и требуемый Ra.",
                )
            )
        else:
            drill_d = round(d - 0.2, 2) if (d and finishing_needed and d >= 3) else d
            stages.append(
                OperationStage(
                    stage="roughing",
                    stage_label="Сверление отверстия",
                    tool_type="drill",
                    tool_label=(
                        f"Сверло спиральное Ø{drill_d:g} мм ({iso.substrate}, {coat})"
                        if drill_d
                        else f"Сверло спиральное ({iso.substrate}, {coat})"
                    ),
                    diameter_target_mm=drill_d,
                    diameter_min_mm=round(drill_d * 0.95, 2) if drill_d else None,
                    diameter_max_mm=round(drill_d * 1.05, 2) if drill_d else None,
                    search_query=f"сверло {f'{drill_d:g} мм ' if drill_d else ''}{coat}",
                    recommended_vc=iso.vc_drilling,
                    notes="Под развёртку оставлять припуск 0.15–0.3 мм на диаметр."
                    if finishing_needed
                    else "",
                )
            )
            if finishing_needed and (d is None or d >= 3):
                stages.append(
                    OperationStage(
                        stage="finishing",
                        stage_label="Чистовое развёртывание",
                        tool_type="reamer",
                        tool_label=(
                            f"Развёртка машинная Ø{d:g} {req.tolerance or 'H7'}"
                            if d
                            else f"Развёртка машинная {req.tolerance or 'H7'}"
                        ),
                        diameter_target_mm=d,
                        diameter_min_mm=round(d - 0.05, 2) if d else None,
                        diameter_max_mm=round(d + 0.05, 2) if d else None,
                        search_query=f"развертка {f'{d:g} ' if d else ''}{req.tolerance or 'H7'}",
                        recommended_vc="8–18 м/мин (HSS) / 30–60 (тв. сплав)",
                        notes=f"Обеспечивает квалитет {req.tolerance or 'H7'} и Ra ≤ 1.6.",
                    )
                )

    elif stype == "thread_internal":
        spec = (req.thread_spec or (f"M{d:g}" if d else "M10")).strip()
        stages.append(
            OperationStage(
                stage="pre_drill",
                stage_label="Сверление под резьбу",
                tool_type="drill",
                tool_label=f"Сверло под резьбу {spec}",
                diameter_target_mm=round(d * 0.85, 2) if d else None,
                diameter_min_mm=round(d * 0.78, 2) if d else None,
                diameter_max_mm=round(d * 0.92, 2) if d else None,
                search_query=f"сверло под резьбу {spec}",
                recommended_vc=iso.vc_drilling,
                notes="Уточнить диаметр отверстия по шагу резьбы (ГОСТ 19257).",
            )
        )
        stages.append(
            OperationStage(
                stage="threading",
                stage_label="Нарезание внутренней резьбы",
                tool_type="tap",
                tool_label=f"Метчик машинный {spec} ({iso.substrate})",
                diameter_target_mm=d,
                diameter_min_mm=round(d * 0.95, 2) if d else None,
                diameter_max_mm=round(d * 1.05, 2) if d else None,
                search_query=f"метчик машинный {spec} {coat}",
                recommended_vc="6–15 м/мин (ISO P/M) / 15–25 (ISO N)",
                notes="Для глухого отверстия — спиральная канавка; для сквозного — винтовая подточка.",
            )
        )

    elif stype == "thread_external":
        spec = (req.thread_spec or (f"M{d:g}" if d else "M16")).strip()
        stages.append(
            OperationStage(
                stage="threading",
                stage_label="Нарезание наружной резьбы",
                tool_type="turning",
                tool_label=f"Резец резьбовой наружный / пластина 16ER ({spec})",
                search_query=f"резец резьбовой пластина 16ER {spec} {coat}",
                recommended_vc="80–140 м/мин",
                notes="Профильная резьбовая пластина 60° (ISO metric).",
            )
        )

    elif stype == "plane":
        mill_d = d or 63.0
        stages.append(
            OperationStage(
                stage="roughing",
                stage_label="Черновое торцевое фрезерование",
                tool_type="mill",
                tool_label=f"Торцевая фреза Ø{mill_d:g} мм со сменными пластинами ({coat})",
                diameter_target_mm=mill_d,
                diameter_min_mm=max(20.0, mill_d * 0.6),
                diameter_max_mm=mill_d * 1.4,
                search_query=f"торцевая фреза {mill_d:g} мм {coat}",
                recommended_vc=iso.vc_milling,
                notes="Угол в плане 45° для универсального чернового съёма.",
            )
        )
        if finishing_needed:
            stages.append(
                OperationStage(
                    stage="finishing",
                    stage_label="Чистовое фрезерование плоскости",
                    tool_type="mill",
                    tool_label=f"Торцевая фреза чистовая с Wiper-пластинами Ø{mill_d:g} мм",
                    diameter_target_mm=mill_d,
                    diameter_min_mm=max(20.0, mill_d * 0.6),
                    diameter_max_mm=mill_d * 1.4,
                    search_query=f"торцевая фреза чистовая wiper {mill_d:g} мм",
                    recommended_vc=iso.vc_milling,
                    notes="Зачистная кромка Wiper обеспечивает Ra 0.8–1.6 при высокой подаче.",
                )
            )

    elif stype in {"pocket", "slot"}:
        tool_d = req.width_mm or d or 10.0
        rough_d = round(tool_d * 0.8, 1) if stype == "pocket" else tool_d
        stages.append(
            OperationStage(
                stage="roughing",
                stage_label="Черновая выборка паза/кармана",
                tool_type="mill",
                tool_label=f"Концевая фреза Ø{rough_d:g} мм ({iso.substrate}, {coat})",
                diameter_target_mm=rough_d,
                diameter_min_mm=max(2.0, rough_d * 0.7),
                diameter_max_mm=tool_d,
                search_query=f"концевая фреза {rough_d:g} мм {coat}",
                recommended_vc=iso.vc_milling,
                notes="3–4 зуба (2–3 зуба для алюминия ISO N), стружколом для черновой.",
            )
        )
        if finishing_needed:
            stages.append(
                OperationStage(
                    stage="finishing",
                    stage_label="Чистовая обработка стенок и дна",
                    tool_type="mill",
                    tool_label=f"Чистовая концевая фреза 4–6 зубьев Ø{tool_d:g} мм ({coat})",
                    diameter_target_mm=tool_d,
                    diameter_min_mm=max(2.0, tool_d * 0.7),
                    diameter_max_mm=tool_d,
                    search_query=f"концевая фреза чистовая {tool_d:g} мм {coat}",
                    recommended_vc=iso.vc_milling,
                    notes="Переменный шаг зубьев гасит вибрации и улучшает Ra.",
                )
            )

    elif stype == "groove":
        w = req.width_mm or 3.0
        stages.append(
            OperationStage(
                stage="finishing" if finishing_needed else "roughing",
                stage_label="Прорезка канавки",
                tool_type="turning",
                tool_label=f"Канавочный резец / державка ширина {w:g} мм ({coat})",
                diameter_target_mm=w,
                search_query=f"канавочный резец пластина ширина {w:g} мм {coat}",
                recommended_vc=iso.vc_turning,
                notes="Вылет державки минимальный, подача СОЖ в зону резания.",
            )
        )

    elif stype == "internal_cylinder":
        stages.append(
            OperationStage(
                stage="roughing",
                stage_label="Черновая расточка",
                tool_type="boring_bar",
                tool_label=f"Расточной резец (SCLCR/SDUCR) под Ø{d:g} мм"
                if d
                else "Расточной резец черновой",
                diameter_target_mm=d,
                diameter_min_mm=max(6.0, d * 0.4) if d else None,
                diameter_max_mm=d,
                search_query=f"расточной резец {f'D{d:g} ' if d else ''}{coat}",
                recommended_vc=iso.vc_turning,
                notes="Минимальный диаметр расточки державки должен быть < Ø отверстия.",
            )
        )
        if finishing_needed:
            stages.append(
                OperationStage(
                    stage="finishing",
                    stage_label="Чистовая расточка",
                    tool_type="boring_bar",
                    tool_label=f"Чистовой расточной резец (DCMT/CCMT r=0.4) под Ø{d:g} мм"
                    if d
                    else "Чистовой расточной резец DCMT/CCMT",
                    diameter_target_mm=d,
                    diameter_min_mm=max(6.0, d * 0.4) if d else None,
                    diameter_max_mm=d,
                    search_query=f"расточной резец чистовой CCMT DCMT {coat}",
                    recommended_vc=iso.vc_turning,
                    notes="Радиус при вершине r=0.4 мм (или r=0.2 для Ra ≤ 0.8), малая подача f=0.05–0.12 мм/об.",
                )
            )

    elif stype == "chamfer":
        stages.append(
            OperationStage(
                stage="finishing",
                stage_label="Снятие фаски",
                tool_type="mill",
                tool_label=f"Зенковка 90° / фасочная фреза ({coat})",
                diameter_target_mm=d,
                search_query=f"фасочная фреза зенковка 90 {coat}",
                recommended_vc=iso.vc_milling,
                notes="Угол 90° для стандартной фаски 45°.",
            )
        )

    else:  # external_cylinder / contour / default turning
        stages.append(
            OperationStage(
                stage="roughing",
                stage_label="Черновое точение",
                tool_type="turning",
                tool_label=f"Резец проходной (CNMG/WNMG, {coat})",
                search_query=f"резец проходной CNMG WNMG {coat}",
                recommended_vc=iso.vc_turning,
                notes="Радиус вершины r=0.8 мм, высокий съём металла.",
            )
        )
        if finishing_needed:
            r_hint = "r=0.2" if (ra is not None and ra <= 0.8) else "r=0.4"
            stages.append(
                OperationStage(
                    stage="finishing",
                    stage_label="Чистовое точение",
                    tool_type="turning",
                    tool_label=f"Резец чистовой (DCMT/VCMT/DNMG {r_hint}, {coat})",
                    search_query=f"резец чистовой DCMT DNMG {coat}",
                    recommended_vc=iso.vc_turning,
                    notes=f"Радиус {r_hint}, подача f=0.06–0.15 мм/об для Ra {ra or 1.6}.",
                )
            )

    return iso, stages, warnings


def build_selection_report(
    req: SurfaceToolSelectRequest,
    iso: IsoMaterialProfile,
    stage_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Ready-to-publish workspace.general table block."""
    columns = [
        {"key": "stage", "label": "Этап", "type": "text"},
        {"key": "recommended", "label": "Рекомендуемый инструмент", "type": "text"},
        {"key": "catalog_match", "label": "Найдено в каталоге / сети", "type": "text"},
        {"key": "stock", "label": "Склад / цена", "type": "text"},
        {"key": "vc", "label": "Режимы Vc", "type": "text"},
        {"key": "link", "label": "Источник", "type": "link"},
    ]
    rows: list[dict[str, Any]] = []
    for item in stage_results:
        local = item.get("catalog_matches") or []
        web = item.get("web_matches") or []
        if local:
            top = local[0]
            match_text = f"{top['name']}" + (
                f" ({top['part_number']})" if top.get("part_number") else ""
            )
            stock_bits = []
            if top.get("warehouse_qty"):
                stock_bits.append(f"Склад: {top['warehouse_qty']:g} шт")
            if top.get("price"):
                stock_bits.append(f"{top['price']:g} {top.get('currency') or 'RUB'}")
            stock_text = " · ".join(stock_bits) or "Под заказ"
            link_val = top.get("source_url") or ""
        elif web:
            top_w = web[0]
            match_text = f"[Веб] {top_w['title']}"
            stock_text = "Найдено в интернете"
            link_val = top_w["url"]
        else:
            match_text = "Нет точного совпадения"
            stock_text = "—"
            link_val = ""
        rows.append(
            {
                "stage": item["stage_label"],
                "recommended": item["tool_label"],
                "catalog_match": match_text,
                "stock": stock_text,
                "vc": item["recommended_vc"],
                "link": link_val,
            }
        )
    return {
        "title": f"Подбор инструмента: {req.surface_type} ({iso.group})",
        "columns": columns,
        "rows": rows,
    }
