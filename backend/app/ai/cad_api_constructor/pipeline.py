"""End-to-end Hermes-style CAD API reconstruction pipeline on headless FreeCAD."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.ai.cad_api_constructor.builder import (
    CadApiBuildResult,
    CadApiScriptError,
    execute_cad_api_script,
    extract_python_code,
    rebuild_compat_spec_from_result,
)
from app.ai.cad_api_constructor.inspection import (
    evaluate_brep_dimension_coverage,
    evaluate_unified_kernel_coverage,
    is_z_rotational_part,
    render_model_inspection_panel,
    render_orthographic_audit_panel,
    summarize_kernel_brep,
)
from app.ai.cad_ir.feature_tree import FeatureTreeCandidate

logger = structlog.get_logger(__name__)

_ROTATED_READ_PROMPT = """Ты — инженер-конструктор. Перед тобой чертёж, повёрнутый на 90° по часовой стрелке, чтобы ВСЕ вертикальные размеры ГОСТ (диаметры Ø на торцах валов/втулок и вертикальные высоты) читались ГОРИЗОНТАЛЬНО слева направо!
Выпиши кратко и ТОЧНО:
1. Ориентация исходного листа (проверяй ТОЛЬКО таблицу основной надписи ГОСТ — штамп 185×55 мм с графами «Разраб.», «Пров.», «Масштаб», «Масса»):
   - Если таблица основной надписи (штамп) на ЭТОЙ повёрнутой картинке стоит ПРЯМО и ГОРИЗОНТАЛЬНО в ПРАВОМ НИЖНЕМ углу (то есть исходный скан был повёрнут боком на 90° против часовой стрелки), напиши строго `SHEET_ROTATION_NEEDED: 90_CW`.
   - Если таблица основной надписи (штамп) на ЭТОЙ повёрнутой картинке стоит ГОРИЗОНТАЛЬНО ВВЕРХ НОГАМИ в ЛЕВОМ ВЕРХНЕМ углу (то есть исходный скан был повёрнут на 90° по часовой стрелке), напиши строго `SHEET_ROTATION_NEEDED: 90_CCW`.
   - Во всех остальных случаях (если штамп на ЭТОЙ повёрнутой картинке стоит ВЕРТИКАЛЬНО вдоль левого или правого края — значит исходный лист уже стоял правильно!) напиши строго `SHEET_ROTATION_NEEDED: NONE`.
2. Если это 2D-схема (электрическая, гидравлическая, P&ID) — напиши `SHEET_KIND: scheme`.
3. Если на листе показан РОВНО ОДИН плоский вид не-тела-вращения (нет второго вида, нет разреза, нет толщины `s...` и нет глубины по 3-й оси — например сварной кронштейн только спереди) — напиши `UNDERDETERMINED_SINGLE_VIEW: yes`. Иначе `UNDERDETERMINED_SINGLE_VIEW: no`.
4. Выпиши ВСЕ размеры, которые на этой повёрнутой картинке стоят ГОРИЗОНТАЛЬНО слева направо (особенно диаметры `Ø...` на левом и правом краю детали, допуски `h6/H7/js7`, внутренние диаметры, вертикальные высоты и т.п.) цифра в цифру, без повторов."""

ZONE_READING_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "sheet_kind": {
            "type": "string",
            "enum": ["detail", "assembly", "scheme"],
        },
        "title_block_notes": {"type": "string"},
        "views_notes": {"type": "string"},
        "technical_requirements": {
            "type": "array",
            "items": {"type": "string"},
        },
        "labels": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "text": {"type": "string"},
                    "bbox_in_zone": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                    },
                    "view_hint": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": [
                            "diameter",
                            "radius",
                            "thread",
                            "linear",
                            "chamfer",
                            "angle",
                            "roughness",
                            "tolerance",
                            "note",
                        ],
                    },
                },
                "required": ["text", "bbox_in_zone", "view_hint", "kind"],
            },
        },
    },
    "required": [
        "sheet_kind",
        "title_block_notes",
        "views_notes",
        "technical_requirements",
        "labels",
    ],
}

_ZONE_READ_PROMPT = """Ты — инженер-конструктор. Перед тобой фрагмент технического чертежа в высоком разрешении.
Сделай ДОСЛОВНУЮ структурную выписку всех видимых на фрагменте обозначений и размеров с координатами на фрагменте и верни СТРОГО валидный JSON по схеме:
- `sheet_kind`: `"detail"` (чертёж одной детали), `"assembly"` (сборочный чертёж с позициями/несколькими деталями) или `"scheme"` (2D-схема или учебный чертёж с буквенными размерами без чисел).
- `title_block_notes`: штамп ГОСТ 2.104 (название, обозначение, материал, масса, масштаб, формат — только если виден; помни: `Масштаб` содержит двоеточие `1:1`/`1:2`/`2:1`, а `Масса` стоит слева от масштаба).
- `views_notes`: какие виды, разрезы (`А-А`, `Б-Б`), сечения и выносные элементы видны на фрагменте.
- `technical_requirements`: список реально видимых нумерованных пунктов Технических требований дословно (иначе `[]`).
- `labels`: массив всех видимых размеров и обозначений; для каждой надписи укажи:
  * `text`: дословный текст (`Ø6,5g6`, `M12x1,5`, `R1,6`, `4 отв. Ø10`, `2×45°`, `Ra 1,6` — внимательно проверяй десятичную запятую и `H`/`h`!);
  * `bbox_in_zone`: рамка надписи `[x0, y0, x1, y1]` в нормированных координатах `0..1000` относительно ЭТОГО фрагмента (левый верх `[0,0]`, правый низ `[1000,1000]`);
  * `view_hint`: к какому виду/разрезу и месту относится (`главный вид OUTER`, `разрез А-А BORE`, `вид сверху CROSS`, `штамп` и т.п.);
  * `kind`: строго одно из `diameter`, `radius`, `thread`, `linear`, `chamfer`, `angle`, `roughness`, `tolerance`, `note`.
Ничего не выдумывай и не повторяй одинаковые записи. Верни ТОЛЬКО JSON."""

_CAD_API_CHEATSHEET = """ДОСТУПНЫЙ API `cad` (Python + `math`, уже создан объект `cad = CadBuilder()`):
Поддерживаются обычные Python-функции (`def ...`), циклы `for`/`while`, `try/except`, генераторы списков и переменные.
- `cad.set_part(name="...", designation=None, material=None, scale=None, archetype="rotation"|"plate"|"prismatic"|"weldment"|"sheet_metal"|"assembly", default_roughness=None, mass_kg=None, sheet_format=None, assumptions=None)`
- `cad.note_assumption(parameter="thickness_mm", assumed_mm=10.0, reason="один вид без толщины")` — вызывай ТОЛЬКО для размеров/координат, которых ВООБЩЕ НЕТ ни на одном виде чертежа и которые пришлось оценить (например, толщину на однопроекционном листе без `s...`). НЕ пиши сюда комментарии к прочитанным с чертежа размерам!
- `cad.refuse(reason="...")` — ТОЛЬКО если это 2D-схема или на чертеже ровно ОДИН плоский вид без второго вида/разреза и без указанной толщины/глубины (3D принципиально неопределимо).

1) УНИВЕРСАЛЬНЫЙ CSG В ГЛОБАЛЬНЫХ КООРДИНАТАХ (мм) — ДЛЯ КОРПУСОВ, ЛИТЫХ ДЕТАЛЕЙ, ФЛАНЦЕВ, КРОНШТЕЙНОВ, ПАТРУБКОВ ПО РАЗНЫМ ОСЯМ X/Y/Z:
   Правило: первый вызов с `op="add"` создаёт тело `body_index=0`; все последующие `op="add"` (fuse), `op="cut"` (вырез) и `op="common"` (пересечение двух ортогональных профилей!) исполняются СТРОГО В ПОРЯДКЕ ВЫЗОВА (вырез или пересечение до создания тела запрещены). Сложные корпуса могут содержать десятки и сотни операций — не удаляй стенки, полости, фланцы и отверстия ради экономии примитивов!
- `cad.box(size_x_mm, size_y_mm, size_z_mm, base=(0,0,0), centered=False, op="add"|"cut"|"common", body_index=0)` — параллелепипед (`centered=True`: `base` — центр по всем 3 осям; `centered=False`: минимальный угол; имена строго `size_x_mm/size_y_mm/size_z_mm`).
- `cad.cylinder(diameter_mm, height_mm, base=(0,0,0), direction=(0,0,1), op="add"|"cut"|"common", bore_diameter_mm=None, body_index=0)` — цилиндр от точки `base` вдоль вектора `direction` (например `(1,0,0)` вдоль +X, `(0,1,0)` вдоль +Y, `(0,0,1)` вдоль +Z или наклонный вектор).
- `cad.cone(diameter1_mm, diameter2_mm, height_mm, base=(0,0,0), direction=(0,0,1), op="add"|"cut"|"common", body_index=0)` — усечённый или полный конус от `base` вдоль `direction`.
- `cad.revolve(profile_rz=[(r0,z0), (r1,z1), ...], base=(0,0,0), direction=(0,0,1), op="add"|"cut"|"common", bore_rz=None, body_index=0)` — тело вращения вдоль произвольной оси `direction` из `base`.
- `cad.prism(points=[(u0,v0), ...], span=(lo, hi), plane="XY"|"YZ"|"XZ", op="add"|"cut"|"common", body_index=0)` (или `depth_mm=..., offset_mm=0.0, centered=False`) — выдавливание 2D-контура:
  * **ПРЕДПОЧТИТЕЛЬНО задавай `span=(min_mm, max_mm)`** — это строго и без ошибок со знаком задаёт диапазон по перпендикулярной оси:
    - `plane="XY", span=(z0, z1)` — контур `(x, y)` от `z=z0` до `z=z1`;
    - `plane="YZ", span=(x0, x1)` — контур `(y, z)` от `x=x0` до `x=x1` (идеально для выдавливания ступенчатого поперечного сечения корпуса с вида с торца / Вида А!);
    - `plane="XZ", span=(y0, y1)` — контур `(x, z)` от `y=y0` до `y=y1` (идеально для боковых стенок, рёбер жёсткости и пересечения `op="common"` с главным видом!).
  * Для дуг и скруглённых углов используй `cad.arc_points(cx, cy, r, start_deg, end_deg, steps=16)`.
- `cad.cut_cylinder(diameter_mm, depth_mm, position_mm=[x,y,z], axis="z"|"x"|"y")` — цилиндрический вырез (позиция строго `position_mm`).

2) ТЕЛА ВРАЩЕНИЯ (валы, шпиндели, втулки, фланцы, зубчатые колёса; ось вращения +Z от z=0 слева направо):
- `cad.revolve_steps(outer=[{"d": 60, "l": 18, "tolerance": "h6", "roughness": "Ra 1,6"}, {"d": 45, "l": 20, "thread": "M45x1,5", "pitch": 1.5}, (d, L), (d_start, L, d_end)], bore=[{"d": 32, "l": 40, "taper": "7:24", "expanding": False}, {"d": 28, "l": 50, "tolerance": "H7"}], bore_start_mm=0.0, bore_from="left"|"right", body_index=0, placement=None)`
- `cad.revolve_profile(outer_rz=[(r0, z0), (r1, z1), ...], bore_rz=[(rb0, zb0), ...], bore_runs=None, body_index=0, placement=None)`
- `cad.keyway(axial_start_mm, length_mm, width_mm, depth_mm, angle_deg=0.0, end_type="closed", tolerance=None, roughness=None)` — наружный шпоночный паз.
- `cad.internal_keyway(width_mm, bore_height_mm=None, depth_mm=None, axial_start_mm=0.0, length_mm=None, angle_deg=0.0, tolerance=None)` — внутренний шпоночный паз (`bore_height_mm = d + t2`).
- `cad.woodruff_keyway(axial_center_mm, width_mm, depth_mm, cutter_radius_mm=None, cutter_diameter_mm=None, angle_deg=0.0, tolerance=None)` — сегментный шпоночный паз.
- `cad.gear_teeth(module_mm, teeth, width_mm=None, axial_start_mm=0.0, pitch_diameter_mm=None, tip_diameter_mm=None)` — зубья цилиндрического колеса.
- `cad.splines(count, inner_diameter_mm, outer_diameter_mm, width_mm, axial_start_mm, length_mm, internal=False)` — прямобочные шлицы (`D-z×d×D×b`).
- `cad.flats(axial_start_mm, length_mm, across_flats_mm=None, flat_distance_mm=None, count=2, start_angle_deg=0.0)` — лыски/шестигранник.
- `cad.groove(axial_z_mm, width_mm, depth_mm=None, root_diameter_mm=None, internal=False, tolerance=None, roughness=None)` — кольцевая проточка/канавка.
- `cad.face_groove(outer_diameter_mm, inner_diameter_mm, depth_mm, from_face="zmin"|"zmax")` — торцевая выточка.
- `cad.cross_hole(diameter_mm, axial_z_mm, count=1, angle_deg=0.0, spacing_deg=None, through=True, depth_mm=None, single_wall=False, counterbore_diameter_mm=None, counterbore_depth_mm=None, inner_counterbore_diameter_mm=None, inner_counterbore_depth_mm=None, tolerance=None)` — радиальные отверстия в стенке цилиндра.
- `cad.bolt_circle(count, pcd_mm, hole_diameter_mm, through=True, depth_mm=None, start_angle_deg=0.0, spacing_deg=None, from_face="zmax"|"zmin", entry_offset_mm=0.0, thread=None, pitch_mm=None, inclination_deg=None, radial_direction="outward"|"inward", tolerance=None)` — осевые отверстия параллельно Z по окружности центров `pcd_mm`.
- `cad.thread(spec, diameter_mm, length_mm, axial_start_mm=0.0, pitch_mm=None, internal=False, tolerance=None)`

3) ПЛИТЫ, ЛИСТОВЫЕ ДЕТАЛИ, ЛОКАЛЬНЫЕ ОПЕРАЦИИ И ПОРЯДОК:
- `cad.extrude_box(width_mm, height_mm, depth_mm, corner_radius_mm=None, centered=False, body_index=0, placement=None)`
- `cad.extrude_cylinder(diameter_mm, depth_mm, bore_diameter_mm=None, body_index=0, placement=None)`
- `cad.extrude_polygon(sides, depth_mm, across_flats_mm=None, circumdiameter_mm=None, bore_diameter_mm=None, body_index=0, placement=None)`
- `cad.extrude_sketch(contour=[(x0,y0), ...], depth_mm=..., body_index=0, placement=None)`
- `cad.sheet_metal_bend(flanges_mm=[...], turns=[1, -1, ...], radius_mm=..., thickness_mm=..., width_mm=..., bend_angles_deg=None)`
- `cad.hole(diameter_mm, center_x_mm=0, center_y_mm=0, through=True, depth_mm=None, from_face="zmax", thread=None, on_plane=None, placement=None, body_index=0)`
- `cad.chamfer(size_mm, at_z_mm=..., diameter_mm=...)` / `cad.fillet(radius_mm, at_z_mm=..., diameter_mm=...)`
- `cad.shell(thickness_mm, body_index=0)` / `cad.boolean(operation="fuse"|"cut"|"common", target_body=0, tool_body=1)`
- **ПОРЯДОК ОПЕРАЦИЙ**: если на `body_index=0` объединяется несколько примитивов (`op="add"` / повторный `extrude_*`), локальные операции (`hole`, `groove`, `keyway`, `chamfer`, `fillet`) нельзя вызывать ПОСЛЕ булева объединения — в CSG делай отверстия и вырезы через `op="cut"` (`cad.cylinder(..., op="cut")`, `cad.box(..., op="cut")`, `cad.prism(..., op="cut")`, `cad.revolve(..., op="cut")`).

