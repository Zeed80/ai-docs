"""End-to-end VLM drawing analysis -> ГОСТ ЕСТД MK (Route Card) + OK (Operation Card) + tooling/equipment/fixtures.

Reads an attached engineering drawing image or PDF directly from MinIO storage,
extracts geometry/tolerances/roughness/material via the local Vision-Language Model
(merged with any existing digitized ``Drawing`` features in Postgres), and builds:
  1. Structured drawing passport (part name, designation, material, ISO 513 group,
     blank recommendation, overall dimensions, surfaces, GD&T & technical notes).
  2. Route Card (Маршрутная карта, ГОСТ 3.1118) with equipment, workholding
     fixtures (станочная оснастка), and measuring tools (КИП).
  3. Operation Card (Операционная карта, ГОСТ 3.1702) with transitions, cutting
     tools (matched against local catalogs + warehouse stock + optional web search),
     holders, and calculated spindle speed / feed guidance.
  4. Ready-to-publish ``route_card_report`` and ``operation_card_report`` tables
     for ``workspace.general``.
"""

from __future__ import annotations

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
    depth_mm: float | None = None
    width_mm: float | None = None
    length_mm: float | None = None
    roughness_ra: float | None = None
    tolerance: str | None = None
    thread_spec: str | None = None
    quantity: int = 1
    gdt_notes: str | None = None


class DrawingVisionAnalysis(BaseModel):
    part_name: str = "Деталь по чертежу"
    designation: str | None = None
    material: str | None = None
    hardness_hrc: float | None = None
    part_class: str = Field(
        default="rotational",
        description="rotational (вал/втулка/фланец/кольцо) | prismatic (корпус/плита/кронштейн) | sheet",
    )
    overall_length_mm: float | None = None
    overall_diameter_mm: float | None = None
    overall_width_mm: float | None = None
    overall_height_mm: float | None = None
    general_roughness_ra: float | None = None
    blank_recommendation: str | None = None
    technical_requirements: list[str] = Field(default_factory=list)
    surfaces: list[ExtractedSurface] = Field(default_factory=list)
    confidence: str = "medium"
    notes: str = ""


_DRAWING_VLM_PROMPT = """Ты — главный технолог машиностроительного производства (ЕСКД / ГОСТ ЕСТД).
Внимательно изучи изображение машиностроительного чертежа и извлеки ВСЕ видимые инженерные параметры в строгий JSON.

Верни ТОЛЬКО валидный JSON следующей структуры (без markdown-обёрток и лишнего текста):
{
  "part_name": "название детали (например: Вал ступенчатый / Втулка / Фланец / Корпус)",
  "designation": "обозначение из штампа или null",
  "material": "марка материала из штампа (например: Сталь 45, 40Х, 12Х18Н10Т, Д16Т) или null",
  "hardness_hrc": число твёрдости HRC из техтребований или null,
  "part_class": "rotational" (тело вращения: вал, втулка, фланец, ось, шкив) или "prismatic" (корпус, плита, кронштейн, планка) или "sheet",
  "overall_length_mm": число или null,
  "overall_diameter_mm": число или null,
  "overall_width_mm": число или null,
  "overall_height_mm": число или null,
  "general_roughness_ra": общая шероховатость Ra (в правом верхнем углу) или null,
  "blank_recommendation": "рекомендуемая заготовка с припуском (например: Круг Ø60 ГОСТ 2590, L=125 мм)",
  "technical_requirements": ["список видимых технических требований (термообработка, покрытие, неуказанные допуски)"],
  "surfaces": [
    {
      "name": "краткое название поверхности (например: Наружная шейка Ø40 h6, Отверстие сквозное Ø18 H7, Резьба M10x1.5, Паз шпоночный 8 мм)",
      "surface_type": "одно из: hole | blind_hole | through_hole | thread_internal | thread_external | plane | pocket | slot | groove | external_cylinder | internal_cylinder | chamfer",
      "diameter_mm": число или null,
      "depth_mm": число или null,
      "width_mm": число или null,
      "length_mm": число или null,
      "roughness_ra": число Ra (например 1.6, 3.2, 0.8) или null,
      "tolerance": "допуск/квалитет (H7, h6, ±0.05) или null",
      "thread_spec": "обозначение резьбы (M10x1.5, G1/2) или null",
      "quantity": целое число (по умолчанию 1),
      "gdt_notes": "допуск формы/расположения (биение, соосность, перпендикулярность) или null"
    }
  ],
  "confidence": "high" | "medium" | "low",
  "notes": "что видно чётко, а какие размеры/штамп нечитаемы и требуют уточнения"
}

Правила:
- Перечисли КАЖДУЮ видимую обрабатываемую поверхность (наружные ступени, торцы, отверстия, резьбы, канавки, пазы, фаски).
- Если размеры на скане читаются частично — укажи все, которые читаются, а нечитаемые отметь в notes. Не отказывайся от разбора!
- Если материал не указан на изображении, поставь null (не выдумывай).
"""


