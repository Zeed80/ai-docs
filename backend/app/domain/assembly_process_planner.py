"""Assembly & Welded Assembly Technological Process Planner (ГОСТ 3.1707 / 3.1705 / 3.1123).

Synthesizes structured assembly routes from BOMs (and optional EngineeringAssembly / Drawings),
calculates fastener tightening torques M_зат, allocates 100% of BOM lines across operations,
and provides BOM-to-TP coverage verification.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BOM,
    BOMLine,
    ManufacturingOperation,
    ManufacturingProcessPlan,
    OperationAuxiliaryMaterial,
    OperationBomAllocation,
    OperationSetup,
    OperationToolingLink,
    OperationTransition,
)

# Standard tightening torque table M_зат (N·m) for metric bolts (strength class 8.8, dry/oiled avg)
_TORQUE_NM_CLASS_8_8: dict[int, float] = {
    4: 2.9,
    5: 5.9,
    6: 10.0,
    8: 24.0,
    10: 48.0,
    12: 83.0,
    14: 132.0,
    16: 205.0,
    18: 285.0,
    20: 400.0,
    22: 540.0,
    24: 690.0,
    27: 1010.0,
    30: 1370.0,
    36: 2380.0,
}


def estimate_fastener_torque_nm(description: str) -> float | None:
    """Extract metric thread diameter M4..M36 and estimate tightening torque in N·m."""
    m = re.search(r"[МM]\s*(\d{1,2})\b", description)
    if not m:
        return None
    d = int(m.group(1))
    base = _TORQUE_NM_CLASS_8_8.get(d)
    if base is None:
        return None
    if "10.9" in description:
        return round(base * 1.38, 1)
    if "12.9" in description:
        return round(base * 1.65, 1)
    if "5.8" in description:
        return round(base * 0.62, 1)
    return base


def _classify_bom_line(line: BOMLine) -> str:
    text = (line.description or "").lower()
    if any(
        k in text
        for k in ("болт", "винт", "шпильк", "гайк", "шайб", "шплинт", "заклёп", "заклеп", "саморез")
    ):
        return "fastener"
    if any(
        k in text
        for k in ("подшипник", "втулк", "манжет", "сальник", "кольцо уплотн", "штифт", "шпонк")
    ):
        return "press_fit"
    if any(
        k in text
        for k in (
            "проволок",
            "электрод",
            "краск",
            "эмаль",
            "грунт",
            "клей",
            "герметик",
            "смазк",
            "масло",
        )
    ):
        return "consumable"
    if any(k in text for k in ("сборка", "узел", "блок", "редуктор", "привод", "подсборка")):
        return "subassembly"
    if any(k in text for k in ("корпус", "рама", "станина", "основание", "плита баз", "каркас")):
        return "base_part"
    return "part"


async def generate_assembly_process_plan(
    db: AsyncSession,
    *,
    bom: BOM,
    is_welded: bool = False,
    batch_size: int = 10,
    created_by: str = "sveta",
    generate_child_part_plans: bool = False,
) -> dict[str, Any]:
    """Generate a full ГОСТ ЕСТД Assembly (or Welded Assembly) Process Plan from a BOM with 100% BOM allocation."""
    lines = sorted(list(bom.lines), key=lambda x: x.line_number)
    classified: dict[str, list[BOMLine]] = {
        "base_part": [],
        "part": [],
        "subassembly": [],
        "press_fit": [],
        "fastener": [],
        "consumable": [],
    }
    for ln in lines:
        classified[_classify_bom_line(ln)].append(ln)

    # Detect welded assembly automatically if not explicitly forced
    if not is_welded:
        joined = (
            " ".join((ln.description or "").lower() for ln in lines)
            + " "
            + (bom.product_name or "").lower()
        )
        if any(k in joined for k in ("сварн", "рама", "каркас", "св-08", "сварк")):
            is_welded = True

    plan_scope = "welded_assembly" if is_welded else "assembly"
    plan = ManufacturingProcessPlan(
        bom_id=bom.id,
        document_id=bom.document_id,
        product_name=bom.product_name,
        product_code=bom.product_code,
        version=bom.version or "1.0",
        status="draft",
        standard_system="ЕСТД",
        tp_type="единичный" if batch_size < 10 else "типовой",
        plan_scope=plan_scope,
        estd_litera="П",
        batch_size_default=batch_size,
        material="Сборочная единица по спецификации",
        blank_type="Комплект деталей и стандартных изделий по КК (ГОСТ 3.1123)",
        route_summary=(
            "Комплектование → Сборка под сварку → Сварка → Зачистка → Контроль швов → Окраска → ОТК → Упаковка"
            if is_welded
            else "Комплектование → Прессовая/узловая сборка → Общая сборка → Регулировка и испытания → Окраска → ОТК → Упаковка"
        ),
        created_by=created_by,
        signoffs={
            "developed_by": created_by,
            "org_name": "Предприятие",
        },
    )
    db.add(plan)
    await db.flush()

    created_ops: list[ManufacturingOperation] = []
    op_seq = 5

    async def _add_operation(
        *,
        name: str,
        op_type: str,
        gost_code: str,
        dept: str,
        prof_code: str,
        prof_name: str,
        grade: int,
        setup_desc: str,
        basing_desc: str,
        transitions: list[dict[str, Any]],
        to_min: float,
        tv_min: float,
        tpz_min: float,
        control_req: str,
        bom_items: list[BOMLine] | None = None,
        aux_materials: list[dict[str, Any]] | None = None,
        tooling: list[dict[str, Any]] | None = None,
    ) -> ManufacturingOperation:
        nonlocal op_seq
        tob = round(to_min * 0.06, 2)
        totd = round(to_min * 0.04, 2)
        tsht = round(to_min + tv_min + tob + totd, 2)
        tsht_k = round(tsht + tpz_min / max(batch_size, 1), 2)

        op = ManufacturingOperation(
            process_plan_id=plan.id,
            sequence_no=op_seq,
            operation_code=f"{op_seq:03d}",
            gost_operation_code=gost_code,
            name=name,
            operation_type=op_type,
            department_code=dept,
            profession_code=prof_code,
            profession_name=prof_name,
            worker_grade=grade,
            workers_count=1,
            setup_description=setup_desc,
            transition_text="\n".join(f"{i + 1}. {t['text']}" for i, t in enumerate(transitions)),
            control_requirements=control_req,
            to_minutes=to_min,
            tv_minutes=tv_min,
            tob_minutes=tob,
            totd_minutes=totd,
            tsht_minutes=tsht,
            tpz_minutes=tpz_min,
            tsht_k_minutes=tsht_k,
            setup_minutes=tpz_min,
            machine_minutes=to_min,
            labor_minutes=tsht_k,
        )
        db.add(op)
        await db.flush()

        setup = OperationSetup(
            process_plan_id=plan.id,
            operation_id=op.id,
            setup_code="А",
            sequence_no=1,
            basing_description=basing_desc,
            deprived_dof_scheme="3-2-1",
            fixture_name_override=setup_desc,
        )
        db.add(setup)
        await db.flush()

        for idx, t in enumerate(transitions, start=1):
            db.add(
                OperationTransition(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    setup_id=setup.id,
                    transition_no=idx,
                    transition_kind=t.get("kind", "main"),
                    text=t["text"],
                    operational_dimension_text=t.get("dim"),
                    cutting_or_process_modes=t.get("modes"),
                    to_minutes=t.get("to_min"),
                )
            )

        for ln in bom_items or []:
            torque = (
                estimate_fastener_torque_nm(ln.description or "")
                if _classify_bom_line(ln) == "fastener"
                else None
            )
            db.add(
                OperationBomAllocation(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    bom_line_id=ln.id,
                    position_label=ln.position or str(ln.line_number),
                    component_designation=ln.reference_designator,
                    component_name=ln.description,
                    quantity_allocated=float(ln.quantity or 1.0),
                    unit=ln.unit or "шт.",
                    fastening_torque_nm=torque,
                    thread_locker_spec="Анаэробный фиксатор средней прочности (типа Анатерм-6У)"
                    if torque and torque >= 20
                    else None,
                )
            )

        for aux in aux_materials or []:
            db.add(
                OperationAuxiliaryMaterial(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    name=aux["name"],
                    gost_or_brand=aux.get("gost"),
                    category=aux.get("category", "other"),
                    norm_qty_per_unit=aux.get("qty", 0.1),
                    unit=aux.get("unit", "кг"),
                    unit_price_rub=aux.get("price", 350.0),
                )
            )

        for tl in tooling or []:
            db.add(
                OperationToolingLink(
                    process_plan_id=plan.id,
                    operation_id=op.id,
                    role=tl.get("role", "assembly_tool"),
                    display_name=tl["name"],
                    iso_or_gost_code=tl.get("code"),
                    required_qty_per_batch=1.0,
                    available_qty=1.0,
                    provision_status=tl.get("status", "in_stock"),
                    estimated_cost_rub=tl.get("cost"),
                )
            )

        op_seq += 5
        created_ops.append(op)
        return op

    # 005 Комплектовочная (all consumables / packaging prep, base part readiness)
    await _add_operation(
        name="Комплектовочная (подбор и расконсервация по КК)",
        op_type="blank_preparation",
        gost_code="0110",
        dept="Ц04",
        prof_code="12827",
        prof_name="Комплектовщик изделий и инструмента",
        grade=3,
        setup_desc="Сборочный стеллаж, тара комплектовочная",
        basing_desc="Укладка деталей в комплектовочную тару по позициям КК ГОСТ 3.1123",
        transitions=[
            {
                "text": "Подобрать комплектующие, детали и крепёж согласно Комплектовочной карте (КК).",
                "kind": "main",
                "to_min": 4.0,
            },
            {
                "text": "Проверить наличие штампов ОТК на собственных деталях и паспортов на покупные изделия.",
                "kind": "control",
                "to_min": 2.0,
            },
            {
                "text": "Удалить консервационную смазку, промыть и просушить посадочные поверхности.",
                "kind": "auxiliary",
                "to_min": 3.0,
            },
        ],
        to_min=9.0,
        tv_min=2.0,
        tpz_min=10.0,
        control_req="100% проверка комплектности по КК и отсутствия забоин/коррозии.",
        bom_items=classified["consumable"],
        aux_materials=[
            {
                "name": "Обезжириватель Нефрас С2-80/120",
                "gost": "ТУ 38.401-67-108",
                "category": "solvent",
                "qty": 0.15,
                "unit": "л",
                "price": 180.0,
            },
            {
                "name": "Ветошь обтирочная х/б",
                "gost": "ГОСТ 4643-75",
                "category": "other",
                "qty": 0.1,
                "unit": "кг",
                "price": 140.0,
            },
        ],
    )

    if is_welded:
        weld_parts = classified["base_part"] + classified["part"]
        await _add_operation(
            name="Слесарно-сборочная под сварку (сборка в стапеле на прихватках)",
            op_type="assembly",
            gost_code="5110",
            dept="Ц03",
            prof_code="18466",
            prof_name="Слесарь по сборке металлоконструкций",
            grade=4,
            setup_desc="Сварочно-сборочный стол D28 с базовыми угольниками и струбцинами",
            basing_desc="Базирование базовой детали на плите стапеля (3-2-1), фиксация привариваемых элементов",
            transitions=[
                {
                    "text": "Установить базовую деталь на сборочно-сварочный стол и зафиксировать прижимами.",
                    "kind": "auxiliary",
                    "to_min": 4.0,
                },
                {
                    "text": "Установить привариваемые детали по размерам сборочного чертежа, выдержать зазоры 0,5–1,5 мм.",
                    "kind": "main",
                    "to_min": 8.0,
                },
                {
                    "text": "Выполнить прихватки длиной 10–15 мм с шагом 80–120 мм, проверить геометрию и диагонали.",
                    "kind": "main",
                    "to_min": 6.0,
                },
            ],
            to_min=18.0,
            tv_min=4.0,
            tpz_min=20.0,
            control_req="Контроль перпендикулярности, габаритов и диагоналей (разница ≤ 1,5 мм).",
            bom_items=weld_parts,
            tooling=[
                {
                    "role": "workholding",
                    "name": "Сварочный стол D28 + струбцины",
                    "code": "FIX-WELD-TBL",
                },
                {
                    "role": "measuring",
                    "name": "Угольник поверочный УП-400, рулетка 5 м",
                    "code": "ГОСТ 3749",
                },
            ],
        )

        await _add_operation(
            name="Сварочная полуавтоматическая (MIG/MAG ГОСТ 14771)",
            op_type="welding",
            gost_code="1010",
            dept="Ц03",
            prof_code="19906",
            prof_name="Электрогазосварщик",
            grade=5,
            setup_desc="Сварочный пост MIG/MAG 350 А, кантователь",
            basing_desc="Сварка в нижнем положении с переворотом в кантователе",
            transitions=[
                {
                    "text": "Выполнить сварные швы по сборочному чертежу в обратноступенчатом порядке для исключения коробления.",
                    "kind": "main",
                    "dim": "Катет K=5…6 мм по ГОСТ 14771",
                    "modes": {
                        "weld_current_a": 190,
                        "weld_voltage_v": 23.5,
                        "weld_cathetus_mm": 5.0,
                    },
                    "to_min": 22.0,
                },
                {
                    "text": "Заварить кратеры, очистить швы металлической щёткой и отбить брызги.",
                    "kind": "auxiliary",
                    "to_min": 5.0,
                },
            ],
            to_min=27.0,
            tv_min=5.0,
            tpz_min=15.0,
            control_req="ВИК 100% сварных швов шаблоном УШС-3 (отсутствие трещин, непроваров, подрезов > 0,5 мм).",
            aux_materials=[
                {
                    "name": "Проволока сварочная Св-08Г2С Ø1.2 мм",
                    "gost": "ГОСТ 2246-70",
                    "category": "welding_wire",
                    "qty": 0.45,
                    "unit": "кг",
                    "price": 290.0,
                },
                {
                    "name": "Сварочная газовая смесь Ar 82% + CO2 18%",
                    "gost": "ГОСТ Р ИСО 14175",
                    "category": "shielding_gas",
                    "qty": 0.35,
                    "unit": "м³",
                    "price": 420.0,
                },
            ],
            tooling=[
                {
                    "role": "measuring",
                    "name": "Универсальный шаблон сварщика УШС-3",
                    "code": "KIP-USH-3",
                },
            ],
        )

        await _add_operation(
            name="Контроль сварных соединений (ВИК / УЗК)",
            op_type="quality_control",
            gost_code="0910",
            dept="ОТК",
            prof_code="12965",
            prof_name="Контролёр сварочных работ",
            grade=5,
            setup_desc="Поверочная плита / участок НК",
            basing_desc="Свободная установка на поверочной плите",
            transitions=[
                {
                    "text": "Провести 100% визуально-измерительный контроль швов (ВИК) шаблоном УШС-3.",
                    "kind": "control",
                    "to_min": 6.0,
                },
                {
                    "text": "Проверить коробление базовых поверхностей щупом на поверочной плите.",
                    "kind": "control",
                    "to_min": 4.0,
                },
            ],
            to_min=10.0,
            tv_min=2.0,
            tpz_min=10.0,
            control_req="Швы соответствуют ГОСТ 14771; отклонение плоскостности ≤ допуска КД.",
        )

    # Press-fit / bearing installation (if present)
    if classified["press_fit"]:
        await _add_operation(
            name="Прессовая / тепловая сборка (подшипники, втулки, штифты)",
            op_type="assembly",
            gost_code="5120",
            dept="Ц04",
            prof_code="18466",
            prof_name="Слесарь механосборочных работ",
            grade=4,
            setup_desc="Гидравлический пресс 40 т, индукционный нагреватель подшипников",
            basing_desc="Установка базовой детали на опорную плиту пресса соосно оправке",
            transitions=[
                {
                    "text": "Проверить посадочные диаметры и нанести тонкий слой монтажного масла.",
                    "kind": "auxiliary",
                    "to_min": 2.0,
                },
                {
                    "text": "Запрессовать подшипники/втулки через монтажную оправку до упора в бурт без перекоса (при натяге нагреть до 95–105 °C).",
                    "kind": "main",
                    "to_min": 8.0,
                },
                {
                    "text": "Проверить лёгкость вращения подшипников и отсутствие заеданий.",
                    "kind": "control",
                    "to_min": 2.0,
                },
            ],
            to_min=12.0,
            tv_min=3.0,
            tpz_min=15.0,
            control_req="Посадка до упора в бурт, щуп 0,03 мм не проходит; вращение плавное.",
            bom_items=classified["press_fit"],
        )

    # Main mechanical assembly (subassemblies + remaining parts + fasteners with torque)
    main_assy_items = (
        classified["subassembly"] + classified["fastener"]
        if is_welded
        else classified["base_part"]
        + classified["part"]
        + classified["subassembly"]
        + classified["fastener"]
    )
    fastener_notes = []
    for f in classified["fastener"]:
        t_nm = estimate_fastener_torque_nm(f.description or "")
        if t_nm:
            fastener_notes.append(f"{f.description}: Mзат={t_nm} Н·м")

    if main_assy_items or not is_welded:
        transitions_assy: list[dict[str, Any]] = [
            {
                "text": "Установить базовую деталь (корпус/раму) на сборочный стенд.",
                "kind": "auxiliary",
                "to_min": 3.0,
            },
            {
                "text": "Установить сопрягаемые детали и подсборки согласно сборочному чертежу, выставить соосность и зазоры.",
                "kind": "main",
                "to_min": 14.0,
            },
        ]
        if classified["fastener"]:
            torque_summary = "; ".join(fastener_notes[:4]) if fastener_notes else "по ГОСТ / КД"
            transitions_assy.append(
                {
                    "text": f"Установить крепёжные изделия и выполнить равномерную затяжку крест-накрест динамометрическим ключом ({torque_summary}).",
                    "kind": "main",
                    "dim": torque_summary[:180],
                    "to_min": 9.0,
                }
            )
        await _add_operation(
            name="Слесарно-сборочная (общая сборка узла, ГОСТ 3.1707)",
            op_type="assembly",
            gost_code="5100",
            dept="Ц04",
            prof_code="18466",
            prof_name="Слесарь механосборочных работ",
            grade=4,
            setup_desc="Сборочный стенд СТ-СБ-40, комплект сборочного инструмента",
            basing_desc="Базирование по установочным поверхностям базовой детали",
            transitions=transitions_assy,
            to_min=26.0,
            tv_min=5.0,
            tpz_min=15.0,
            control_req="Контроль моментов затяжки, комплектности крепежа и плавности работы механизмов.",
            bom_items=main_assy_items,
            tooling=[
                {
                    "role": "measuring",
                    "name": "Ключ динамометрический предельный 40–200 Н·м",
                    "code": "KIP-TORQUE-200",
                },
            ],
        )

    # Painting / Coating
    await _add_operation(
        name="Окрасочная (обезжиривание, грунтование, нанесение ЛКП ГОСТ 9.032)",
        op_type="painting",
        gost_code="0610",
        dept="Ц04",
        prof_code="13450",
        prof_name="Маляр по металлу",
        grade=4,
        setup_desc="Окрасочно-сушильная камера КПН-3000",
        basing_desc="Подвеска изделия на технологические отверстия с защитой посадочных поверхностей",
        transitions=[
            {
                "text": "Закрыть резьбовые и посадочные поверхности заглушками, обезжирить наружные поверхности.",
                "kind": "auxiliary",
                "to_min": 5.0,
            },
            {
                "text": "Нанести грунт-эмаль в 2 слоя (толщина сухой плёнки 60–80 мкм) и высушить при 80 °C.",
                "kind": "main",
                "to_min": 12.0,
            },
        ],
        to_min=17.0,
        tv_min=4.0,
        tpz_min=15.0,
        control_req="Толщина покрытия 60–80 мкм (толщиномер), отсутствие подтёков и непрокрасов.",
        aux_materials=[
            {
                "name": "Грунт-эмаль полиуретановая по металлу",
                "gost": "ГОСТ 9.032",
                "category": "paint_coating",
                "qty": 0.35,
                "unit": "кг",
                "price": 890.0,
            },
        ],
    )

    # Final QC & Packaging
    await _add_operation(
        name="Контрольная приёмо-сдаточная (ПСИ ОТК), маркировка и упаковка",
        op_type="quality_control",
        gost_code="0900",
        dept="ОТК",
        prof_code="12965",
        prof_name="Контролёр ОТК",
        grade=5,
        setup_desc="Стенд приёмо-сдаточных испытаний ОТК, участок упаковки",
        basing_desc="Проверка на поверочной плите / испытательном стенде",
        transitions=[
            {
                "text": "Проверить габаритные, установочные и присоединительные размеры по сборочному чертежу.",
                "kind": "control",
                "to_min": 8.0,
            },
            {
                "text": "Провести контрольную обкатку / проверку функционирования, нанести маркировку (шильдик) и штамп ОТК.",
                "kind": "main",
                "to_min": 6.0,
            },
            {
                "text": "Выполнить консервацию неокрашенных поверхностей (ГОСТ 9.014) и упаковать с паспортом изделия.",
                "kind": "auxiliary",
                "to_min": 5.0,
            },
        ],
        to_min=19.0,
        tv_min=3.0,
        tpz_min=10.0,
        control_req="100% соответствие КД и ТУ; оформление паспорта качества и клейма ОТК.",
    )

    plan.total_norm_minutes = round(sum(o.tsht_k_minutes or 0.0 for o in created_ops), 2)

    child_plan_ids: list[str] = []
    if generate_child_part_plans:
        for ln in classified["base_part"] + classified["part"]:
            child = ManufacturingProcessPlan(
                parent_plan_id=plan.id,
                bom_id=bom.id,
                product_name=ln.description,
                product_code=ln.reference_designator
                or f"{bom.product_code or 'СБ'}.{ln.position or ln.line_number}",
                version="1.0",
                status="draft",
                standard_system="ЕСТД",
                plan_scope="part",
                estd_litera="П",
                batch_size_default=int(max(1, batch_size * (ln.quantity or 1))),
                created_by=created_by,
                route_summary="Черновик ТП детали из состава сборочной единицы",
            )
            db.add(child)
            await db.flush()
            child_plan_ids.append(str(child.id))

    await db.flush()
    coverage = await check_bom_allocation_coverage(db, plan.id)
    return {
        "process_plan_id": str(plan.id),
        "plan_scope": plan.plan_scope,
        "operations_created": len(created_ops),
        "child_plans_created": child_plan_ids,
        "bom_coverage": coverage,
    }


async def check_bom_allocation_coverage(
    db: AsyncSession,
    plan_id: uuid.UUID,
) -> dict[str, Any]:
    """Verify 100% allocation of BOM lines across assembly process operations."""
    plan = await db.get(ManufacturingProcessPlan, plan_id)
    if not plan or not plan.bom_id:
        return {"has_bom": False, "coverage_pct": 100.0, "is_complete": True, "items": []}

    bom_lines = (
        (
            await db.execute(
                select(BOMLine).where(BOMLine.bom_id == plan.bom_id).order_by(BOMLine.line_number)
            )
        )
        .scalars()
        .all()
    )
    allocs = (
        (
            await db.execute(
                select(OperationBomAllocation).where(
                    OperationBomAllocation.process_plan_id == plan_id
                )
            )
        )
        .scalars()
        .all()
    )

    allocated_by_line: dict[uuid.UUID, float] = {}
    for a in allocs:
        if a.bom_line_id:
            allocated_by_line[a.bom_line_id] = allocated_by_line.get(a.bom_line_id, 0.0) + float(
                a.quantity_allocated or 0.0
            )

    rows: list[dict[str, Any]] = []
    complete_count = 0
    for ln in bom_lines:
        req = float(ln.quantity or 0.0)
        got = round(allocated_by_line.get(ln.id, 0.0), 4)
        delta = round(got - req, 4)
        if abs(delta) < 1e-4:
            status = "ok"
            complete_count += 1
        elif delta < 0:
            status = "under_allocated"
        else:
            status = "over_allocated"
        rows.append(
            {
                "bom_line_id": str(ln.id),
                "line_number": ln.line_number,
                "position": ln.position or str(ln.line_number),
                "description": ln.description,
                "unit": ln.unit,
                "required_qty": req,
                "allocated_qty": got,
                "delta": delta,
                "status": status,
            }
        )

    total = len(bom_lines)
    pct = round((complete_count / total) * 100.0, 1) if total > 0 else 100.0
    return {
        "has_bom": True,
        "bom_id": str(plan.bom_id),
        "total_lines": total,
        "complete_lines": complete_count,
        "coverage_pct": pct,
        "is_complete": total == complete_count,
        "items": rows,
    }