4) ИНЖЕНЕРНЫЕ ДАННЫЕ (переноси только реально указанные на листе):
- `cad.add_tolerance(target="Ø60", tolerance="h6", nominal_mm=60.0)`
- `cad.add_roughness(value="Ra 1,6", target="поверхность")` / `cad.add_roughness("Ra 6,3", default=True)`
- `cad.add_datum(symbol="А", target="поверхность")`
- `cad.add_gdt(symbol="↗", value_mm=0.02, datum="А", target="поверхность")`
- `cad.add_hardness(text="HRC ...", target="шейка")`
- `cad.set_technical_requirements(["1. ...", "2. ..."])`"""

_SYNTHESIS_PROMPT = """Ты — ведущий инженер-конструктор CAD. Построй точную, узнаваемую 3D-модель детали с чертежа в номинальных миллиметрах 1:1 через FreeCAD API `cad` и перенеси реально указанные на чертеже допуски, шероховатости, базы, биения и технические требования.

{digitization_hint}

МЕТОДИКА ПОСТРОЕНИЯ (СНАЧАЛА ОБЪЁМНАЯ СТРУКТУРА ПО ВСЕМ ВИДАМ, ЗАТЕМ ДЕТАЛИЗАЦИЯ):
1. **Сверяйся с изображением чертежа как с первоисточником**: выписка зон ниже помогает читать мелкий шрифт, но может ошибаться или что-то пропустить — форму, взаимное расположение видов, разрезов (`А-А`, `Б-Б`) и габариты по всем трём осям `X × Y × Z` проверяй непосредственно по картинке. Строй строго 1:1 в миллиметрах (не умножай и не дели на масштаб штампа `1:2` / `2:1`).
2. **Проверь применимость 3D-построения одной детали**:
   - Если лист является **сборочным чертежом** (несколько сопряжённых деталей со штриховкой в разные стороны, номера позиций на полках выносок или спецификация) — НЕ строй сборку как одну деталь, вызови `cad.refuse("ASSEMBLY: сборочный чертёж")`.
   - Если лист является **2D-схемой** (принципиальной, структурной, P&ID) или **учебной схемой с буквенными обозначениями размеров** (`d`, `l`, `L`) без числовых размеров в мм — НЕ выдумывай числа, вызови `cad.refuse("SCHEME: схема без числовых размеров детали")`.
3. **Определи класс детали по признакам видов и выбери конструктивную стратегию**:
   - **Призматические, корпусные, литые, фланцевые детали и кронштейны** (несколько видов и разрезов, литьё `СЧ`/`ВЧ`/алюминий/сталь, крышки, опоры, клапаны, кронштейны):
     * Проверь по всем ортогональным видам (`главный вид`, `вид сверху/в плане`, `вид сбоку/с торца`, разрезы `А-А`/`Б-Б`) габариты по всем трём осям `X × Y × Z` и пространственную структуру детали: основание, стенки, фланцы, приливы, бобышки, рёбра жёсткости.
     * Выдавливай точные 2D-контуры соответствующих видов (`cad.prism(..., plane="XY"|"YZ"|"XZ", span=(lo, hi))`) или пересекай ортогональные силуэты (`op="common"`); проверь по разрезам, являются ли внутренние полости и расточки сквозными, глухими или открытыми на одну из граней.
     * Не прорезай сквозные «окна» в сплошных наружных стенках без явного проёма на чертеже; обеспечивай перекрытие `0.5–2 мм` между стыкуемыми `op="add"` телами, чтобы получился один монолитный solid (`Solids=1`), и сверяй расчётную массу (объём × плотность: чугун `7.2`, сталь `7.85`, алюминий `2.7` г/см³) с массой в штампе (если указана).
   - **Тела вращения** (валы, шпиндели, втулки, круглые фланцы, зубчатые колёса):
     * Строй через `cad.revolve_steps` / `cad.revolve_profile` (ось `+Z`, от `z=0` слева направо), строго разделяя наружный контур `outer` и внутреннюю расточку `bore` (`r_bore < r_outer` на каждом `z`, наружный `Ø` заштрихованной стенки доводи до торца, максимальный наружный `Ø`/фланец обязательно в `outer`).
     * По ГОСТ 2.307 параллельные координаты от одной базы вычитай (не складывай!), незаразмеренное замыкающее звено выражай `l_closing = L_total - sum_known` без хрупких `assert`.
     * Переноси элементы со всех местных сечений и выносных видов: шпоночные пазы (`keyway`/`internal_keyway`/`woodruff_keyway`), шлицы (`splines`), зубья (`gear_teeth`), радиальные отверстия (`cross_hole`), осевые отверстия (`bolt_circle` с фактической глубиной `through=False, depth_mm=...` для глухих отверстий во фланце), мелкие канавки выхода у уступов (`groove` глубиной 0.2..1.5 мм).
   - **Плоские плиты/планки, листовой металл и сварные узлы**:
     * Пластина с толщиной `s...` → `cad.prism` / `cad.extrude_sketch` + отверстия/пазы; гнутый лист → `cad.sheet_metal_bend`; сварной узел → связный набор плит/косынок/труб по всем видам с перекрытием в стыках.
     * Если на листе ровно ОДИН плоский вид не-тела-вращения без толщины `s...` и без второго вида/разреза — либо честно откажись `cad.refuse("UNDERDETERMINED_SINGLE_VIEW: ...")`, либо задекларируй ТОЛЬКО действительно отсутствующие размеры через `cad.note_assumption(...)`.
4. **Инженерные данные (PMI)**: переноси только реально указанные на листе допуски, шероховатости, базы, биения, твёрдость и пункты ТТ — ничего не выдумывай.
5. **Импорты**: разрешён только `math` (не импортируй `FreeCAD`/`Part` — объект `cad` уже создан). Можно писать свои вспомогательные функции `def ...` для контуров и массивов отверстий.
6. Верни ОДИН готовый исполняемый блок ```python ... ```.

{cheatsheet}

ВЫПИСКА РАЗМЕРОВ В ВЫСОКОМ РАЗРЕШЕНИИ:
{zone_notes}
"""

_REPAIR_PROMPT = """Предыдущий скрипт `CadBuilder` не скомпилировался в FreeCAD/OpenCascade или дал ошибку.
ОШИБКА:
{error}
{prev_errors}
ВЫПИСКА РАЗМЕРОВ В ВЫСОКОМ РАЗРЕШЕНИИ:
{zone_notes}

ИСХОДНЫЙ СКРИПТ:
```python
{code}
```

НАПОМИНАНИЕ API (НЕ импортируй FreeCAD/Part — используй объект `cad`, `math`, функции `def ...` и циклы):
{cheatsheet}

ПРАВИЛА ИСПРАВЛЕНИЯ:
- НЕ удаляй конструктивные элементы детали (стенки, полости, фланцы, перегородки, отверстия) ради компиляции! Исправь именно причину ошибки (координаты, перекрытие, направление, аргументы, порядок операций или замыкающее звено `l_closing = L_total - sum_known`).
- Если ошибка связана с локальной операцией после булева объединения — замени её на CSG-эквивалент (`cad.cylinder(..., op="cut")`, `cad.box(..., op="cut")`, `cad.prism(..., op="cut")`, `cad.revolve(..., op="cut")`).
Верни ПОЛНЫЙ исправленный код в одном блоке ```python ... ```."""

_AUDIT_PROMPT = """Ты — главный инженер-контролёр CAD.
Перед тобой ДВА изображения:
- **Изображение 1** — исходный чертёж детали.
- **Изображение 2** — 6-панельный отчёт построенной в FreeCAD 3D-модели: верхний ряд — **3 затенённых 3D-вида изометрии** (`ISO 1/2/3`), нижний ряд — **3 выровненные ортогональные проекции** (`FRONT`, `TOP PLAN`, `END / SIDE`) с видимыми и скрытыми контурами.

ОТЧЁТ ЯДРА FREECAD:
- Габариты X × Y × Z: {bounds}
- Объём: {volume} мм³, тел: {bodies}, внутренняя полость/отверстия: {bore}
- Цилиндрические диаметры на теле: {diameters}
- Резьбы: {threads}
- Совпадение надписей листа: {cov_summary}
- Пропущенные надписи листа: {missing}
{envelope_warning}

ТЕКУЩИЙ КОД `CadBuilder`:
```python
{code}
```

Строго проверь 3D-модель (Изображение 2) по всем 4 пунктам против исходного чертежа (Изображение 1):
1. **3D-изометрия (`ISO 1/2/3`)**: соответствует ли общая объёмная топология чертежу? Сплошные ли стенки и стыки (`Solids=1`), нет ли выдуманных проёмов или висящих элементов, верно ли ориентированы полости, фланцы, рёбра и бобышки?
2. **Главный вид (`FRONT`)**: совпадают ли наружный силуэт, габариты, высоты/ступени, полости/расточки и элементы разрезов?
3. **Вид в плане (`TOP PLAN`)**: совпадают ли внешний контур, ширина полок/фланцев, форма открытых или скрытых полостей и массивы отверстий?
4. **Вид сбоку / с торца (`END / SIDE`)**: совпадают ли поперечный профиль и толщины по третьей оси, боковые бобышки/патрубки/отверстия? (Для тел вращения: разделены ли `outer`/`bore`, есть ли `Ø_max`, пазы, канавки, резьбы и верные глубины глухих отверстий?)