def _extract_json_block(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    # Strip markdown code fences if present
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


async def read_drawing_with_vlm(
    file_bytes: bytes,
    *,
    mime_type: str | None = None,
    file_name: str | None = None,
    user_hint: str | None = None,
) -> tuple[DrawingVisionAnalysis, str]:
    """Send drawing image(s) through ai_router (Strata / Ollama VLM) and parse engineering data."""
    import base64

    from app.ai.router import ai_router
    from app.ai.schemas import AIRequest, AITask

    is_pdf = (mime_type or "").lower().endswith("pdf") or (file_name or "").lower().endswith(".pdf")
    images = _pdf_to_png_pages(file_bytes, max_pages=2) if is_pdf else [file_bytes]
    if not images:
        return (
            DrawingVisionAnalysis(
                part_name=file_name or "Деталь по чертежу",
                confidence="low",
                notes="Не удалось растеризовать PDF для визуального анализа.",
            ),
            "none",
        )

    prompt = _DRAWING_VLM_PROMPT
    if user_hint and user_hint.strip():
        prompt += f"\n\nДополнительный контекст от пользователя: {user_hint.strip()[:500]}"

    images_b64 = [base64.b64encode(img).decode("ascii") for img in images]
    resp = await ai_router.run(
        AIRequest(
            task=AITask.DRAWING_ANALYSIS_VLM,
            prompt=prompt,
            images=images_b64,
            response_schema=DrawingVisionAnalysis,
            thinking=False,
            temperature=0.1,
            max_output_tokens=6144,
        )
    )
    model = str(getattr(resp, "model", None) or "vlm")
    if isinstance(getattr(resp, "data", None), DrawingVisionAnalysis):
        return resp.data, model
    if isinstance(getattr(resp, "data", None), dict) and resp.data:
        try:
            return DrawingVisionAnalysis.model_validate(resp.data), model
        except Exception:  # noqa: BLE001
            pass
    raw_text = (getattr(resp, "text", "") or "").strip()
    data = _extract_json_block(raw_text)
    if not data:
        return (
            DrawingVisionAnalysis(
                part_name=file_name or "Деталь по чертежу",
                confidence="low",
                notes=f"VLM вернула неструктурированный ответ: {raw_text[:400]}",
            ),
            model,
        )
    # Coerce invalid surface entries gracefully instead of failing the whole parse.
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
            part_name=str(data.get("part_name") or file_name or "Деталь по чертежу"),
            material=data.get("material"),
            surfaces=[ExtractedSurface(**s) for s in clean_surfaces],
            confidence="low",
            notes=str(data.get("notes") or ""),
        )
    return analysis, model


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
    db_resources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Build ГОСТ 3.1118 Route Card (МК), workholding fixtures, and measuring tools (КИП)."""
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

    def _pick_db_machine(keywords: tuple[str, ...], fallback: str) -> str:
        for res in db_resources:
            name = str(res.get("name") or "")
            low = name.lower()
            if any(k in low for k in keywords):
                return f"{name} (в парке предприятия)"
        return fallback

    route_card: list[dict[str, Any]] = []
    op_no = 5

    def _add_op(
        name: str,
        shop: str,
        equipment: str,
        fixtures: str,
        measuring: str,
        content: str,
    ) -> None:
        nonlocal op_no
        route_card.append(
            {
                "op_number": f"{op_no:03d}",
                "operation": name,
                "shop": shop,
                "equipment": equipment,
                "fixtures": fixtures,
                "measuring_tools": measuring,
                "content": content,
            }
        )
        op_no += 5

    # 005 Заготовительная
    blank_desc = analysis.blank_recommendation or (
        f"Пруток/круг Ø{int((analysis.overall_diameter_mm or 50) + 5)} мм, "
        f"L={int((analysis.overall_length_mm or 100) + 6)} мм ({analysis.material or 'уточнить марку'})"
        if pclass == "rotational"
        else f"Плита/прокат с припуском 3–5 мм на сторону ({analysis.material or 'уточнить марку'})"
    )
    _add_op(
        "Заготовительная",
        "Заготовительный участок",
        _pick_db_machine(
            ("ленточнопил", "пила", "отрез"), "Ленточнопильный станок (типа Bomar / Pilous / 8Г531)"
        ),
        "Тиски ленточнопильного станка, упор мерный",
        "Рулетка измерительная 2 м, штангенциркуль ШЦ-II-250",
        f"Отрезать заготовку: {blank_desc}. Зачистить торцы.",
    )

    # 010 Токарная ЧПУ
    if has_turning:
        long_shaft = (
            analysis.overall_length_mm
            and analysis.overall_diameter_mm
            and analysis.overall_length_mm / max(analysis.overall_diameter_mm, 1.0) >= 4
        )
        fix = (
            "3-кулачковый патрон (сырые/калёные кулачки) + вращающийся задний центр + люнет"
            if long_shaft
            else "3-кулачковый самоцентрирующий патрон (VDI30/VDI40 резцедержатель), мягкие кулачки на 2-й установ"
        )
        meas = "Штангенциркуль ШЦ-I-150 (0.05), микрометр МК 0-100 (0.01)"
        if has_tight_tol:
            meas += ", нутромер индикаторный НИ, калибр-пробка/скоба по допуску"
        if has_threads:
            meas += ", резьбовой калибр-кольцо/пробка"
        _add_op(
            "Токарная с ЧПУ",
            "Механический цех (ЧПУ)",
            _pick_db_machine(
                ("токар", "lathe", "16а20", "haas st", "dmg"),
                "Токарный обрабатывающий центр с ЧПУ (типа Haas ST-20Y / DMG CLX 350 / 16А20Ф3)",
            ),
            fix,
            meas,
            "Подрезка торцов, черновое и чистовое точение наружных/внутренних поверхностей, канавок, фасок, резьб (установ А и Б).",
        )

    # Фрезерная ЧПУ
    if has_milling or (has_holes and not has_turning):
        _add_op(
            "Фрезерная с ЧПУ",
            "Механический цех (ЧПУ)",
            _pick_db_machine(
                ("фрезер", "обрабатывающий центр", "haas vf", "dmg cmx", "mill"),
                "Вертикально-фрезерный ОЦ с ЧПУ 3/4 оси (типа Haas VF-2 / DMG CMX 600V)",
            ),
            "Тиски станочные прецизионные (с параллельками) / плита УСП с прихватами; оправки BT40/HSK-A63, цанговый патрон ER32",
            "Штангенциркуль ШЦ-I-150, глубиномер, концевые меры длины, индикатор ИРБ (выверка)",
            "Фрезерование плоскостей, уступов, карманов, пазов; сверление, развёртывание и резьбонарезание отверстий.",
        )

    # Сверлильно-резьбонарезная (если токарная без приводного инструмента, а отверстия вне оси есть)
    if has_turning and has_holes and not has_milling:
        _add_op(
            "Сверлильно-расточная",
            "Механический цех",
            _pick_db_machine(
                ("сверл", "расточ", "2н135", "фрезер"),
                "Вертикально-сверлильный / координатно-расточной станок или ОЦ с ЧПУ (с делительной головкой)",
            ),
            "Кондуктор / делительная головка УДГ-250 / призма с прихватами; патрон сверлильный / цанговый ER32",
            "Нутромер, калибр-пробка H7, резьбомер",
            "Сверление, зенкерование, развёртывание отверстий и нарезание резьб.",
        )

    # Термическая обработка
    if has_heat_treat:
        _add_op(
            "Термическая",
            "Термический участок",
            _pick_db_machine(
                ("печь", "терм", "твч"), "Камерная электропечь / установка ТВЧ + закалочный бак"
            ),
            "Приспособление для подвески/укладки в печь (исключение коробления)",
            "Твердомер Роквелла (HRC)",
            f"Термообработка до заданной твёрдости ({analysis.hardness_hrc or 'по ТТ чертежа'} HRC) и отпуск.",
        )

    # Шлифовальная
    if has_grinding:
        _add_op(
            "Шлифовальная",
            "Шлифовальный участок",
            _pick_db_machine(
                ("шлиф", "3у131", "3л722"),
                "Круглошлифовальный станок (типа 3У131 / Studer)"
                if pclass == "rotational"
                else "Плоскошлифовальный станок (типа 3Л722 / Okamoto)",
            ),
            "Центры упорные + хомутик поводковый"
            if pclass == "rotational"
            else "Магнитная плита плоскошлифовального станка",
            "Микрометр МК (0.001/0.01), профилометр Ra, скоба рычажная",
            "Чистовое шлифование точных поверхностей с Ra ≤ 0.8 мкм и прецизионными допусками.",
        )

    # Слесарная
    _add_op(
        "Слесарная",
        "Слесарный участок",
        "Верстак слесарный, пневмошлифмашинка",
        "Тиски слесарные с медными губками",
        "Лупа 4×, визуальный контроль",
        "Снятие заусенцев, притупление острых кромок 0.5×45°, промывка, консервация.",
    )

    # Контроль ОТК
    otk_meas = "Штангенциркуль, микрометр, калибры, индикатор биения на призмах"
    if any(s.roughness_ra is not None and s.roughness_ra <= 1.6 for s in surfaces):
        otk_meas += ", профилометр Ra"
    _add_op(
        "Контрольная (ОТК)",
        "ОТК",
        "Поверочная плита / КИМ (при жёстких GD&T)",
        "Призмы поверочные, стойка магнитная с индикатором ИЧ-10",
        otk_meas,
        "Окончательный контроль размеров, допусков формы/расположения и шероховатости по чертежу.",
    )

    # Collect consolidated fixtures & measuring equipment summary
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
            "Материал заготовки не считан со штампа — режимы рассчитаны по умолчанию для ISO P (Сталь 45); уточни марку стали."
        )
    if not db_resources:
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