ФОРМАТ ОТВЕТА:
1. Сначала ВСЕГДА выведи короткий структурированный список расхождений по видам:
```
РАСХОЖДЕНИЯ:
- [ISO|FRONT|TOP|SIDE]: <конкретное расхождение геометрии или размера>
```
Если на всех 4 видах расхождений нет, напиши ровно одну строку `- [NONE]: расхождений формы и размеров не обнаружено`.
2. Далее:
- Если расхождений нет (`[NONE]`), заверши ответ последней строкой `VERIFIED` (это означает лишь отсутствие правок кода в этом раунде; итоговую приёмку выполняет детерминированная проверка).
- Если есть хотя бы одно расхождение на любом виде — ОБЯЗАТЕЛЬНО выдай ПОЛНЫЙ исправленный Python-скрипт в одном блоке ```python ... ``` (можно использовать `cad.prism(..., plane="XY"|"YZ"|"XZ", span=(lo, hi), op="add"|"cut"|"common")`)."""


@dataclass
class LabelEntry:
    """Single dimension or annotation label bound to sheet pixel coordinates."""

    id: str
    text: str
    bbox_px: list[float]
    bbox_in_zone: list[float]
    zone_title: str = ""
    view_hint: str = ""
    view_id: str | None = None
    kind: str = "note"
    origin: str = "label"
    parsed: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "bbox_px": list(self.bbox_px),
            "bbox_in_zone": list(self.bbox_in_zone),
            "zone_title": self.zone_title,
            "view_hint": self.view_hint,
            "view_id": self.view_id,
            "kind": self.kind,
            "origin": self.origin,
            "parsed": dict(self.parsed),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LabelEntry:
        return cls(
            id=str(data.get("id") or ""),
            text=str(data.get("text") or ""),
            bbox_px=[float(v) for v in (data.get("bbox_px") or [0, 0, 0, 0])[:4]],
            bbox_in_zone=[float(v) for v in (data.get("bbox_in_zone") or [0, 0, 0, 0])[:4]],
            zone_title=str(data.get("zone_title") or ""),
            view_hint=str(data.get("view_hint") or ""),
            view_id=str(data["view_id"]) if data.get("view_id") else None,
            kind=str(data.get("kind") or "note"),
            origin=str(data.get("origin") or "label"),
            parsed=dict(data.get("parsed") or {}),
        )


@dataclass
class LabelRegistry:
    """Coordinate-bound registry of labels extracted during Stage 1 reading."""

    items: list[LabelEntry] = field(default_factory=list)

    def texts(self) -> list[str]:
        return [item.text for item in self.items if item.text]

    def by_view(self, view_id: str) -> list[LabelEntry]:
        return [item for item in self.items if item.view_id == view_id]

    def to_dict(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.items]

    @classmethod
    def from_dict(cls, raw: Any) -> LabelRegistry:
        if not isinstance(raw, list):
            return cls()
        return cls(items=[LabelEntry.from_dict(d) for d in raw if isinstance(d, dict)])


@dataclass
class CadApiPipelineResult:
    ok: bool
    refused: bool = False
    reason: str = ""
    sheet_kind: str = "detail"
    build_status: str = "blocked"
    candidate: FeatureTreeCandidate | None = None
    artifacts: Any | None = None
    kernel_report: dict[str, Any] = field(default_factory=dict)
    compatibility_spec: dict[str, Any] | None = None
    part_info: dict[str, Any] = field(default_factory=dict)
    pmi: dict[str, Any] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    label_registry: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    overlay_png: bytes | None = None
    code: str = ""
    notes: list[str] = field(default_factory=list)
    regions: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    review_reasons: list[str] = field(default_factory=list)
    turns: int = 0
    brep_bytes: bytes | None = None


@dataclass
class SheetReading:
    """Shared Stage-1 output: oriented raster, zone notes, labels, coordinates, and regions."""

    arr: Any
    pil_full: Any
    overview_b64: str
    merged_notes: str
    extracted_labels: list[str]
    detected_regions: list[dict[str, Any]]
    notes: list[str]
    is_scheme: bool
    vlm_model_name: str
    incomplete_reading: bool = False
    zone_b64s: list[str] = field(default_factory=list)
    label_registry: LabelRegistry = field(default_factory=LabelRegistry)
    vector_mm_per_px: float | None = None


def _envelope_penalty(disc_list: list[str]) -> int:
    return sum(1 for d_line in disc_list if "КРИТИЧНО" in d_line)


_AUDIT_DISC_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?\[\s*(ISO|FRONT|TOP|TOP\s*PLAN|SIDE|END|END\s*/\s*SIDE|NONE)\s*\]\s*[:\-–—]\s*(.+)$",
    re.IGNORECASE,
)


def parse_audit_discrepancies(reply: str) -> list[dict[str, str]]:
    """Extract structured view discrepancies (`- [VIEW]: detail`) from visual audit replies."""
    out: list[dict[str, str]] = []
    for raw_ln in (reply or "").splitlines():
        m = _AUDIT_DISC_LINE_RE.match(raw_ln.strip())
        if not m:
            continue
        view = m.group(1).upper().strip()
        detail = m.group(2).strip()
        if view == "NONE":
            continue
        if re.search(r"расхождений.*не\s+обнаружено|no\s+discrepanc", detail, re.IGNORECASE):
            continue
        if detail:
            out.append({"view": view, "detail": detail[:240]})
    return out


def _is_verified_audit_reply(reply: str) -> bool:
    """Return True only when the auditor proposes NO code revision and lists NO discrepancies.

    Note: this stops further visual audit rounds; it NEVER certifies `built_verified`
    on its own (final status is computed deterministically by `evaluate_deterministic_build_status`).
    """
    txt = (reply or "").strip()
    if not txt:
        return False
    if "```" in txt and ("cad." in txt or "Part." in txt or "result =" in txt):
        return False
    if parse_audit_discrepancies(txt):
        return False
    if txt.upper().startswith("VERIFIED"):
        return True
    non_empty = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if not non_empty:
        return False
    edge_lines = (non_empty[0], non_empty[-1])
    return any(re.search(r"\bVERIFIED\b", ln, flags=re.IGNORECASE) for ln in edge_lines)


def evaluate_deterministic_build_status(
    *,
    ok: bool,
    refused: bool,
    hard_discrepancies: list[str],
    kcov_dict: dict[str, Any] | None,
    assumptions: list[str] | tuple[str, ...] = (),
    soft_warnings: list[str] | tuple[str, ...] = (),
    dropped_reasons: list[str] | tuple[str, ...] = (),
    unresolved_audit_issues: list[str] | tuple[str, ...] = (),
    solid_count: int = 1,
    min_kcov_for_verified: float = 0.70,
) -> tuple[str, bool, list[str]]:
    """Compute final build_status, degraded flag, and review_reasons deterministically.

    Model self-certification (`VERIFIED`) is intentionally NOT an input here.
    """
    raw_reasons: list[str] = [
        *soft_warnings,
        *dropped_reasons,
        *(line.lstrip("- ").strip() for line in (hard_discrepancies or []) if "КРИТИЧНО" in line),
        *unresolved_audit_issues,
    ]
    clean_assumptions = [str(a).strip() for a in (assumptions or []) if str(a).strip()]
    if clean_assumptions:
        raw_reasons.append(
            "Угаданные размеры (требуется подтверждение): " + "; ".join(clean_assumptions[:4])
        )
    if refused:
        return "refused", True, _dedup_reasons(raw_reasons)
    if not ok or int(solid_count) != 1:
        if ok and int(solid_count) != 1:
            raw_reasons.append(f"Некорректное число твёрдых тел B-Rep: {solid_count}")
        return "blocked", True, _dedup_reasons(raw_reasons)

    kcov = kcov_dict or {}
    explained_n = len(kcov.get("explained") or [])
    missing_n = len(kcov.get("missing") or [])
    measurable_n = explained_n + missing_n
    kcov_share = kcov.get("share")
    if measurable_n >= 3 and (
        not isinstance(kcov_share, (int, float)) or float(kcov_share) < min_kcov_for_verified
    ):
        share_pct = float(kcov_share or 0.0)
        raw_reasons.append(
            f"Низкое детерминированное покрытие размеров ядром: {share_pct:.0%} (< {min_kcov_for_verified:.0%})"
        )

    review_reasons = _dedup_reasons(raw_reasons)
    if review_reasons:
        return "preview_review_required", True, review_reasons
    return "built_verified", False, []


def _dedup_reasons(raw_reasons: list[str], limit: int = 10) -> list[str]:
    out: list[str] = []
    for item in raw_reasons:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out[:limit]


def _sanitize_vlm_readout(text: str) -> str:
    """Collapse pathological repetition loops (e.g. repeated tolerance lines) in VLM readouts."""
    if not text:
        return ""
    lines = text.splitlines()
    out: list[str] = []
    recent: list[str] = []
    repeat_streak = 0
    for raw_line in lines:
        norm = re.sub(r"\s+", " ", raw_line).strip()
        if not norm:
            if out and out[-1] != "":
                out.append("")
            continue
        if len(norm) <= 48 and recent.count(norm) >= 2:
            repeat_streak += 1
            if repeat_streak >= 6:
                break
            continue
        repeat_streak = 0
        out.append(raw_line)
        recent.append(norm)
        if len(recent) > 6:
            recent.pop(0)
    return "\n".join(out).strip()


def compute_hard_discrepancies(
    b_sum: dict[str, Any],
    cov_dict: dict[str, Any],
    *,
    extracted_labels: list[str],
    part_info: dict[str, Any] | None,
    merged_notes: str,
    soft_warnings: list[str] | tuple[str, ...] = (),
    drop_list: list[str] | tuple[str, ...] = (),
    incomplete_reading: bool = False,
    bolt_circle_pcds: list[float] | tuple[float, ...] = (),
) -> list[str]:
    """Compare compiled B-Rep measurements against read drawing labels and stamp mass."""
    from app.ai.cad_views.labels import parse_label

    disc: list[str] = []
    cov_m = cov_dict.get("missing") or []
    b_max_d = max(b_sum.get("diameters_mm") or [0.0])
    bounds = [
        float(v)
        for v in (b_sum.get("bounds_mm") or [])
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    b_max_b = max(bounds or [0.0])
    notes_low = (merged_notes or "").lower()
    archetype = str((part_info or {}).get("archetype") or "").strip().lower()
    is_axisymmetric_bbox = (
        len(bounds) == 3
        and b_max_d > 0.0
        and sum(1 for v in bounds if abs(v - b_max_d) <= max(1.5, 0.04 * b_max_d)) >= 2
    )
    is_rotational = archetype == "rotation" or (
        archetype not in ("prismatic", "plate", "weldment", "sheet_metal", "assembly")
        and is_axisymmetric_bbox
    )
    pcd_vals = [float(p) for p in bolt_circle_pcds if isinstance(p, (int, float)) and p > 0]

    is_sheet_metal_unfolded = (
        archetype == "sheet_metal" or "развёртк" in notes_low or "развертк" in notes_low
    )
    unfolded_cap = sum(bounds or [0.0]) * 1.15
    m_big_d = [
        lab.value
        for t in cov_m
        for lab in (parse_label(t),)
        if lab.kind == "diameter"
        and lab.value
        and lab.value > b_max_d * 1.05
        and not any(abs(lab.value - p) <= max(1.0, 0.02 * p) for p in pcd_vals)
    ]
    m_big_l = [
        lab.value
        for t in cov_m
        for lab in (parse_label(t),)
        if lab.kind == "linear"
        and lab.value
        and b_max_b * 1.05 < lab.value <= 1500.0
        and not (is_sheet_metal_unfolded and lab.value <= unfolded_cap)
    ]
    parsed_labels = [(t, parse_label(t)) for t in extracted_labels]
    linear_vals = [
        float(lab.value)
        for _, lab in parsed_labels
        if lab.kind in ("linear", "thickness", "square")
        and lab.value is not None
        and 2.0 <= float(lab.value) <= 2500.0
    ]
    radius_vals = [
        float(lab.value)
        for _, lab in parsed_labels
        if lab.kind == "radius" and lab.value is not None and 1.0 <= float(lab.value) <= 1250.0
    ]
    diam_vals = [
        float(lab.value)
        for _, lab in parsed_labels
        if lab.kind in ("diameter", "pcd")
        and lab.value is not None
        and 2.0 <= float(lab.value) <= 2500.0
    ]
    has_sphere = (
        any(lab.kind == "sphere" for _, lab in parsed_labels)
        or "шар" in notes_low
        or "сфер" in notes_low
    )
    chain_links = sorted({round(v, 2) for v in linear_vals if v >= 5.0})
    radius_lug_spans: list[float] = [round(2.0 * r, 2) for r in radius_vals]
    for link_len in chain_links:
        for r in radius_vals:
            radius_lug_spans.append(round(link_len + r, 2))
            radius_lug_spans.append(round(link_len + 2.0 * r, 2))

    sheet_spans = [*linear_vals, *diam_vals, *radius_lug_spans]
    sparse_ocr = incomplete_reading or len(linear_vals) < 5

    if m_big_d:
        max_miss_d = max(m_big_d)
        if is_rotational and not incomplete_reading:
            disc.append(
                f"- КРИТИЧНО (РАСХОЖДЕНИЕ ДИАМЕТРА): на чертеже прочитан диаметр Ø{max_miss_d:g}, "
                f"но максимальный диаметр построенного тела всего Ø{b_max_d:g} — проверь и при "
                "необходимости добавь наружный бурт/фланец!"
            )
        else:
            disc.append(
                f"- ВНИМАНИЕ (ПРОВЕРЬ ДИАМЕТР НА ЧЕРТЕЖЕ): в выписке встретился Ø{max_miss_d:g} "
                f"(макс. цилиндрический диаметр на B-Rep Ø{b_max_d:g}) — если это делительная "
                "окружность отверстий (PCD), дуга/скругление или ошибка OCR, НЕ добавляй лишний фланец."
            )
    if m_big_l:
        lvl = "ВНИМАНИЕ" if sparse_ocr else "КРИТИЧНО"
        disc.append(
            f"- {lvl} (РАСХОЖДЕНИЕ ДЛИНЫ/ГАБАРИТА): на чертеже прочитан размер {max(m_big_l):g} мм, "
            f"но максимальный габарит построенного тела всего {b_max_b:g} мм — сверь замыкающее звено размерной цепи!"
        )
    if sheet_spans and b_max_b > max(sheet_spans) * 1.06:
        lvl = "ВНИМАНИЕ" if sparse_ocr else "КРИТИЧНО"
        disc.append(
            f"- {lvl} (ПРЕВЫШЕНИЕ ПОЛНОЙ ДЛИНЫ ДЕТАЛИ): построенный габарит {b_max_b:g} мм "
            f"БОЛЬШЕ максимального размера в выписке ({max(sheet_spans):g} мм) — проверь по чертежу, "
            "не были ли параллельные размеры от одной базы ошибочно сложены вместо вычитания."
        )
    linear_spans: set[float] = {round(v, 2) for v in linear_vals}
    for v in chain_links:
        linear_spans.add(round(2.0 * v, 2))
    for i in range(len(chain_links)):
        for j in range(i + 1, len(chain_links)):
            linear_spans.add(round(chain_links[i] + chain_links[j], 2))
            diff = round(abs(chain_links[i] - chain_links[j]), 2)
            if diff > 1.5:
                linear_spans.add(diff)
    top_links = chain_links[-12:]
    for i in range(len(top_links)):
        for j in range(i + 1, len(top_links)):
            for k in range(j + 1, len(top_links)):
                s3 = round(top_links[i] + top_links[j] + top_links[k], 2)
                linear_spans.add(s3)
                for m in range(k + 1, len(top_links)):
                    linear_spans.add(round(s3 + top_links[m], 2))

    plausible_spans: set[float] = set()
    if len(linear_vals) + len(diam_vals) >= 2:
        plausible_spans.update(linear_spans)
        plausible_spans.update(round(d, 2) for d in diam_vals)
        plausible_spans.update(radius_lug_spans)
        for link_len in chain_links:
            for d in diam_vals:
                plausible_spans.add(round(link_len + 0.5 * d, 2))
                plausible_spans.add(round(link_len + d, 2))
        for i in range(len(top_links)):
            for j in range(i + 1, len(top_links)):
                pair_sum = top_links[i] + top_links[j]
                for d in diam_vals[:12]:
                    plausible_spans.add(round(pair_sum + 0.5 * d, 2))

    bounds_str = " × ".join(f"{v:g}" for v in bounds)
    if plausible_spans:
        seen_unconfirmed_ax: set[float] = set()
        ax_lvl = "ВНИМАНИЕ" if sparse_ocr else "КРИТИЧНО"
        for b_ax in bounds:
            if b_ax <= 1.5:
                continue
            tol_ax = max(1.5, 0.03 * b_ax)
            if not any(abs(b_ax - p) <= tol_ax for p in plausible_spans):
                ax_key = round(b_ax, 2)
                if ax_key in seen_unconfirmed_ax:
                    continue
                seen_unconfirmed_ax.add(ax_key)
                disc.append(
                    f"- {ax_lvl} (ГАБАРИТ ОСИ НЕ ПОДТВЕРЖДЁН РАЗМЕРАМИ ЛИСТА): габарит построенного тела "
                    f"{b_ax:g} мм (из {bounds_str} мм) не совпадает ни с одним прочитанным размером чертежа "
                    f"или их суммой/разностью — сверь глубину/толщину/длину по второму виду или разрезу!"
                )
    if (
        len(bounds) == 3
        and (max_b := max(bounds)) > 10.0
        and (max_b - min(bounds)) <= 0.02 * max_b
        and not has_sphere
        and linear_vals
    ):
        tol_b = max(1.5, 0.03 * max_b)
        if not any(abs(max_b - p) <= tol_b for p in linear_spans) and any(
            abs(max_b - d) <= tol_b for d in diam_vals
        ):
            lin_preview = ", ".join(f"{v:g}" for v in sorted(set(linear_vals))[:10])
            disc.append(
                f"- КРИТИЧНО (ОШИБОЧНАЯ ГЛУБИНА/ШИРИНА РАВНА ДИАМЕТРУ): тело построено кубом "
                f"{bounds_str} мм, где осевая глубина ошибочно взята равной диаметру Ø{max_b:g}, "
                f"хотя линейного размера {max_b:g} мм на листе нет (линейные размеры на листе: "
                f"{lin_preview}) — сверь реальную ширину/глубину детали по второму виду или разрезу!"
            )
    mass_kg, expected_vol, mat_label = _estimate_expected_volume_mm3(part_info, merged_notes)
    built_vol = float(b_sum.get("volume_mm3") or 0.0)
    if (
        mass_kg is not None
        and expected_vol is not None
        and mass_kg >= 0.01
        and built_vol > 0.0
        and (built_vol < 0.25 * expected_vol or built_vol > 3.8 * expected_vol)
    ):
        est_mass = mass_kg * (built_vol / expected_vol)
        extreme_mass_gap = mass_kg >= 0.05 and (
            built_vol < 0.125 * expected_vol or built_vol > 8.0 * expected_vol
        )
        mass_lvl = "КРИТИЧНО" if extreme_mass_gap else "ВНИМАНИЕ"
        disc.append(
            f"- {mass_lvl} (СВЕРЬ МАССУ И ОБЪЁМ ПО ШТАМПУ): по штампу масса "
            f"{mass_kg:g} кг ({mat_label}, ожидаемый объём ~{expected_vol:.0f} мм³), "
            f"а построенное тело имеет объём {built_vol:.0f} мм³ (оценка массы ~{est_mass:.3f} кг) — "
            f"проверь, не пропущены ли стенки/фланец/бобышка (и убедись, что масса в штампе не спутана с масштабом)."
        )
    n_solids = int(b_sum.get("solid_count") or b_sum.get("body_count") or 1)
    if n_solids > 1 and archetype != "assembly":
        disc.append(
            f"- КРИТИЧНО (НЕСВЯЗНЫЕ ПЛАВАЮЩИЕ ТЕЛА В ПРОСТРАНСТВЕ): построенная модель распалась на "
            f"{n_solids} отдельных несвязных тел (Solids={n_solids}) — патрубки/бобышки/фланцы висят "
            f"в воздухе и не пересекают основное тело! Проверь координаты base и направления direction, "
            f"чтобы все элементы с op='add' перекрывались с основным телом в 1 монолитный solid."
        )
    if soft_warnings:
        disc.append(
            "- КРИТИЧНО (ПРЕДУПРЕЖДЕНИЕ САМОПРОВЕРКИ СКРИПТА): " + "; ".join(soft_warnings[:3])
        )
    oob_drops = [
        d_msg
        for d_msg in drop_list
        if "past the end" in d_msg.lower() or "past the turned outer radius" in d_msg.lower()
    ]
    if oob_drops:
        disc.append(
            "- КРИТИЧНО (ЭЛЕМЕНТЫ ВЫШЛИ ЗА ГАБАРИТ ТЕЛА): "
            + "; ".join(oob_drops[:3])
            + " — проверь наружные диаметры (фланец) и полную длину!"
        )
    missing_callouts = [
        t for t in cov_m if parse_label(t).kind in ("diameter", "thread") or "отв" in t.lower()
    ]
    if missing_callouts:
        disc.append(
            "- ВНИМАНИЕ (ПРОПУЩЕННЫЕ ДИАМЕТРЫ/РЕЗЬБЫ/ОТВЕРСТИЯ С ЧЕРТЕЖА): на 3D-теле не найдены "
            + ", ".join(missing_callouts[:10])
            + " — проверь по чертежу слева, к какому РЕАЛЬНОМУ элементу они относятся. "
            "Если на самом чертеже слева это делительный диаметр окружности центров (PCD), "
            "размер сбега/проточки выносного элемента или опечатка чтения зоны, НЕ выдумывай под него "
            "лишние ступени, канавки или отверстия — отвечай VERIFIED!"
        )
    return disc


def _estimate_expected_volume_mm3(
    part_info: dict[str, Any] | None, notes_text: str = ""
) -> tuple[float | None, float | None, str]:
    """Estimate expected solid volume (mm^3) from title-block mass_kg and material."""
    info = part_info or {}
    mass_kg: float | None = None
    raw_mass = info.get("mass_kg")
    if (
        isinstance(raw_mass, (int, float))
        and not isinstance(raw_mass, bool)
        and 0.002 <= float(raw_mass) <= 5000.0
    ):
        mass_kg = float(raw_mass)
    if mass_kg is None and notes_text:
        # Match mass strictly without crossing into adjacent stamp cells (e.g. "Масштаб 2:1")
        # and never grab ratio numerators like "2:1" / "1:2".
        m = re.search(
            r"(?:масса|mass)[ \t:=-]{1,12}(\d+(?:[.,]\d+)?)(?![ \t]*[:/][ \t]*\d)\s*(?:кг|kg)?\b",
            notes_text,
            flags=re.IGNORECASE,
        )
        if m:
            try:
                val = float(m.group(1).replace(",", "."))
                if 0.002 <= val <= 5000.0:
                    mass_kg = val
            except ValueError:
                pass
    if mass_kg is None:
        return None, None, ""
    mat_explicit = str(info.get("material") or "").lower().strip()
    mat_notes = f"{info.get('designation') or ''} {notes_text[:1500]}".lower()

    def _classify_density(text: str) -> float | None:
        if not text:
            return None
        if re.search(
            r"(?:сталь|steel|stainless|нерж|1050|4543|(?<![а-яa-z0-9])(?:ст\s*\d+|40х|30хгса|09г2с|12х18н10т)(?![а-яa-z0-9]))",
            text,
        ):
            return 7.85
        if re.search(r"(?:чугун|1412|(?<![а-яa-z0-9])(?:сч|вч|кч)\s*\d*(?![а-яa-z0-9]))", text):
            return 7.2
        if re.search(
            r"(?:алюмин|(?<![а-яa-z0-9])(?:амг|д16|ак4|ак6|ак7|ал2|ал9|ав)(?![а-яa-z0-9]))", text
        ):
            return 2.7
        if any(k in text for k in ("бронз", "латун", "браж", "броцс", "лс59", "л63", "медь")):
            return 8.5
        if re.search(
            r"(?:капролон|полиамид|фторопласт|пластик|(?<![а-яa-z0-9])(?:пом|abs|pa6|pom)(?![а-яa-z0-9]))",
            text,
        ):
            return 1.38
        return None

    mat_label = str(info.get("material") or "металл").strip() or "металл"
    density_g_cm3 = _classify_density(mat_explicit) or _classify_density(mat_notes) or 7.5
    # 1 kg / (g/cm^3) = 1e6 mm^3 / density_g_cm3
    expected_vol = (mass_kg * 1_000_000.0) / density_g_cm3
    return mass_kg, round(expected_vol, 1), mat_label


def _analyze_sheet_regions_and_geometry(arr: Any, pil_full: Any) -> dict[str, Any]:
    """Detect thick-contour view regions via cad_views and build view-aligned crops."""
    import numpy as np

    w, h = pil_full.size
    sheet_area = float(max(1, w * h))
    regions: list[dict[str, Any]] = []
    geometry_lines: list[str] = []
    zones: list[tuple[str, Any]] = []

    try:
        from app.ai.cad_views.pipeline import _line_px, _symmetric_orientation
        from app.ai.cad_views.sheet_reading import propose_regions

        gray_arr = np.asarray(arr)
        raw_boxes = propose_regions(gray_arr)
    except Exception:  # noqa: BLE001
        raw_boxes = []
        gray_arr = None

    # Filter out title-block-sized noise or full-sheet frames; keep meaningful view regions.
    view_boxes: list[tuple[int, int, int, int]] = []
    for x0, y0, x1, y1 in raw_boxes:
        bw, bh = max(0, x1 - x0), max(0, y1 - y0)
        area_share = (bw * bh) / sheet_area
        if bw < 40 or bh < 40 or area_share < 0.008 or area_share > 0.85:
            continue
        # Bottom-right corner typical GOST title block filter (keep separately in bottom crop).
        if x0 > int(w * 0.52) and y0 > int(h * 0.72):
            continue
        view_boxes.append((int(x0), int(y0), int(x1), int(y1)))

    view_boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    top_views = view_boxes[:6]

    sym_scores: list[float] = []
    for idx, (x0, y0, x1, y1) in enumerate(top_views):
        bw, bh = max(1, x1 - x0), max(1, y1 - y0)
        aspect = round(bw / bh, 2)
        sym = 0.0
        if gray_arr is not None and idx < 3:
            try:
                sub = gray_arr[y0:y1, x0:x1]
                lp = _line_px(sub)
                _vert, sym = _symmetric_orientation(sub, lp)
                sym = round(float(sym), 2)
                sym_scores.append(sym)
            except Exception:  # noqa: BLE001
                sym = 0.0
        regions.append(
            {
                "role": "view",
                "name": f"Вид {idx + 1}",
                "box": [x0, y0, x1, y1],
                "width_px": bw,
                "height_px": bh,
                "aspect": aspect,
                "symmetry": sym,
            }
        )
        geometry_lines.append(
            f"- Область #{idx + 1}: [{x0}, {y0}, {x1}, {y1}] ({bw}×{bh} px, соотношение W/H={aspect}, "
            f"осевая симметрия={sym:.2f})"
        )

    zone_boxes: list[tuple[int, int, int, int]] = []
    if w >= 1100 and h >= 700:
        # Always guarantee 100% spatial coverage with overlapping bands so fragmented
        # OpenCV contours never leave shaft ends or outer overall dimensions in a blind spot.
        box_left = (0, 0, int(w * 0.58), int(h * 0.68))
        box_right = (int(w * 0.42), 0, w, int(h * 0.68))
        box_bottom = (0, int(h * 0.46), w, h)
        zones = [
            ("ГЛАВНАЯ ПРОЕКЦИЯ — ЛЕВАЯ ПОЛОВИНА И ТОРЕЦ", pil_full.crop(box_left)),
            (
                "ГЛАВНАЯ ПРОЕКЦИЯ — ПРАВАЯ ПОЛОВИНА, ВИД С ТОРЦА И ВЕРХНИЕ СЕЧЕНИЯ",
                pil_full.crop(box_right),
            ),
            (
                "НИЖНИЙ ПОЯС — ДОПОЛНИТЕЛЬНЫЕ РАЗРЕЗЫ/СЕЧЕНИЯ, ВЫНОСНЫЕ ЭЛЕМЕНТЫ, ТТ И ШТАМП",
                pil_full.crop(box_bottom),
            ),
        ]
        zone_boxes = [box_left, box_right, box_bottom]
    elif max(w, h) >= 1100:
        box_left = (0, 0, int(w * 0.58), h)
        box_right = (int(w * 0.42), 0, w, h)
        zones = [
            ("ЛЕВАЯ ПОЛОВИНА ЛИСТА", pil_full.crop(box_left)),
            ("ПРАВАЯ ПОЛОВИНА ЛИСТА", pil_full.crop(box_right)),
        ]
        zone_boxes = [box_left, box_right]
    else:
        zones = [("ВЕСЬ ЛИСТ", pil_full)]
        zone_boxes = [(0, 0, w, h)]

    hint = ""
    if geometry_lines:
        max_sym = max(sym_scores) if sym_scores else 0.0
        hint = (
            "=== ГЕОМЕТРИЧЕСКИЙ АНАЛИЗ ВИДОВ ЛИСТА (OpenCV) ===\n"
            + "\n".join(geometry_lines)
            + (
                "\nПодсказка по форме: обнаружено несколько крупных видов с невысокой осевой "
                "симметрией — проверь, не является ли деталь составным/литым/фланцевым корпусом "
                "(строй связную CSG-конструкцию в единый solid: основание + наружные стенки + "
                "вырез внутренней полости + фланцы + перегородки/опоры/бобышки + отверстия)."
                if len(top_views) >= 2 and max_sym < 0.48
                else ""
            )
        )
    return {"zones": zones, "zone_boxes": zone_boxes, "regions": regions, "geometry_hint": hint}


def _encode_pil_png(image: Any, max_side: int, *, max_pixels: int = 2_350_000) -> str:
    img = image.copy()
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
    w, h = img.size
    if max_pixels > 0 and w * h > max_pixels:
        scale = math.sqrt(max_pixels / float(w * h))
        img.thumbnail((max(1, int(w * scale)), max(1, int(h * scale))))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _resolve_cad_vlm_model() -> str:
    """Resolve the active vision model name for CAD API observability logs."""
    try:
        from app.ai.cad_recognize.spec_vectorize import _first_vision_model
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        read_task = (
            AITask.CAD_SPEC_READ
            if get_routing_for(AITask.CAD_SPEC_READ).primary
            else AITask.DRAWING_ANALYSIS_VLM
        )
        seeing_model, _can_see = _first_vision_model(read_task)
        return str(seeing_model or "")
    except Exception:  # noqa: BLE001
        return ""


def _cad_thinking_enabled(task: Any | None = None) -> bool:
    """Resolve CAD thinking flag: explicit ai_config.cad_thinking -> task_routing.thinking -> True."""
    try:
        from app.api.ai_settings import get_ai_config

        cfg = get_ai_config()
        explicit = getattr(cfg, "cad_thinking", None)
        if isinstance(explicit, bool):
            return explicit
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        eff_task = task
        if eff_task is None:
            eff_task = (
                AITask.CAD_SPEC_READ
                if get_routing_for(AITask.CAD_SPEC_READ).primary
                else AITask.DRAWING_ANALYSIS_VLM
            )
        route_thinking = getattr(get_routing_for(eff_task), "thinking", None)
        if isinstance(route_thinking, bool):
            return route_thinking
    except Exception:  # noqa: BLE001
        pass
    return True


def _digitization_type_hint(digitization_type: str | None) -> str:
    """Return a targeted modeling hint for the user-selected digitization_type."""
    norm = str(digitization_type or "auto").strip().lower()
    if norm == "rotation_body":
        return (
            "ТИП ДЕТАЛИ (задан пользователем): тело вращения — строй основу через "
            "`cad.revolve_steps` или `cad.revolve_profile`, добавляя пазы, канавки, отверстия и резьбы."
        )
    if norm == "arbitrary_mechanical_part":
        return (
            "ТИП ДЕТАЛИ (задан пользователем): корпусная / литая / призматическая деталь — "
            "НЕ своди её к одному `revolve_steps`; строй CSG-примитивами (`cad.cylinder`, `cad.cone`, "
            "`cad.box`, `cad.prism`, `cad.revolve`) по нужным осям X/Y/Z, сверяя габариты X × Y × Z "
            "со всеми видами и массой в штампе."
        )
    if norm == "sheet_metal_part":
        return (
            "ТИП ДЕТАЛИ (задан пользователем): листовая / гнутая деталь — используй "
            "`cad.sheet_metal_bend` или `cad.prism` / `cad.extrude_sketch` с толщиной листа `s...`."
        )
    return (
        "ТИП ДЕТАЛИ: авто — сначала определи по всем видам и разрезам тип детали "
        "(тело вращения, корпусная/литая, пластина, листовая) и оси всех её элементов."
    )


def _extract_labels_from_notes(notes_text: str, *, structured_only: bool = False) -> list[str]:
    """Pull verbatim dimension tokens from high-res zone notes without tolerance/GOST noise."""
    found: list[str] = []
    seen: set[str] = set()
    structured_patterns = (
        r"[MМ][ \t]*\d+(?:[.,]\d+)?(?:[ \t]*[xх×][ \t]*\d+(?:[.,]\d+)?)?",
        r"[Øø⌀][ \t]*\d+(?:[.,]\d+)?(?:[ \t]*[A-Za-zА-Яа-я]{1,2}\d+)?",
        r"\d+[ \t]*отв\.?[ \t]*[Øø⌀MМ]?[ \t]*\d+(?:[.,]\d+)?",
        r"(?<![A-Za-zА-Яа-я])R[ \t]*\d+(?:[.,]\d+)?",
        r"\d+(?:[.,]\d+)?[ \t]*[×xх][ \t]*45°",
    )
    for pat in structured_patterns:
        for m in re.finditer(pat, notes_text):
            tok = m.group(0).strip()
            if tok and tok not in seen:
                seen.add(tok)
                found.append(tok)
    if structured_only:
        return found[:160]

    # Mask GOST citations, hardness ranges (HRC/HB/HV), scale/taper ratios (1:2, 7:24, 1:20),
    # inspection-length prose ("на длине 300 мм"), ISO tolerance grades (IT14/2, H14, h14, АТ6),
    # roughness values (Ra 6,3 / Rz 20), numbered list prefixes, and signed tolerance deviations
    # before pulling linear dimensions so overall dimensions are never crowded out.
    cleaned = re.sub(r"ГОСТ\s*[\d.\-]+", " ", notes_text, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?im)^\s*(?:[-*•]\s*)?Обозначение\s*:.*$", " ", cleaned)
    cleaned = re.sub(
        r"\b[А-ЯA-Z]{1,6}\d*[.\-\s]+\d{2,4}\.\d{2,3}(?:\.\d{2,3})*(?:\.{2,3}|…)?",
        " ",
        cleaned,
    )
    cleaned = re.sub(r"\b\d{2,4}(?:\.\d{2,3}){2,}(?:\.{2,3}|…)?\b", " ", cleaned)
    cleaned = re.sub(r"\b\d+[.,]\d+\s*(?:\.{2,3}|…)", " ", cleaned)
    cleaned = re.sub(
        r"\d+(?:[.,]\d+)?\s*(?:\.{2,3}|…|-)\s*\d+(?:[.,]\d+)?\s*(?:HRCэ?|HB|HV)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?:HRCэ?|HB|HV)\s*\d+(?:[.,]\d+)?(?:\s*(?:\.{2,3}|…|-)\s*\d+(?:[.,]\d+)?)?",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"на\s+длине\s+\d+(?:[.,]\d+)?\s*мм", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\(\s*\d+(?:[.,]\d+)?\s*:\s*\d+(?:[.,]\d+)?\s*\)", " ", cleaned)
    cleaned = re.sub(r"\b\d+(?:[.,]\d+)?\s*:\s*\d+(?:[.,]\d+)?\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:Ra|Rz)\s*\d+(?:[.,]\d+)?", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(?:IT|АТ|AT|[HhJjSsKkGgMmNnPpFfDdEe])\s*\d{1,2}(?:\s*/\s*2)?\b",
        " ",
        cleaned,
    )
    cleaned = re.sub(r"(?m)^\s*\d+\.\s+", " ", cleaned)
    cleaned = re.sub(r"[±+\-]\s*0[.,]\d+", " ", cleaned)
    cleaned = re.sub(r"\b0[.,]\d+\b", " ", cleaned)
    cleaned = re.sub(r"\b\d+(?:[.,]\d+)?\s*(?:°|град\.?)", " ", cleaned, flags=re.IGNORECASE)

    for m in re.finditer(
        r"(?<![A-Za-zА-Яа-я0-9.,])\d+(?:[.,]\d+)?(?![A-Za-zА-Яа-я0-9]|[.,]\d)", cleaned
    ):
        tok = m.group(0).strip()
        try:
            val = float(tok.replace(",", "."))
        except ValueError:
            continue
        if val < 2.0 or val > 5000.0:
            continue
        if tok not in seen:
            seen.add(tok)
            found.append(tok)
    return found[:160]


def _collect_vlm_labels(vlm_texts: list[str]) -> list[str]:
    """Extract dimension labels strictly from VLM readouts (never OpenCV pixel boxes or passport JSON)."""
    return _extract_labels_from_notes("\n\n".join(t for t in vlm_texts if t))


@dataclass(frozen=True)
class CadModelProfile:
    """Universal, capability-driven profile of the active routed CAD vision model."""

    read_task: Any
    model_key: str | None
    provider: str
    provider_model: str
    thinking_supported: bool
    thinking_levels: tuple[str, ...]
    default_thinking_level: str | None
    supports_low_effort: bool
    max_context_tokens: int | None
    min_temperature: float | None
    allow_cloud: bool


def _resolve_cad_model_profile(router: Any | None = None) -> CadModelProfile:
    """Resolve active CAD model capabilities from routing, registry, and wire rules."""
    from app.ai.cad_recognize.spec_vectorize import _first_vision_model, _model_supports_thinking
    from app.ai.model_registry import ModelRegistry
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for
    from app.ai.thinking_params import effective_thinking_levels, minimum_safe_temperature

    cad_routing = get_routing_for(AITask.CAD_SPEC_READ)
    read_task = (
        AITask.CAD_SPEC_READ
        if getattr(cad_routing, "primary", None)
        else AITask.DRAWING_ANALYSIS_VLM
    )
    routing = cad_routing if read_task == AITask.CAD_SPEC_READ else get_routing_for(read_task)
    seeing_model, _can_see = _first_vision_model(read_task)

    cap = None
    live_registry = getattr(router, "registry", None)
    if live_registry is not None and seeing_model:
        cap = (getattr(live_registry, "models", None) or {}).get(seeing_model)
    if cap is None and seeing_model:
        try:
            yaml_reg = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
            cap = yaml_reg.models.get(seeing_model)
        except Exception:  # noqa: BLE001 — fall back to conservative defaults if YAML unavailable
            cap = None

    provider = cap.provider.value if (cap is not None and getattr(cap, "provider", None)) else ""
    provider_model = str(getattr(cap, "provider_model", "") or "") if cap is not None else ""
    thinking_supported = (
        bool(getattr(cap, "thinking_supported", False))
        if cap is not None
        else _model_supports_thinking(seeing_model)
    )
    curated_levels = list(getattr(cap, "thinking_levels", None) or []) if cap is not None else []
    thinking_levels = tuple(effective_thinking_levels(thinking_supported, provider, curated_levels))
    route_level = getattr(routing, "thinking_level", None)
    default_thinking_level = (
        str(route_level) if (route_level and str(route_level) in thinking_levels) else None
    )
    raw_ctx = getattr(cap, "max_context_tokens", None) if cap is not None else None
    max_context_tokens = int(raw_ctx) if isinstance(raw_ctx, int) and raw_ctx > 0 else None
    min_temperature = minimum_safe_temperature(provider, provider_model or seeing_model)
    allow_cloud = bool(
        getattr(routing, "cloud_override", False) or getattr(routing, "allow_cloud", False)
    )
    return CadModelProfile(
        read_task=read_task,
        model_key=seeing_model,
        provider=provider,
        provider_model=provider_model,
        thinking_supported=thinking_supported,
        thinking_levels=thinking_levels,
        default_thinking_level=default_thinking_level,
        supports_low_effort="low" in thinking_levels,
        max_context_tokens=max_context_tokens,
        min_temperature=min_temperature,
        allow_cloud=allow_cloud,
    )


def _extract_response_meta(resp: Any) -> tuple[str, str]:
    """Extract (finish_reason, thinking_text) from an OpenAI-compatible or Ollama AIResponse."""
    raw = getattr(resp, "raw", None)
    if not isinstance(raw, dict):
        return "", ""
    choices = raw.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        ch = choices[0]
        fr = str(ch.get("finish_reason") or "").strip().lower()
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        th = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
        return fr, th
    fr = str(raw.get("done_reason") or "").strip().lower()
    msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
    th = str(msg.get("thinking") or "").strip()
    return fr, th


def _has_unclosed_code_fence(text: str) -> bool:
    if not text:
        return False
    return text.count("```") % 2 == 1


def _stitch_code_continuation(base_text: str, chunk: str) -> str:
    """Append a continuation chunk to an interrupted fenced code block without duplicating fences."""
    tail = chunk or ""
    stripped = tail.lstrip()
    if stripped.startswith("```"):
        nl = stripped.find("\n")
        tail = stripped[nl + 1 :] if nl >= 0 else ""
    if not tail:
        return base_text
    # Deduplicate overlapping last line if the model echoed it at the start of continuation.
    base_lines = base_text.splitlines()
    tail_lines = tail.splitlines()
    if base_lines and tail_lines:
        last_b = base_lines[-1]
        first_t = tail_lines[0]
        if last_b.strip() and first_t.strip() == last_b.strip():
            tail = "\n" + "\n".join(tail_lines[1:])
        elif last_b.strip() and first_t.startswith(last_b) and len(last_b.strip()) >= 8:
            tail = first_t[len(last_b) :] + (
                "\n" + "\n".join(tail_lines[1:]) if len(tail_lines) > 1 else ""
            )
    return base_text + tail


async def _ask_vlm_free(
    prompt: str,
    image_b64: str | list[str],
    *,
    router: Any,
    confidential: bool = True,
    max_tokens: int = 4096,
    temperature: float = 0.1,
    timeout_s: float = 180.0,
    thinking: bool | None = False,
    thinking_level: str | None = None,
    expect_code: bool = False,
    json_schema: dict[str, Any] | None = None,
    reasoning_budget_tokens: int | None = None,
    meta_out: dict[str, Any] | None = None,
) -> str:
    """Call the routed vision model (free-form or strict json_schema)."""
    from app.ai.schemas import AIRequest, ChatMessage

    if isinstance(image_b64, (list, tuple)):
        images_list = [str(img) for img in image_b64 if str(img or "").strip()]
    else:
        images_list = [str(image_b64)] if str(image_b64 or "").strip() else []

    profile = _resolve_cad_model_profile(router)
    eff_thinking = None if (thinking and not profile.thinking_supported) else thinking
    eff_level: str | None = None
    if eff_thinking is True:
        if thinking_level and thinking_level in profile.thinking_levels:
            eff_level = thinking_level
        else:
            eff_level = profile.default_thinking_level

    eff_max_tokens = int(max_tokens)
    target_ctx = max(16384, eff_max_tokens + 8192)
    if profile.max_context_tokens is not None:
        eff_max_tokens = min(eff_max_tokens, max(1024, profile.max_context_tokens // 2))
        num_ctx = min(target_ctx, profile.max_context_tokens)
    else:
        num_ctx = target_ctx

    eff_timeout_s = max(float(timeout_s), 600.0 if eff_thinking else 300.0)
    inf_params: dict[str, Any] = {"num_ctx": num_ctx}
    # For thinking calls on Strata (e.g. NemoChonk-Nano-95B-A7B), let the engine's
    # model-card sampling (temperature=1.0, top_p=1.0, min_p=0.005) apply instead
    # of forcing near-greedy temperature=0.1 that triggers circular reasoning loops.
    if not (eff_thinking is True and profile.provider == "strata" and temperature <= 0.25):
        if profile.min_temperature is None or temperature >= profile.min_temperature:
            inf_params["temperature"] = temperature
    if eff_thinking is True and profile.provider == "strata":
        if reasoning_budget_tokens is not None:
            inf_params["reasoning_budget_tokens"] = max(256, int(reasoning_budget_tokens))
        elif expect_code:
            # Reserve at least half of eff_max_tokens for final Python code output so
            # reasoning never exhausts the token budget and forces a truncated reply.
            inf_params["reasoning_budget_tokens"] = max(4096, min(14336, eff_max_tokens // 2))
        else:
            inf_params["reasoning_budget_tokens"] = min(2048, max(1024, eff_max_tokens // 3))

    req_metadata: dict[str, Any] = {"json_schema": json_schema} if json_schema else {}

    def _make_req(imgs: list[str]) -> AIRequest:
        return AIRequest(
            task=profile.read_task,
            messages=[ChatMessage(role="user", content=prompt)],
            images=imgs,
            confidential=confidential,
            allow_cloud=profile.allow_cloud,
            preferred_model=profile.model_key,
            thinking=eff_thinking,
            thinking_level=eff_level,
            max_output_tokens=eff_max_tokens,
            inference_params=inf_params,
            metadata=dict(req_metadata),
        )

    try:
        async with asyncio.timeout(eff_timeout_s):
            resp = await router.run(_make_req(images_list))
    except Exception as multi_exc:  # noqa: BLE001
        err_low = str(multi_exc).lower()
        is_img_oom = len(images_list) > 1 and (
            "image_failed" in err_low
            or "out of memory" in err_low
            or "cudamalloc" in err_low
            or "too many images" in err_low
        )
        if not is_img_oom:
            raise
        logger.warning(
            "cad_vlm_multi_image_fallback_single",
            image_count=len(images_list),
            error=str(multi_exc)[:180],
        )
        async with asyncio.timeout(eff_timeout_s):
            resp = await router.run(_make_req([images_list[0]]))
    acc_text = (resp.text or "").strip()
    finish_reason, thinking_text = _extract_response_meta(resp)
    continuations = 0

    if (
        expect_code
        and acc_text
        and (finish_reason == "length" or _has_unclosed_code_fence(acc_text))
    ):
        for _cont_idx in range(2):
            if finish_reason != "length" and not _has_unclosed_code_fence(acc_text):
                break
            cont_max_tokens = 8192
            if profile.max_context_tokens is not None:
                cont_max_tokens = min(cont_max_tokens, max(1024, profile.max_context_tokens // 4))
            cont_req = AIRequest(
                task=profile.read_task,
                messages=[
                    ChatMessage(role="user", content=prompt),
                    ChatMessage(role="assistant", content=acc_text),
                    ChatMessage(
                        role="user",
                        content=(
                            "Твой предыдущий ответ оборвался по лимиту токенов. "
                            "Продолжи Python-код СТРОГО с оборванного символа/строки без повторения "
                            "уже написанного начала и закрой блок ```."
                        ),
                    ),
                ],
                images=[],
                confidential=confidential,
                allow_cloud=profile.allow_cloud,
                preferred_model=profile.model_key,
                thinking=False,
                thinking_level=None,
                max_output_tokens=cont_max_tokens,
                inference_params=inf_params,
                metadata={},
            )
            try:
                async with asyncio.timeout(max(120.0, float(timeout_s))):
                    cont_resp = await router.run(cont_req)
            except Exception as cont_exc:  # noqa: BLE001
                logger.warning("cad_vlm_continuation_failed", error=str(cont_exc)[:180])
                break
            chunk = cont_resp.text or ""
            if not chunk.strip():
                break
            acc_text = _stitch_code_continuation(acc_text, chunk)
            finish_reason, _ = _extract_response_meta(cont_resp)
            continuations += 1
            logger.info(
                "cad_vlm_code_continued",
                continuation=continuations,
                total_chars=len(acc_text),
                finish_reason=finish_reason,
            )

    if meta_out is not None:
        meta_out["thinking"] = thinking_text
        meta_out["finish_reason"] = finish_reason
        meta_out["continuations"] = continuations
    return acc_text.strip()


async def _compile_with_isolation(
    candidate: FeatureTreeCandidate,
    *,
    max_calls: int = 12,
) -> tuple[Any, FeatureTreeCandidate, list[str]]:
    """Compile candidate on FreeCAD cad-kernel, isolating rejected secondary ops in O(log N)."""
    from app.services.cad_kernel import CadKernelRejected, compile_candidate

    try:
        artifacts = await compile_candidate(
            candidate, confirm_assumptions=True, metadata={"source": "cad_api"}
        )
        return artifacts, candidate, []
    except CadKernelRejected as root_err:
        if len(candidate.features) <= 1:
            raise
        base_kinds = {
            "extrude",
            "revolve",
            "loft",
            "sweep",
            "brep",
            "intersect",
            "cut_prism",
            "boolean",
        }
        bases = [f for f in candidate.features if f.kind in base_kinds]
        secondary = [f for f in candidate.features if f.kind not in base_kinds]
        if not bases or not secondary:
            raise
        kept = list(bases)
        kept_artifacts = await compile_candidate(
            candidate.model_copy(update={"features": kept}),
            confirm_assumptions=True,
            metadata={"source": "cad_api"},
        )
        dropped: list[str] = []
        if len(secondary) == 1:
            dropped.append(f"{secondary[0].kind}: {str(root_err)[:90]}")
            return kept_artifacts, candidate.model_copy(update={"features": kept}), dropped
        calls = 1

        async def _add_chunk(chunk: list[Any]) -> None:
            nonlocal kept_artifacts, calls
            if not chunk:
                return
            if calls >= max_calls:
                dropped.append(f"{len(chunk)} доп. элементов пропущено (лимит изоляции)")
                return
            trial = candidate.model_copy(update={"features": [*kept, *chunk]})
            calls += 1
            try:
                kept_artifacts = await compile_candidate(
                    trial, confirm_assumptions=True, metadata={"source": "cad_api"}
                )
                kept.extend(chunk)
            except CadKernelRejected as feat_err:
                if len(chunk) == 1:
                    dropped.append(f"{chunk[0].kind}: {str(feat_err)[:90]}")
                    return
                mid = len(chunk) // 2
                await _add_chunk(chunk[:mid])
                await _add_chunk(chunk[mid:])

        mid = len(secondary) // 2
        await _add_chunk(secondary[:mid])
        await _add_chunk(secondary[mid:])
        return kept_artifacts, candidate.model_copy(update={"features": kept}), dropped


def _detect_portrait_gost_rotation(arr: Any) -> str | None:
    """Detect whether a portrait GOST drawing is an upright A4 sheet or a sideways landscape scan.

    Returns ``"NONE"`` (upright portrait A4 with horizontal bottom stamp), ``"90_CW"`` (landscape
    scanned 90° CCW, vertical stamp in top-right), ``"90_CCW"`` (landscape scanned 90° CW, vertical
    stamp in bottom-left), or ``None`` when no clear GOST stamp ruling grid is present.
    """
    import cv2
    import numpy as np

    gray = np.asarray(arr)
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_RGB2GRAY)
    h, w = gray.shape[:2]
    if h < 200 or w < 200:
        return None
    ink = (gray < 200).astype(np.uint8)
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, w // 8), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(25, h // 8)))
    hlines = cv2.morphologyEx(ink, cv2.MORPH_OPEN, hk)
    vlines = cv2.morphologyEx(ink, cv2.MORPH_OPEN, vk)

    bot_h = float(hlines[int(h * 0.76) : int(h * 0.99), int(w * 0.08) : int(w * 0.99)].mean())
    tr_v = float(vlines[int(h * 0.01) : int(h * 0.52), int(w * 0.66) : int(w * 0.99)].mean())
    tr_h = float(hlines[int(h * 0.01) : int(h * 0.52), int(w * 0.66) : int(w * 0.99)].mean())
    bl_v = float(vlines[int(h * 0.48) : int(h * 0.99), int(w * 0.01) : int(w * 0.34)].mean())
    bl_h = float(hlines[int(h * 0.48) : int(h * 0.99), int(w * 0.01) : int(w * 0.34)].mean())

    if max(bot_h, tr_v, bl_v) < 0.008:
        return None
    if tr_v > bot_h * 1.15 and tr_v > tr_h * 1.25 and tr_v > bl_v * 1.15:
        return "90_CW"
    if bl_v > bot_h * 1.15 and bl_v > bl_h * 1.25 and bl_v > tr_v * 1.15:
        return "90_CCW"
    if bot_h >= max(tr_v, bl_v):
        return "NONE"
    return None


_STAGE1_THINKING_ZONES_ONLY: bool = True


def _map_zone_bbox_to_sheet(
    bbox_in_zone: Any,
    zone_box: tuple[int, int, int, int],
    enc_size: tuple[int, int],
    sheet_size: tuple[int, int],
) -> list[float]:
    """Map a zone-relative bbox (0..1000 normalized or encoded pixels) to full-sheet pixels."""
    zx0, zy0, zx1, zy1 = zone_box
    zw = max(1.0, float(zx1 - zx0))
    zh = max(1.0, float(zy1 - zy0))
    sw, sh = float(max(1, sheet_size[0])), float(max(1, sheet_size[1]))
    ew, eh = float(max(1, enc_size[0])), float(max(1, enc_size[1]))

    if not isinstance(bbox_in_zone, (list, tuple)) or len(bbox_in_zone) < 4:
        return [
            round(float(zx0), 1),
            round(float(zy0), 1),
            round(float(zx1), 1),
            round(float(zy1), 1),
        ]
    try:
        vals = [float(bbox_in_zone[i]) for i in range(4)]
    except (TypeError, ValueError):
        return [
            round(float(zx0), 1),
            round(float(zy0), 1),
            round(float(zx1), 1),
            round(float(zy1), 1),
        ]

    x0, y0, x1, y1 = vals
    if max(vals) <= 1005.0 and min(vals) >= -5.0:
        sx0 = zx0 + (x0 / 1000.0) * zw
        sy0 = zy0 + (y0 / 1000.0) * zh
        sx1 = zx0 + (x1 / 1000.0) * zw
        sy1 = zy0 + (y1 / 1000.0) * zh
    else:
        sx0 = zx0 + (x0 / ew) * zw
        sy0 = zy0 + (y0 / eh) * zh
        sx1 = zx0 + (x1 / ew) * zw
        sy1 = zy0 + (y1 / eh) * zh

    lo_x, hi_x = max(0.0, min(sx0, sx1)), min(sw, max(sx0, sx1))
    lo_y, hi_y = max(0.0, min(sy0, sy1)), min(sh, max(sy0, sy1))
    return [round(lo_x, 1), round(lo_y, 1), round(hi_x, 1), round(hi_y, 1)]


def _match_region_for_bbox(
    bbox_px: list[float],
    detected_regions: list[dict[str, Any]],
) -> str | None:
    """Bind a sheet-space label bbox to its enclosing or nearest detected view region."""
    if not detected_regions or len(bbox_px) < 4:
        return None
    cx = 0.5 * (bbox_px[0] + bbox_px[2])
    cy = 0.5 * (bbox_px[1] + bbox_px[3])
    best_name: str | None = None
    best_dist = 48.0
    for reg in detected_regions:
        if not isinstance(reg, dict):
            continue
        box = reg.get("box") or reg.get("bbox")
        if not isinstance(box, (list, tuple)) or len(box) < 4:
            continue
        rx0, ry0, rx1, ry1 = (float(box[i]) for i in range(4))
        name = str(reg.get("name") or reg.get("role") or "").strip() or None
        if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
            return name
        dx = max(rx0 - cx, 0.0, cx - rx1)
        dy = max(ry0 - cy, 0.0, cy - ry1)
        dist = math.hypot(dx, dy)
        if dist <= best_dist:
            best_dist = dist
            best_name = name
    return best_name


def _zone_has_dimension_ink(z_img: Any) -> bool:
    """Return True when a zone crop contains non-trivial dark ink worth reasoning over."""
    try:
        import numpy as np

        gray = np.asarray(z_img.convert("L"))
        if gray.size == 0:
            return False
        return float((gray < 210).mean()) >= 0.001
    except Exception:  # noqa: BLE001
        return True


def _extract_json_dict(raw_txt: str) -> dict[str, Any] | None:
    txt = (raw_txt or "").strip()
    if not txt:
        return None
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```\s*$", "", txt)
    start = txt.find("{")
    end = txt.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(txt[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _parse_zone_readout(
    raw_txt: str,
    *,
    zone_title: str,
    zone_box: tuple[int, int, int, int],
    enc_size: tuple[int, int],
    sheet_size: tuple[int, int],
    detected_regions: list[dict[str, Any]],
    next_label_idx: int,
) -> tuple[str, list[LabelEntry], str | None, bool]:
    """Parse structured JSON zone readout into readable notes + LabelEntry list, with text fallback."""
    from app.ai.cad_views.labels import parse_label

    data = _extract_json_dict(raw_txt)
    entries: list[LabelEntry] = []
    idx = next_label_idx

    if data is not None and isinstance(data.get("labels"), list):
        sheet_kind = str(data.get("sheet_kind") or "detail").strip().lower()
        tb_notes = str(data.get("title_block_notes") or "").strip()
        views_notes = str(data.get("views_notes") or "").strip()
        tech_reqs = [
            str(t).strip() for t in (data.get("technical_requirements") or []) if str(t).strip()
        ]

        note_lines: list[str] = []
        if sheet_kind in ("detail", "assembly", "scheme"):
            note_lines.append(f"SHEET_KIND: {sheet_kind}")
        if tb_notes:
            note_lines.append(f"Штамп: {tb_notes}")
        if views_notes:
            note_lines.append(f"Виды и разрезы: {views_notes}")

        label_lines: list[str] = []
        for item in data.get("labels") or []:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            raw_bbox = item.get("bbox_in_zone")
            bbox_in_zone = (
                [round(float(v), 1) for v in raw_bbox[:4]]
                if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) >= 4
                else [0.0, 0.0, 1000.0, 1000.0]
            )
            bbox_px = _map_zone_bbox_to_sheet(bbox_in_zone, zone_box, enc_size, sheet_size)
            view_hint = str(item.get("view_hint") or "").strip()
            kind = str(item.get("kind") or "note").strip().lower()
            view_id = _match_region_for_bbox(bbox_px, detected_regions)
            parsed_obj = parse_label(txt)
            parsed_dict = {
                "kind": parsed_obj.kind,
                "value": parsed_obj.value,
                "fit": parsed_obj.fit,
                "surface": parsed_obj.surface,
                "depth": parsed_obj.depth,
                "count": parsed_obj.count,
                "pitch": parsed_obj.pitch,
                "angle": parsed_obj.angle,
            }
            entries.append(
                LabelEntry(
                    id=f"lbl_{idx}",
                    text=txt,
                    bbox_px=bbox_px,
                    bbox_in_zone=bbox_in_zone,
                    zone_title=zone_title,
                    view_hint=view_hint,
                    view_id=view_id,
                    kind=kind,
                    parsed=parsed_dict,
                )
            )
            idx += 1
            loc_tag = f" [{view_hint}]" if view_hint else ""
            label_lines.append(f"- {txt}{loc_tag}")

        if label_lines:
            note_lines.append("Надписи и размеры:\n" + "\n".join(label_lines))
        if tech_reqs:
            note_lines.append("Технические требования:\n" + "\n".join(tech_reqs))
        return "\n".join(note_lines).strip(), entries, sheet_kind, True

    # Plain-text fallback (compatibility with non-JSON responses and unit-test mocks)
    fallback_box = [float(v) for v in zone_box]
    for tok in _extract_labels_from_notes(raw_txt, structured_only=False):
        parsed_obj = parse_label(tok)
        entries.append(
            LabelEntry(
                id=f"lbl_{idx}",
                text=tok,
                bbox_px=list(fallback_box),
                bbox_in_zone=[0.0, 0.0, 1000.0, 1000.0],
                zone_title=zone_title,
                view_hint="",
                view_id=_match_region_for_bbox(fallback_box, detected_regions),
                kind=parsed_obj.kind,
                parsed={"kind": parsed_obj.kind, "value": parsed_obj.value},
            )
        )
        idx += 1
    return raw_txt, entries, None, False


def _dedup_label_registry(entries: list[LabelEntry]) -> LabelRegistry:
    """Deduplicate identical labels captured in overlapping zone bands (within 28 px)."""
    kept: list[LabelEntry] = []
    for cand in entries:
        norm_c = re.sub(r"\s+", " ", cand.text.strip()).lower().replace(",", ".")
        cx = 0.5 * (cand.bbox_px[0] + cand.bbox_px[2])
        cy = 0.5 * (cand.bbox_px[1] + cand.bbox_px[3])
        dup = False
        for prev in kept:
            norm_p = re.sub(r"\s+", " ", prev.text.strip()).lower().replace(",", ".")
            if norm_c != norm_p:
                continue
            px = 0.5 * (prev.bbox_px[0] + prev.bbox_px[2])
            py = 0.5 * (prev.bbox_px[1] + prev.bbox_px[3])
            if math.hypot(cx - px, cy - py) <= 28.0:
                dup = True
                break
        if not dup:
            kept.append(cand)
    for new_idx, item in enumerate(kept, start=1):
        item.id = f"lbl_{new_idx}"
    return LabelRegistry(items=kept)


async def read_drawing_sheet(
    gray: Any,
    *,
    router: Any,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    record: Any | None = None,
    stage_prefix: str = "cad_api",
    vlm_model_name: str | None = None,
    thinking_zones_only: bool | None = None,
) -> SheetReading:
    """Shared Stage 1: rotated vertical readout, auto-rotation, and structured zone reading."""
    import numpy as np
    from PIL import Image

    model_name = vlm_model_name or _resolve_cad_vlm_model()
    use_read_thinking = _cad_thinking_enabled()
    zones_only_thinking = (
        _STAGE1_THINKING_ZONES_ONLY if thinking_zones_only is None else bool(thinking_zones_only)
    )
    rot_thinking = use_read_thinking and not zones_only_thinking

    async def _log(
        stage: str, status: str, msg: str, details: dict[str, Any] | None = None
    ) -> None:
        if record is not None:
            await record(stage, status, msg, details or {})

    arr = np.asarray(gray)
    pil_full = Image.fromarray(arr).convert("RGB")
    notes: list[str] = []

    read_stage = f"{stage_prefix}.read"
    await _log(
        read_stage,
        "started",
        "Чтение чертежа в высоком разрешении (вертикальные размеры + зоны)",
    )
    zone_texts: list[str] = []
    vlm_texts: list[str] = []
    rotated_vlm_texts: list[str] = []
    upright_vlm_texts: list[str] = []
    raw_registry_entries: list[LabelEntry] = []
    structured_sheet_kinds: list[str] = []
    rotated_90_cw = pil_full.transpose(Image.Transpose.ROTATE_270)
    rot_txt = ""
    try:
        rot_meta: dict[str, Any] = {}
        rot_txt = _sanitize_vlm_readout(
            await _ask_vlm_free(
                _ROTATED_READ_PROMPT,
                _encode_pil_png(rotated_90_cw, 1600),
                router=router,
                confidential=confidential,
                max_tokens=6144 if rot_thinking else 3072,
                temperature=0.1,
                timeout_s=220.0 if rot_thinking else 140.0,
                thinking=rot_thinking,
                reasoning_budget_tokens=1536 if rot_thinking else None,
                meta_out=rot_meta,
            )
        )
        await _log(
            read_stage,
            "running",
            "Прочитаны вертикальные размеры (поворот 90°)",
            {
                "_model_output": {
                    "kind": read_stage,
                    "model": model_name,
                    "prompt": _ROTATED_READ_PROMPT,
                    "answer": rot_txt,
                    "thinking": rot_meta.get("thinking", ""),
                    "parsed": bool(rot_txt),
                }
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_api_rotated_read_failed", error=str(exc)[:200])

    rot_match = re.search(
        r"(?im)^\s*(?:[-*]\s*)?SHEET_ROTATION_NEEDED\s*:\s*(90_CW|90_CCW)\b", rot_txt
    )
    effective_rot = "NONE"
    if pil_full.height > pil_full.width * 1.15:
        cv_rot = _detect_portrait_gost_rotation(arr)
        if cv_rot is not None:
            effective_rot = cv_rot
        elif rot_match:
            effective_rot = rot_match.group(1).upper()
    if effective_rot in ("90_CW", "90_CCW"):
        rot_dir = effective_rot
        if rot_dir == "90_CW":
            pil_full = rotated_90_cw
            arr = np.rot90(arr, k=-1).copy()
            notes.append(
                "исходный скан был повёрнут на 90° против часовой — автоматически выровнен по штампу"
            )
        else:
            pil_full = pil_full.transpose(Image.Transpose.ROTATE_90)
            arr = np.rot90(arr, k=1).copy()
            notes.append(
                "исходный скан был повёрнут на 90° по часовой — автоматически выровнен по штампу"
            )
        try:
            vert_after_rot = _sanitize_vlm_readout(
                await _ask_vlm_free(
                    _ROTATED_READ_PROMPT,
                    _encode_pil_png(pil_full.transpose(Image.Transpose.ROTATE_270), 1600),
                    router=router,
                    confidential=confidential,
                    max_tokens=6144 if rot_thinking else 3072,
                    temperature=0.1,
                    timeout_s=220.0 if rot_thinking else 120.0,
                    thinking=rot_thinking,
                    reasoning_budget_tokens=1536 if rot_thinking else None,
                )
            )
            if vert_after_rot:
                zone_texts.append(
                    f"=== ВЕРТИКАЛЬНЫЕ РАЗМЕРЫ ЛИСТА (после выравнивания, поворот 90°) ===\n{vert_after_rot}"
                )
                vlm_texts.append(vert_after_rot)
                rotated_vlm_texts.append(vert_after_rot)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_api_post_rotate_read_failed", error=str(exc)[:200])
    elif rot_txt:
        # Strip control flags (SHEET_ROTATION_NEEDED / SHEET_KIND / UNDERDETERMINED_SINGLE_VIEW)
        # from the rotated pass so sideways misclassifications on an already-upright sheet never
        # pollute Stage-2 synthesis notes.
        clean_rot_lines = [
            ln
            for ln in rot_txt.splitlines()
            if not re.match(
                r"^\s*(?:[-*•]\s*)?(?:SHEET_ROTATION_NEEDED|SHEET_KIND|UNDERDETERMINED_SINGLE_VIEW)\s*:",
                ln,
                flags=re.IGNORECASE,
            )
        ]
        clean_rot = "\n".join(clean_rot_lines).strip()
        if clean_rot:
            zone_texts.append(
                f"=== ВЕРТИКАЛЬНЫЕ РАЗМЕРЫ ЛИСТА (прочитано с поворотом 90°) ===\n{clean_rot}"
            )
            vlm_texts.append(clean_rot)
            rotated_vlm_texts.append(clean_rot)

    sheet_analysis = _analyze_sheet_regions_and_geometry(arr, pil_full)
    zones = sheet_analysis["zones"]
    zone_boxes = sheet_analysis.get("zone_boxes") or [
        (0, 0, pil_full.width, pil_full.height)
    ] * len(zones)
    detected_regions = sheet_analysis["regions"]
    geometry_hint = sheet_analysis["geometry_hint"]
    if geometry_hint:
        zone_texts.append(geometry_hint)

    async def _ask_zone(z_img: Any, max_side: int) -> tuple[str, dict[str, Any]]:
        z_think = use_read_thinking and _zone_has_dimension_ink(z_img)
        z_meta: dict[str, Any] = {}
        encoded = _encode_pil_png(z_img, max_side)
        try:
            raw = await _ask_vlm_free(
                _ZONE_READ_PROMPT,
                encoded,
                router=router,
                confidential=confidential,
                max_tokens=8192 if z_think else 4096,
                temperature=0.1,
                timeout_s=240.0 if z_think else 150.0,
                thinking=z_think,
                json_schema=ZONE_READING_JSON_SCHEMA,
                reasoning_budget_tokens=2048 if z_think else None,
                meta_out=z_meta,
            )
            return raw, z_meta
        except TypeError:
            # Compatibility with unit-test fakes that do not accept new kwargs.
            raw = await _ask_vlm_free(
                _ZONE_READ_PROMPT,
                encoded,
                router=router,
                confidential=confidential,
                max_tokens=8192 if z_think else 4096,
                temperature=0.1,
                timeout_s=240.0 if z_think else 150.0,
                thinking=z_think,
            )
            return raw, z_meta
        except Exception as schema_exc:  # noqa: BLE001
            err_low = str(schema_exc).lower()
            if "schema" in err_low or "response_format" in err_low or "400" in err_low:
                logger.info("cad_api_zone_schema_fallback_text", error=str(schema_exc)[:160])
                raw = await _ask_vlm_free(
                    _ZONE_READ_PROMPT,
                    encoded,
                    router=router,
                    confidential=confidential,
                    max_tokens=8192 if z_think else 4096,
                    temperature=0.1,
                    timeout_s=240.0 if z_think else 150.0,
                    thinking=z_think,
                    reasoning_budget_tokens=2048 if z_think else None,
                    meta_out=z_meta,
                )
                return raw, z_meta
            raise

    structured_label_texts: list[str] = []
    plain_upright_texts: list[str] = []

    for (z_title, z_img), z_box in zip(zones, zone_boxes):
        try:
            raw_zone, z_meta = await _ask_zone(z_img, 1800)
            txt = _sanitize_vlm_readout(raw_zone)
            formatted_txt, z_entries, z_kind, z_structured = _parse_zone_readout(
                txt,
                zone_title=z_title,
                zone_box=z_box,
                enc_size=z_img.size,
                sheet_size=pil_full.size,
                detected_regions=detected_regions,
                next_label_idx=len(raw_registry_entries) + 1,
            )
            raw_registry_entries.extend(z_entries)
            if z_structured:
                structured_label_texts.extend(e.text for e in z_entries if e.text)
            elif formatted_txt:
                plain_upright_texts.append(formatted_txt)
            if z_kind:
                structured_sheet_kinds.append(z_kind)
            await _log(
                read_stage,
                "running",
                f"Прочитана зона: {z_title[:80]}",
                {
                    "_model_output": {
                        "kind": read_stage,
                        "model": model_name,
                        "prompt": f"[{z_title}]\n{_ZONE_READ_PROMPT}",
                        "answer": formatted_txt,
                        "thinking": z_meta.get("thinking", ""),
                        "parsed": bool(formatted_txt),
                    }
                },
            )
            if formatted_txt:
                zone_texts.append(f"=== {z_title} ===\n{formatted_txt}")
                vlm_texts.append(formatted_txt)
                upright_vlm_texts.append(formatted_txt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_api_zone_read_failed", zone=z_title, error=str(exc)[:200])

    # Fallback full-sheet upright read if all high-res zone crops failed (e.g. transient OOM).
    fallback_upright_ok = False
    if not upright_vlm_texts:
        try:
            raw_fb, fb_meta = await _ask_zone(pil_full, 1540)
            fb_txt = _sanitize_vlm_readout(raw_fb)
            formatted_fb, fb_entries, fb_kind, fb_structured = _parse_zone_readout(
                fb_txt,
                zone_title="ВЕСЬ ЛИСТ (резервное чтение)",
                zone_box=(0, 0, pil_full.width, pil_full.height),
                enc_size=pil_full.size,
                sheet_size=pil_full.size,
                detected_regions=detected_regions,
                next_label_idx=len(raw_registry_entries) + 1,
            )
            raw_registry_entries.extend(fb_entries)
            if fb_structured:
                structured_label_texts.extend(e.text for e in fb_entries if e.text)
            elif formatted_fb:
                plain_upright_texts.append(formatted_fb)
            if fb_kind:
                structured_sheet_kinds.append(fb_kind)
            if formatted_fb:
                fallback_upright_ok = True
                zone_texts.append(f"=== ВЕСЬ ЛИСТ (резервное чтение) ===\n{formatted_fb}")
                vlm_texts.append(formatted_fb)
                upright_vlm_texts.append(formatted_fb)
                await _log(
                    read_stage,
                    "running",
                    "Выполнено резервное чтение всего листа в прямой ориентации",
                    {
                        "_model_output": {
                            "kind": read_stage,
                            "model": model_name,
                            "prompt": f"[ВЕСЬ ЛИСТ — резерв]\n{_ZONE_READ_PROMPT}",
                            "answer": formatted_fb,
                            "thinking": fb_meta.get("thinking", ""),
                            "parsed": True,
                        }
                    },
                )
        except Exception as fb_exc:  # noqa: BLE001
            logger.warning("cad_api_fallback_upright_read_failed", error=str(fb_exc)[:200])

    incomplete_reading = (not upright_vlm_texts) or (
        len(zones) >= 2 and not fallback_upright_ok and len(upright_vlm_texts) * 2 < len(zones)
    )
    label_registry = _dedup_label_registry(raw_registry_entries)

    merged_notes = "\n\n".join(zone_texts).strip()
    if seed_passport and isinstance(seed_passport, dict):
        merged_notes = (
            f"=== ПАСПОРТ ЧЕРТЕЖА ===\n{json.dumps(seed_passport, ensure_ascii=False)}\n\n"
            + merged_notes
        )
    all_read_text = f"{rot_txt}\n" + "\n\n".join(vlm_texts)
    if upright_vlm_texts:
        # Take bare linear numbers strictly from structured label texts (and plain-text
        # fallback zones) so view_hint/views_notes prose numbers and sideways OCR typos
        # on the 90°-rotated pass never pollute hard checks, while still keeping structured
        # callouts (Ø..., M..., R..., N отв., c×45°) from all upright/rotated passes.
        merged_labels: list[str] = []
        seen_labels: set[str] = set()
        for tok in [
            *_extract_labels_from_notes("\n".join(structured_label_texts), structured_only=False),
            *_extract_labels_from_notes("\n\n".join(plain_upright_texts), structured_only=False),
            *_extract_labels_from_notes("\n\n".join(upright_vlm_texts), structured_only=True),
            *_extract_labels_from_notes("\n\n".join(rotated_vlm_texts), structured_only=True),
        ]:
            if tok not in seen_labels:
                seen_labels.add(tok)
                merged_labels.append(tok)
        extracted_labels = merged_labels[:160]
    else:
        extracted_labels = _collect_vlm_labels(vlm_texts)
    scheme_source = "\n\n".join(upright_vlm_texts) if upright_vlm_texts else all_read_text
    is_scheme_decl = bool(
        re.search(r"(?im)^\s*(?:[-*]\s*)?SHEET_KIND\s*:\s*scheme\b", scheme_source)
    ) or (bool(structured_sheet_kinds) and all(k == "scheme" for k in structured_sheet_kinds))
    all_read_low = all_read_text.lower()
    has_mech_diams = any(
        t.startswith(("Ø", "ø", "⌀", "M", "М", "R")) for t in extracted_labels
    ) or ("развёртк" in all_read_low or "развертк" in all_read_low)
    is_scheme = is_scheme_decl and not has_mech_diams
    if is_scheme:
        await _log(read_stage, "completed", "Обнаружена 2D-схема (не 3D-деталь)")
    else:
        await _log(
            read_stage,
            "completed",
            f"Прочитано зон: {len(vlm_texts)}, извлечено размерных обозначений: {len(extracted_labels)}",
            {
                "zones": len(vlm_texts),
                "labels_count": len(extracted_labels),
                "registry_count": len(label_registry.items),
                "incomplete_reading": incomplete_reading,
            },
        )

    overview_b64 = _encode_pil_png(pil_full, 1800)
    zone_b64s = [
        _encode_pil_png(z_img, 1120, max_pixels=1_100_000)
        for _z_title, z_img in zones[:3]
        if len(zones) > 1
    ]
    return SheetReading(
        arr=arr,
        pil_full=pil_full,
        overview_b64=overview_b64,
        merged_notes=merged_notes,
        extracted_labels=extracted_labels,
        detected_regions=detected_regions,
        notes=notes,
        is_scheme=is_scheme,
        vlm_model_name=model_name,
        incomplete_reading=incomplete_reading,
        zone_b64s=zone_b64s,
        label_registry=label_registry,
    )


async def run_cad_api_pipeline(
    gray: Any,
    *,
    router: Any | None = None,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    record: Any | None = None,
    enable_visual_audit: bool = True,
    budget_s: float = 1800.0,
    precomputed_reading: SheetReading | None = None,
) -> CadApiPipelineResult:
    """Run the full Hermes-style FreeCAD API 3D construction pipeline on a raster sheet."""
    from app.services.cad_kernel import (
        CadKernelError,
        CadKernelUnavailable,
        compile_candidate,
        project_candidate,
    )

    deadline = time.monotonic() + max(60.0, float(budget_s))

    if router is None:
        from app.ai.router import ai_router

        router = ai_router

    vlm_model_name = _resolve_cad_vlm_model()

    async def _log(
        stage: str, status: str, msg: str, details: dict[str, Any] | None = None
    ) -> None:
        if record is not None:
            await record(stage, status, msg, details or {})

    if precomputed_reading is not None:
        reading = precomputed_reading
        notes = list(reading.notes)
        notes.append("повторно использованы прочитанные зоны Stage 1")
        await _log(
            "cad_api.read",
            "completed",
            "Повторно использованы прочитанные зоны Stage 1",
            {"reused": True},
        )
    else:
        reading = await read_drawing_sheet(
            gray,
            router=router,
            confidential=confidential,
            seed_passport=seed_passport,
            record=record,
            stage_prefix="cad_api",
            vlm_model_name=vlm_model_name,
        )
        notes = list(reading.notes)
    arr = reading.arr
    merged_notes = reading.merged_notes
    extracted_labels = reading.extracted_labels
    detected_regions = reading.detected_regions
    if reading.is_scheme:
        return CadApiPipelineResult(
            ok=False,
            refused=True,
            reason="Лист является 2D-схемой; построение 3D-тела неприменимо",
            sheet_kind="scheme",
            build_status="refused",
            labels=extracted_labels,
            label_registry=reading.label_registry.to_dict(),
            notes=notes,
        )

    # Stage 2: Turn 1 CadBuilder script synthesis on full overview (2048 px) + high-res notes
    overview_b64 = reading.overview_b64
    synth_prompt = _SYNTHESIS_PROMPT.format(
        digitization_hint=_digitization_type_hint(digitization_type),
        cheatsheet=_CAD_API_CHEATSHEET,
        zone_notes=merged_notes or "(выписка зон пуста — читай размеры напрямую с обзорного листа)",
    )
    await _log(
        "cad_api.synth", "started", "Синтез параметрического скрипта FreeCAD API (CadBuilder)"
    )
    turns = 1
    use_thinking = _cad_thinking_enabled()
    model_profile = _resolve_cad_model_profile(router)
    synth_max_tokens = 28672 if use_thinking else 8192
    synth_images: str | list[str] = (
        [overview_b64, *reading.zone_b64s[:3]] if reading.zone_b64s else overview_b64
    )
    synth_meta: dict[str, Any] = {}
    raw_reply = await _ask_vlm_free(
        synth_prompt,
        synth_images,
        router=router,
        confidential=confidential,
        max_tokens=synth_max_tokens,
        temperature=0.1,
        timeout_s=300.0,
        thinking=use_thinking,
        expect_code=True,
        meta_out=synth_meta,
    )
    code = extract_python_code(raw_reply)
    await _log(
        "cad_api.synth",
        "completed" if bool(code.strip()) else "warning",
        "Скрипт FreeCAD API сгенерирован"
        if code.strip()
        else "Модель вернула пустой ответ без кода",
        {
            "code_chars": len(code),
            "_model_output": {
                "kind": "cad_api.synth",
                "model": vlm_model_name,
                "prompt": synth_prompt,
                "answer": raw_reply,
                "thinking": synth_meta.get("thinking", ""),
                "parsed": bool(code.strip()),
            },
        },
    )

    # Stage 3: Execute + FreeCAD compile with up to 3 automatic error-repair turns
    build_res: CadApiBuildResult | None = None
    artifacts: Any = None
    candidate: FeatureTreeCandidate | None = None
    last_error = ""
    error_history: list[str] = []
    unavail_retries = 0
    dropped_reasons: list[str] = []

    for attempt in range(4):
        attempt_build: CadApiBuildResult | None = None
        remaining_s = deadline - time.monotonic()
        is_final_fallback = attempt == 3 or (attempt > 0 and remaining_s < 100.0)
        try:
            if not code.strip():
                raise CadApiScriptError(
                    "пустой ответ модели (вероятно, лимит токенов ушёл на рассуждение)"
                )
            attempt_build = execute_cad_api_script(
                code,
                allow_trailing_recovery=is_final_fallback,
                soft_asserts=is_final_fallback,
            )
            if attempt_build.refused:
                await _log(
                    "cad_api.synth",
                    "completed",
                    f"Честный отказ модели: {attempt_build.refusal_reason}",
                )
                return CadApiPipelineResult(
                    ok=False,
                    refused=True,
                    reason=attempt_build.refusal_reason,
                    build_status="refused",
                    part_info=attempt_build.part_info,
                    pmi=attempt_build.pmi,
                    labels=extracted_labels,
                    label_registry=reading.label_registry.to_dict(),
                    code=attempt_build.code,
                    notes=attempt_build.notes,
                    turns=turns,
                )
            assert attempt_build.candidate is not None
            if is_final_fallback:
                artifacts, candidate, dropped = await _compile_with_isolation(
                    attempt_build.candidate
                )
                dropped_reasons = list(dropped)
                if dropped:
                    attempt_build.compatibility_spec = rebuild_compat_spec_from_result(
                        attempt_build, candidate
                    )
                    notes.append(
                        f"ядро отклонило {len(dropped)} доп. элементов: {'; '.join(dropped[:4])}"
                    )
            else:
                candidate = attempt_build.candidate
                artifacts = await compile_candidate(
                    candidate, confirm_assumptions=True, metadata={"source": "cad_api"}
                )
                dropped_reasons = []
            build_res = attempt_build
            last_error = ""
            break
        except CadKernelUnavailable as unavail_exc:
            last_error = str(unavail_exc)
            logger.warning(
                "cad_api_kernel_unavailable",
                attempt=attempt + 1,
                error=last_error[:240],
                remaining_s=round(deadline - time.monotonic(), 1),
            )
            unavail_retries += 1
            if unavail_retries <= 1 and (deadline - time.monotonic()) >= 75.0:
                await asyncio.sleep(2.0)
                continue
            build_res = None
            artifacts = None
            candidate = None
            break
        except (CadApiScriptError, CadKernelError, ValueError, TypeError) as exc:
            last_error = str(exc)
            error_history.append(f"Попытка {attempt + 1}: {last_error[:200]}")
            logger.info(
                "cad_api_compile_attempt_failed", attempt=attempt + 1, error=last_error[:240]
            )
            if not is_final_fallback and attempt < 3 and (deadline - time.monotonic()) >= 100.0:
                turns += 1
                await _log(
                    "cad_api.repair",
                    "started",
                    f"Автоисправление скрипта CAD API (попытка {attempt + 1}): {last_error[:140]}",
                )
                prev_err_block = (
                    "\nИСТОРИЯ ПРЕДЫДУЩИХ НЕУДАЧ (НЕ ПОВТОРЯЙ ТЕ ЖЕ ЧИСЛА/ОШИБКИ):\n"
                    + "\n".join(f"- {e}" for e in error_history[:-1])
                    + "\n"
                    if len(error_history) > 1
                    else ""
                )
                repair_prompt = _REPAIR_PROMPT.format(
                    error=last_error[:600],
                    prev_errors=prev_err_block,
                    zone_notes=(merged_notes or "(выписка зон пуста)"),
                    code=code[:8000],
                    cheatsheet=_CAD_API_CHEATSHEET,
                )
                repair_temp = min(0.45, 0.15 + 0.15 * attempt)
                repair_max_tokens = 20480 if use_thinking else 8192
                repair_meta: dict[str, Any] = {}
                repaired_reply = await _ask_vlm_free(
                    repair_prompt,
                    overview_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=repair_max_tokens,
                    temperature=repair_temp,
                    timeout_s=240.0,
                    thinking=use_thinking,
                    thinking_level="low"
                    if (use_thinking and model_profile.supports_low_effort)
                    else None,
                    expect_code=True,
                    meta_out=repair_meta,
                )
                repaired_code = extract_python_code(repaired_reply)
                await _log(
                    "cad_api.repair",
                    "completed" if bool(repaired_code.strip()) else "warning",
                    f"Автоисправление (попытка {attempt + 1}) завершено",
                    {
                        "code_chars": len(repaired_code),
                        "_model_output": {
                            "kind": "cad_api.repair",
                            "model": vlm_model_name,
                            "prompt": repair_prompt,
                            "answer": repaired_reply,
                            "thinking": repair_meta.get("thinking", ""),
                            "parsed": bool(repaired_code.strip()),
                        },
                    },
                )
                if repaired_code:
                    code = repaired_code
            elif not is_final_fallback:
                # Low remaining time budget — jump straight to final fallback on next iteration
                continue
            else:
                # Final fallback already ran with soft_asserts + allow_trailing_recovery + isolation
                build_res = None
                artifacts = None
                candidate = None
                break

    if artifacts is None or candidate is None or build_res is None:
        await _log(
            "cad_api.compile", "failed", f"CAD API не собрал валидное тело: {last_error[:240]}"
        )
        return CadApiPipelineResult(
            ok=False,
            reason=f"CAD API (FreeCAD): {last_error[:300] or 'не удалось собрать 3D-модель'}",
            build_status="blocked",
            labels=extracted_labels,
            label_registry=reading.label_registry.to_dict(),
            code=code,
            notes=notes,
            turns=turns,
        )

    kernel_report = artifacts.report or {}
    brep_summary = summarize_kernel_brep(candidate, kernel_report)
    coverage = evaluate_brep_dimension_coverage(
        extracted_labels,
        candidate,
        kernel_report,
        extra_dims={
            "diameters_mm": build_res.extra_diam_dims,
            "linear_mm": build_res.extra_linear_dims,
        },
    )
    projected_views = None
    overlay_png: bytes | None = None
    model_panel_png: bytes | None = None
    is_rot = is_z_rotational_part(candidate, brep_summary, build_res.part_info)
    try:
        projected_views = await project_candidate(
            candidate, views=("front", "top", "side", "ortho_xz", "ortho_xy", "ortho_yz")
        )
        stl_bytes = getattr(artifacts, "stl", None)
        model_panel_png = render_model_inspection_panel(
            projected_views, brep_summary, stl_bytes=stl_bytes, is_z_rotational=is_rot
        )
        overlay_png = render_orthographic_audit_panel(
            arr, projected_views, brep_summary, stl_bytes=stl_bytes, is_z_rotational=is_rot
        )
    except Exception as proj_exc:  # noqa: BLE001
        logger.warning("cad_api_project_failed", error=str(proj_exc)[:200])

    def _compute_hard_discrepancies(
        b_sum: dict[str, Any],
        cov_dict: dict[str, Any],
        b_res: CadApiBuildResult,
        drop_list: list[str],
    ) -> list[str]:
        pcds = [
            float(bc["pcd_mm"])
            for bc in ((b_res.compatibility_spec or {}).get("bolt_circles") or [])
            if isinstance(bc, dict) and isinstance(bc.get("pcd_mm"), (int, float))
        ]
        return compute_hard_discrepancies(
            b_sum,
            cov_dict,
            extracted_labels=extracted_labels,
            part_info=b_res.part_info,
            merged_notes=merged_notes,
            soft_warnings=b_res.soft_warnings,
            drop_list=drop_list,
            incomplete_reading=reading.incomplete_reading,
            bolt_circle_pcds=pcds,
        )

    # Stage 4: Closed-loop visual orthographic self-audit (up to 2 refinement rounds)
    unresolved_audit_issues: list[str] = []
    if enable_visual_audit and overlay_png and (deadline - time.monotonic()) < 110.0:
        notes.append(
            "визуальная сверка пропущена по бюджету времени — сохранена валидная 3D-сборка"
        )
    elif enable_visual_audit and overlay_png:
        for audit_round in range(1, 3):
            if audit_round > 1 and (deadline - time.monotonic()) < 110.0:
                break
            try:
                hard_discrepancies = _compute_hard_discrepancies(
                    brep_summary, coverage, build_res, dropped_reasons
                )
                critical_discrepancies = [d for d in hard_discrepancies if "КРИТИЧНО" in d]
                cur_kcov = float(
                    (evaluate_unified_kernel_coverage(extracted_labels, kernel_report) or {}).get(
                        "share"
                    )
                    or 0.0
                )
                if audit_round > 1 and not critical_discrepancies and cur_kcov >= 0.85:
                    notes.append(
                        f"раунд 2 визуальной сверки пропущен (критических расхождений нет, kcov={cur_kcov:.0%})"
                    )
                    break
                turns += 1
                await _log(
                    "cad_api.audit",
                    "started",
                    f"Визуальная сверка проекций FreeCAD с исходным чертежом (раунд {audit_round})",
                    {
                        "round": audit_round,
                        "bounds_mm": brep_summary["bounds_mm"],
                        "coverage_share": coverage.get("share"),
                    },
                )
                audit_images: str | list[str] = (
                    [overview_b64, base64.b64encode(model_panel_png).decode("ascii")]
                    if model_panel_png
                    else base64.b64encode(overlay_png).decode("ascii")
                )
                cov_found = len(coverage.get("explained") or [])
                cov_miss = coverage.get("missing") or []
                envelope_warning = "\n".join(hard_discrepancies)
                if critical_discrepancies:
                    envelope_warning += (
                        "\n- ЗАПРЕЩЕНО отвечать VERIFIED: обнаружены критические расхождения выше! "
                        "ОБЯЗАТЕЛЬНО выдай ПОЛНЫЙ исправленный Python-скрипт в блоке ```python ... ```."
                    )
                audit_prompt = _AUDIT_PROMPT.format(
                    bounds=" × ".join(f"{v:g}" for v in brep_summary["bounds_mm"]) + " мм",
                    volume=brep_summary["volume_mm3"],
                    bodies=brep_summary["body_count"],
                    bore="да" if brep_summary["has_bore"] else "нет",
                    diameters=", ".join(f"Ø{d:g}" for d in brep_summary["diameters_mm"][:16])
                    or "нет",
                    threads=", ".join(brep_summary["threads"][:8]) or "нет",
                    cov_summary=f"{cov_found} из {cov_found + len(cov_miss)}",
                    missing=", ".join(cov_miss[:16]) or "нет",
                    envelope_warning=envelope_warning,
                    code=code[:10000],
                )
                audit_max_tokens = 28672 if use_thinking else 8192
                audit_meta: dict[str, Any] = {}
                audit_reply = await _ask_vlm_free(
                    audit_prompt,
                    audit_images,
                    router=router,
                    confidential=confidential,
                    max_tokens=audit_max_tokens,
                    temperature=0.1,
                    timeout_s=240.0,
                    thinking=use_thinking,
                    expect_code=True,
                    meta_out=audit_meta,
                )
                await _log(
                    "cad_api.audit",
                    "completed",
                    f"Сверка проекций FreeCAD (раунд {audit_round}) завершена",
                    {
                        "round": audit_round,
                        "_model_output": {
                            "kind": "cad_api.audit",
                            "model": vlm_model_name,
                            "prompt": audit_prompt,
                            "answer": audit_reply,
                            "thinking": audit_meta.get("thinking", ""),
                            "parsed": bool(audit_reply.strip()),
                        },
                    },
                )
                if _is_verified_audit_reply(audit_reply) and not critical_discrepancies:
                    notes.append("визуальная сверка проекций FreeCAD: без правок кода")
                    break
                rev_code = extract_python_code(audit_reply)
                if not rev_code or rev_code == code or "cad." not in rev_code:
                    for item in parse_audit_discrepancies(audit_reply):
                        unresolved_audit_issues.append(
                            f"Аудит проекций ({item['view']}): {item['detail']}"
                        )
                    break
                accepted_revision = False
                try:
                    try:
                        rev_build = execute_cad_api_script(rev_code)
                    except CadApiScriptError as rev_assert_exc:
                        if str(rev_assert_exc).startswith("AssertionError:"):
                            rev_build = execute_cad_api_script(
                                rev_code,
                                soft_asserts=True,
                                allow_trailing_recovery=True,
                            )
                        else:
                            raise
                    if rev_build.ok and rev_build.candidate is not None:
                        rev_art, rev_cand, rev_dropped = await _compile_with_isolation(
                            rev_build.candidate
                        )
                        if rev_dropped:
                            rev_build.compatibility_spec = rebuild_compat_spec_from_result(
                                rev_build, rev_cand
                            )
                        rev_rep = rev_art.report or {}
                        rev_sum = summarize_kernel_brep(rev_cand, rev_rep)
                        rev_cov = evaluate_brep_dimension_coverage(
                            extracted_labels,
                            rev_cand,
                            rev_rep,
                            extra_dims={
                                "diameters_mm": rev_build.extra_diam_dims,
                                "linear_mm": rev_build.extra_linear_dims,
                            },
                        )
                        rev_hard = _compute_hard_discrepancies(
                            rev_sum, rev_cov, rev_build, rev_dropped
                        )
                        old_kcov = float(
                            (
                                evaluate_unified_kernel_coverage(extracted_labels, kernel_report)
                                or {}
                            ).get("share")
                            or 0.0
                        )
                        rev_kcov = float(
                            (evaluate_unified_kernel_coverage(extracted_labels, rev_rep) or {}).get(
                                "share"
                            )
                            or 0.0
                        )
                        rev_critical = [d for d in rev_hard if "КРИТИЧНО" in d]
                        old_solids = int(
                            brep_summary.get("solid_count") or brep_summary.get("body_count") or 1
                        )
                        rev_solids = int(
                            rev_sum.get("solid_count") or rev_sum.get("body_count") or 1
                        )
                        no_critical_regression = (
                            _envelope_penalty(rev_hard) <= _envelope_penalty(hard_discrepancies)
                            and len(rev_critical) <= len(critical_discrepancies)
                            and len(rev_build.soft_warnings) <= len(build_res.soft_warnings)
                            and rev_solids <= max(1, old_solids)
                        )
                        kcov_acceptable = rev_kcov >= (old_kcov - 0.08)
                        excessive_bloat = (
                            not critical_discrepancies
                            and not rev_critical
                            and len(rev_cand.features) > len(candidate.features) + 120
                            and (rev_kcov - old_kcov) < 0.02
                        )
                        if no_critical_regression and kcov_acceptable and not excessive_bloat:
                            build_res = rev_build
                            candidate = rev_cand
                            artifacts = rev_art
                            kernel_report = rev_rep
                            coverage = rev_cov
                            code = rev_code
                            brep_summary = rev_sum
                            dropped_reasons = list(rev_dropped)
                            accepted_revision = True
                            is_rot = is_z_rotational_part(
                                candidate, brep_summary, build_res.part_info
                            )
                            try:
                                projected_views = await project_candidate(
                                    candidate,
                                    views=(
                                        "front",
                                        "top",
                                        "side",
                                        "ortho_xz",
                                        "ortho_xy",
                                        "ortho_yz",
                                    ),
                                )
                                rev_stl = getattr(artifacts, "stl", None)
                                model_panel_png = render_model_inspection_panel(
                                    projected_views,
                                    brep_summary,
                                    stl_bytes=rev_stl,
                                    is_z_rotational=is_rot,
                                )
                                overlay_png = render_orthographic_audit_panel(
                                    arr,
                                    projected_views,
                                    brep_summary,
                                    stl_bytes=rev_stl,
                                    is_z_rotational=is_rot,
                                )
                            except Exception:  # noqa: BLE001
                                pass
                            notes.append(
                                f"уточнено после сверки проекций FreeCAD (раунд {audit_round}, "
                                f"покрытие ядра {old_kcov:.0%}→{rev_kcov:.0%})"
                            )
                            if not rev_critical and audit_round >= 2:
                                break
                except Exception as rev_exc:  # noqa: BLE001
                    logger.info("cad_api_audit_revision_rejected", error=str(rev_exc)[:180])
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) отклонена ядром — сохранена базовая валидная сборка"
                    )
                if not accepted_revision:
                    break
            except Exception as audit_exc:  # noqa: BLE001
                logger.warning("cad_api_audit_failed", error=str(audit_exc)[:180])
                break

    # Final deterministic acceptance check (runs even if visual audit was skipped or disabled).
    final_hard = _compute_hard_discrepancies(brep_summary, coverage, build_res, dropped_reasons)
    assumptions = [
        str(a).strip()
        for a in (getattr(build_res, "assumptions", None) or candidate.missing_data or [])
        if str(a).strip()
    ]
    kcov_final = evaluate_unified_kernel_coverage(extracted_labels, kernel_report)
    build_status, degraded, review_reasons = evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=final_hard,
        kcov_dict=kcov_final,
        assumptions=assumptions,
        soft_warnings=build_res.soft_warnings,
        dropped_reasons=dropped_reasons,
        unresolved_audit_issues=unresolved_audit_issues,
        solid_count=int(brep_summary.get("solid_count") or brep_summary.get("body_count") or 1),
    )

    notes.extend(build_res.notes)
    notes.append(
        f"FreeCAD B-Rep: {' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм, "
        f"объём {brep_summary['volume_mm3']:g} мм³, тел: {brep_summary['body_count']}"
    )
    await _log(
        "cad_api.compile",
        "completed",
        f"CAD API (FreeCAD): тело построено ({' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм)",
        {
            **brep_summary,
            "build_status": build_status,
            "degraded": degraded,
            "review_reasons": review_reasons,
        },
    )
    coverage = {
        **coverage,
        "kernel_only": kcov_final,
    }
    return CadApiPipelineResult(
        ok=True,
        sheet_kind="detail",
        build_status=build_status,
        candidate=candidate,
        artifacts=artifacts,
        kernel_report=kernel_report,
        compatibility_spec=build_res.compatibility_spec,
        part_info=build_res.part_info,
        pmi=build_res.pmi,
        labels=extracted_labels,
        label_registry=reading.label_registry.to_dict(),
        coverage=coverage,
        overlay_png=overlay_png,
        code=code,
        notes=notes,
        regions=detected_regions,
        degraded=degraded,
        review_reasons=review_reasons,
        turns=turns,
    )
