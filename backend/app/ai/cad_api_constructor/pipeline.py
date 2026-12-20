"""End-to-end Hermes-style CAD API reconstruction pipeline on headless FreeCAD."""

from __future__ import annotations

import asyncio
import base64
import io
import json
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

_ZONE_READ_PROMPT = """Ты — инженер-конструктор. Перед тобой фрагмент технического чертежа в высоком разрешении.
Сделай ДОСЛОВНУЮ выписку всех видимых на фрагменте обозначений и размеров с привязкой к виду/разрезу и положению на контуре (внутри штриховки/полости или снаружи):
1. Основная надпись (штамп): название детали, обозначение, материал, масштаб, масса, формат (только если штамп виден на фрагменте).
2. Виды, разрезы, сечения, выносные элементы (например: «главный разрез», «вид слева», «Б-Б», «выносной элемент А»).
3. Все диаметры `Ø...`, резьбы `M...`, конусы (`7:24`, `1:10`, `1:20`) и отверстия (`N отв. Ø...`): для каждого укажи текст дословно, вид/разрез, у какого элемента стоит и ориентировочную пометку (`OUTER` — снаружи стенки, `BORE` — внутри полости, `CROSS` — поперечное отверстие в стенке, или `?` при сомнении).
4. Все линейные размеры (отдельно отметь общий габарит, если он виден), фаски (`c×45°`), радиусы (`R...` — внимательно проверяй десятичную запятую, например `R1,6` vs `R16`), канавки, шпоночные пазы (наружные или внутренние `d + t2`), шлицы (`D-z×d×D×b`), таблицы зубчатых колёс (`Модуль m`, `Число зубьев z`, `Делительный диаметр d`), углы.
5. Только реально видимые на фрагменте: шероховатость (`Ra ...`, `Rz ...`, общая в углу), базы, допуски формы/биения, твёрдость и нумерованные пункты Технических требований ДОСЛОВНО (ничего не додумывай, если на фрагменте нет).
6. Если это 2D-схема (электрическая, гидравлическая, P&ID) — напиши `SHEET_KIND: scheme`.
7. Если на листе ровно ОДИН плоский вид не-тела-вращения БЕЗ толщины `s...`, БЕЗ глубины и БЕЗ второго вида/разреза — напиши `UNDERDETERMINED_SINGLE_VIEW: yes`.
Отвечай структурированным простым текстом без JSON и без повторов."""

_CAD_API_CHEATSHEET = """ДОСТУПНЫЙ API `cad` (Python + `math`, уже создан объект `cad = CadBuilder()`):
- `cad.set_part(name="...", designation=None, material=None, scale=None, archetype="rotation"|"plate"|"prismatic"|"weldment"|"sheet_metal"|"assembly", default_roughness=None, mass_kg=None, sheet_format=None, assumptions=None)`
- `cad.note_assumption(parameter="thickness_mm", assumed_mm=10.0, reason="один вид без толщины")` — вызывай ТОЛЬКО для размеров/координат, которых ВООБЩЕ НЕТ ни на одном виде чертежа и которые пришлось угадать (например, толщину на однопроекционном листе без `s...`). НЕ пиши сюда комментарии или пересказ размеров, которые прочитаны с чертежа!
- `cad.refuse(reason="...")` — ТОЛЬКО если это 2D-схема или на чертеже ровно ОДИН плоский вид без второго вида/разреза и без указанной толщины/глубины (3D принципиально неопределимо).

1) УНИВЕРСАЛЬНЫЙ CSG В ГЛОБАЛЬНЫХ КООРДИНАТАХ (мм) — ЛУЧШИЙ ВЫБОР ДЛЯ КОРПУСОВ, ЛИТЫХ ДЕТАЛЕЙ, ФЛАНЦЕВ, ПАТРУБКОВ ПО РАЗНЫМ ОСЯМ X/Y/Z:
   Правило: первый вызов с `op="add"` создаёт тело `body_index=0`; все последующие `op="add"` (fuse) и `op="cut"` (вырез) исполняются СТРОГО В ПОРЯДКЕ ВЫЗОВА (вырез до создания тела запрещён).
- `cad.cylinder(diameter_mm, height_mm, base=(0,0,0), direction=(0,0,1), op="add"|"cut", bore_diameter_mm=None, body_index=0)` — цилиндр от точки `base` вдоль вектора `direction` (например `(1,0,0)` вдоль +X, `(0,1,0)` вдоль +Y, `(0,0,1)` вдоль +Z или наклонный вектор). НЕ передавай `roughness=` в геометрические вызовы!
- `cad.cut_cylinder(diameter_mm, depth_mm, position_mm=[x,y,z], axis="z"|"x"|"y")` — цилиндрический вырез (параметр позиции строго `position_mm`, НЕ `center`!).
- `cad.cone(diameter1_mm, diameter2_mm, height_mm, base=(0,0,0), direction=(0,0,1), op="add"|"cut", body_index=0)` — усечённый или полный конус от `base` вдоль `direction`.
- `cad.box(size_x_mm, size_y_mm, size_z_mm, base=(0,0,0), centered=False, op="add"|"cut", body_index=0)` — параллелепипед (`centered=True`: `base` — центр по всем 3 осям; `centered=False`: минимальный угол; параметры строго `size_x_mm/size_y_mm/size_z_mm`, НЕ `size_x`).
- `cad.revolve(profile_rz=[(r0,z0), (r1,z1), ...], base=(0,0,0), direction=(0,0,1), op="add"|"cut", bore_rz=None, body_index=0)` — тело вращения вдоль произвольной оси `direction` из `base`.
- `cad.prism(points=[(u0,v0), ...], depth_mm=..., plane="XY"|"YZ"|"XZ", offset_mm=0.0, centered=False, op="add"|"cut", body_index=0)` — выдавливание 2D-контура (`limit` составных тел <= 63; для группы отверстий используй `cad.bolt_circle` / `cad.hole_pattern` / `cad.revolve_steps`, а не десятки мелких примитивов):
  * `plane="XY"` — контур `(x, y)`, выдавливание вдоль `+Z` от `z=offset_mm`;
  * `plane="YZ"` — контур `(y, z)`, выдавливание вдоль `+X` от `x=offset_mm`;
  * `plane="XZ"` — контур `(x, z)`, выдавливание вдоль `-Y` от `y=offset_mm`;
  * `centered=True` центрирует выдавливание симметрично относительно `offset_mm`. Для дуг используй `cad.arc_points(cx, cy, r, start_deg, end_deg, steps=16)`.

2) ТЕЛА ВРАЩЕНИЯ (валы, шпиндели, втулки, фланцы, зубчатые колёса; ось вращения +Z от z=0 слева направо):
- `cad.revolve_steps(outer=[{"d": 60, "l": 18, "tolerance": "h6", "roughness": "Ra 1,6"}, {"d": 45, "l": 20, "thread": "M45x1,5", "pitch": 1.5}, (d, L), (d_start, L, d_end)], bore=[{"d": 32, "l": 40, "taper": "7:24", "expanding": False}, {"d": 28, "l": 50, "tolerance": "H7"}], bore_start_mm=0.0, bore_from="left"|"right", body_index=0, placement=None)`
  * `outer` — ступени СЛЕВА НАПРАВО, сумма `L` = полная длина детали `L_total`. По ГОСТ 2.307 цепь незамкнутая: длину замыкающего участка вычисляй вычитанием `l_closing = L_total - (...)`. НЕ пиши `assert`, роняющий скрипт.
  * `bore` — внутренняя расточка (если на разрезе деталь полая). На каждом участке `bore < outer`.
- `cad.revolve_profile(outer_rz=[(r0, z0), (r1, z1), ...], bore_rz=[(rb0, zb0), ...], bore_runs=None, body_index=0, placement=None)`
- `cad.keyway(axial_start_mm, length_mm, width_mm, depth_mm, angle_deg=0.0, end_type="closed", tolerance=None, roughness=None)` — НАРУЖНЫЙ шпоночный паз на валу.
- `cad.internal_keyway(width_mm, bore_height_mm=None, depth_mm=None, axial_start_mm=0.0, length_mm=None, angle_deg=0.0, tolerance=None)` — ВНУТРЕННИЙ шпоночный паз в отверстии ступицы (`bore_height_mm = d + t2`).
- `cad.woodruff_keyway(axial_center_mm, width_mm, depth_mm, cutter_radius_mm=None, cutter_diameter_mm=None, angle_deg=0.0, tolerance=None)` — сегментный шпоночный паз.
- `cad.gear_teeth(module_mm, teeth, width_mm=None, axial_start_mm=0.0, pitch_diameter_mm=None, tip_diameter_mm=None)` — зубья цилиндрического зубчатого колеса.
- `cad.splines(count, inner_diameter_mm, outer_diameter_mm, width_mm, axial_start_mm, length_mm, internal=False)` — прямобочные шлицы (`D-z×d×D×b`).
- `cad.flats(axial_start_mm, length_mm, across_flats_mm=None, flat_distance_mm=None, count=2, start_angle_deg=0.0)` — лыски/шестигранник на теле вращения.
- `cad.groove(axial_z_mm, width_mm, depth_mm=None, root_diameter_mm=None, internal=False, tolerance=None, roughness=None)` — кольцевая проточка/канавка (наружная или внутренняя). Выносные канавки выхода шлифовального круга/резьбы ГОСТ 10549/8820 (`Г(5:1)`, `Д(5:1)`, `Е(4:1)`) ставь СТРОГО у уступа ступени или конца резьбы (`z = z_shoulder`) с малой глубиной (`0.2..1.5 мм`, `root_diameter_mm` чуть меньше диаметра ступени) — НИКОГДА не режь глубокие канавки в середине шейки!
- `cad.face_groove(outer_diameter_mm, inner_diameter_mm, depth_mm, from_face="zmin"|"zmax")` — кольцевая торцевая выточка.
- `cad.cross_hole(diameter_mm, axial_z_mm, count=1, angle_deg=0.0, spacing_deg=None, through=True, depth_mm=None, single_wall=False, counterbore_diameter_mm=None, counterbore_depth_mm=None, inner_counterbore_diameter_mm=None, inner_counterbore_depth_mm=None, tolerance=None)` — радиальные отверстия (в т.ч. `N отв. Ø...` на поперечном сечении по цилиндрической стенке — НИКОГДА не используй `bolt_circle` вместо `cross_hole` для радиальных отверстий!).
- `cad.bolt_circle(count, pcd_mm, hole_diameter_mm, through=True, depth_mm=None, start_angle_deg=0.0, spacing_deg=None, from_face="zmax"|"zmin", entry_offset_mm=0.0, thread=None, pitch_mm=None, inclination_deg=None, radial_direction="outward"|"inward", tolerance=None)` — ТОЛЬКО осевые отверстия параллельно Z по окружности центров `pcd_mm` и наклонные каналы. Если фланец/торец переходит в более толстый или длинный вал/корпус, для глухих осевых отверстий ОБЯЗАТЕЛЬНО задавай `through=False, depth_mm=...` (не оставляй `through=True`, чтобы не просверлить весь вал насквозь!).
- `cad.thread(spec, diameter_mm, length_mm, axial_start_mm=0.0, pitch_mm=None, internal=False, tolerance=None)`

3) ПЛИТЫ, ЛИСТОВЫЕ ДЕТАЛИ, ЛОКАЛЬНЫЕ ОПЕРАЦИИ И ПРАВИЛО ПОРЯДКА:
- `cad.extrude_box(width_mm, height_mm, depth_mm, corner_radius_mm=None, centered=False, body_index=0, placement=None)`
- `cad.extrude_cylinder(diameter_mm, depth_mm, bore_diameter_mm=None, body_index=0, placement=None)`
- `cad.extrude_polygon(sides, depth_mm, across_flats_mm=None, circumdiameter_mm=None, bore_diameter_mm=None, body_index=0, placement=None)`
- `cad.extrude_sketch(contour=[(x0,y0), ...], depth_mm=..., body_index=0, placement=None)`
- `cad.sheet_metal_bend(flanges_mm=[...], turns=[1, -1, ...], radius_mm=..., thickness_mm=..., width_mm=..., bend_angles_deg=None)` — гнутая листовая деталь (`len(turns) == len(flanges_mm) - 1`, `1` / `-1` — направление гиба).
- Формат `placement` для `revolve_steps`/`extrude_*`: `{"position_mm": [x, y, z], "axis": [ax, ay, az], "angle_deg": deg}`. Для элементов не вдоль Z удобнее и надёжнее использовать CSG-методы из раздела 1 (`cad.cylinder`, `cad.cone`, `cad.box`, `cad.prism`, `cad.revolve`).
- `cad.hole(diameter_mm, center_x_mm=0, center_y_mm=0, through=True, depth_mm=None, from_face="zmax", thread=None, on_plane=None, placement=None, body_index=0)`
- `cad.chamfer(size_mm, at_z_mm=..., diameter_mm=...)` / `cad.fillet(radius_mm, at_z_mm=..., diameter_mm=...)`
- `cad.shell(thickness_mm, body_index=0)` / `cad.boolean(operation="fuse"|"cut"|"common", target_body=0, tool_body=1)`
- **ВАЖНОЕ ПРАВИЛО ПОРЯДКА И СИГНАТУР**:
  * НИКОГДА не передавай `roughness=` в геометрические методы (`revolve_steps`, `woodruff_keyway`, `keyway`, `hole`, `cylinder`, `box` и др.) — шероховатость передаётся ТОЛЬКО через `cad.add_roughness(value=..., target=...)` или `cad.set_part(default_roughness=...)`.
  * `cad.add_tolerance(target, tolerance, nominal_mm=None)` требует оба позиционных/именованных аргумента `target` и `tolerance`.
  * Если ты объединяешь несколько примитивов на `body_index=0` (авто-fuse через второй `extrude_*`/`revolve_*` или CSG `op="add"`), локальные операции (`hole`, `groove`, `keyway`, `chamfer`, `fillet`) НЕЛЬЗЯ вызывать ПОСЛЕ объединения тел — ядро применяет их до булевых операций и отклонит скрипт. Объявляй фаски/канавки ДО булевых `add` (или в CSG делай торцевые фаски через `cad.cone`, а вырезы и отверстия — через `op="cut"`).
  * Не используй имена переменных с ведущим подчёркиванием (`_i`, `_tmp`) — песочница запрещает приватные имена.

4) ИНЖЕНЕРНЫЕ ДАННЫЕ (ПЕРЕНОСИ ТОЛЬКО ТО, ЧТО РЕАЛЬНО НАПИСАНО НА ЛИСТЕ — НИЧЕГО НЕ ВЫДУМЫВАЙ):
- `cad.add_tolerance(target="Ø60", tolerance="h6", nominal_mm=60.0)`
- `cad.add_roughness(value="Ra 1,6", target="шейка Ø_шейки")` / `cad.add_roughness("Ra 6,3", default=True)`
- `cad.add_datum(symbol="А", target="шейка Ø_шейки")`
- `cad.add_gdt(symbol="↗", value_mm=0.02, datum="А", target="конус")`
- `cad.add_hardness(text="HRC ...", target="шейка")`
- `cad.set_technical_requirements(["1. ...", "2. ..."])`"""

_SYNTHESIS_PROMPT = """Ты — главный инженер-конструктор CAD. Построй точную 3D-копию детали с чертежа через FreeCAD API `cad` и перенеси реально указанные на чертеже допуски, шероховатости, базы, биения, твёрдость и технические требования.

{digitization_hint}

ПРАВИЛА ИНЖЕНЕРА:
1. Внимательно изучи обзорный чертёж на изображении И выписки размеров всех зон ниже. Помни: выписка зон сделана быстрым чтением без рассуждения и может ошибаться в классификации (`OUTER`/`BORE`/`CROSS`) или пропустить элемент — ВСЕГДА сверяй с исходным чертежом на изображении!
2. ВСЕГДА строй деталь в номинальных миллиметрах 1:1 по написанным на чертеже цифрам (НИКОГДА не умножай и не дели числа на масштаб штампа 2:1 / 5:1 / 1:2: если на чертеже написано `Ø54` и `Ø56`, то диаметры в коде строго `54.0` и `56.0`, а НЕ `5.4`/`5.6`! Обязательно сверяй пропорцию `Ø_max / L_total` визуально по листу).
3. ДЛЯ ТЕЛ ВРАЩЕНИЯ СТРОГО РАЗДЕЛЯЙ НАРУЖНЫЙ ПРОФИЛЬ (`outer`), ВНУТРЕННЮЮ РАСТОЧКУ (`bore`) И ПОПЕРЕЧНЫЕ ОТВЕРСТИЯ ПО ГОСТ 2.305:
   - НИКОГДА не ставь внутренний диаметр расточки (стрелки внутри незаштрихованного канала, посадки отверстия заглавными буквами `H7`/`H8`, внутренний конус, внутреннюю резьбу) в `outer`! Они принадлежат ТОЛЬКО `bore`!
   - ПРАВИЛО ТОРЦЕВОГО ДИАМЕТРА (ГОСТ 2.305): когда у одного торца разреза полой детали стоят ДВА концентричных размера `Ø`, проверь заштрихованную стенку! Если заштрихованная стенка доходит до самого торца по большему `Ø_out` (часто с посадкой вала `h6/js6` или соседней наружной резьбой `M...`), то `Ø_out` — это наружная ступень `outer` ВПЛОТЬ до торца (`z = 0` или `z = L_total`), а меньший концентричный `Ø_in` (и внутренняя резьба `M...`) внутри незаштрихованной полости принадлежит СТРОГО `bore` (а внутренние проточки внутри расточки — `cad.groove(..., internal=True)`). НИКОГДА не уменьшай `outer` у торца до диаметра внутренней расточки!
   - ПРАВИЛО РАДИАЛЬНЫХ ОТВЕРСТИЙ И ЦЕКОВОК: строй КАЖДОЕ поперечное отверстие строго через `cad.cross_hole(...)` (для цепочки от правого торца `axial_z_mm = L_total - dist_from_right`), а НЕ как ступени `outer`!
   - Самый большой наружный диаметр/фланец (`Ø_фланца`) из вертикальных размеров у торца ОБЯЗАТЕЛЬНО должен быть в `outer`!
4. ОБЪЕДИНЯЙ ВСЕ МЕСТНЫЕ РАЗРЕЗЫ, СЕЧЕНИЯ, ЗУБЬЯ, ШЛИЦЫ И ВЫНОСНЫЕ ЭЛЕМЕНТЫ НА ОДНО ТЕЛО:
   - Дополнительные разрезы/сечения (`Б-Б`, `В-В`, `Г-Г`), вид с торца и выносные элементы (`А`, `Б`) показывают элементы ТОЙ ЖЕ детали — переноси ВСЕ их ступени, канавки (наружные и внутренние), наружные (`cad.keyway`) и внутренние (`cad.internal_keyway`) шпоночные пазы, сегментные шпонки (`cad.woodruff_keyway`), шлицы (`cad.splines`), зубья (`cad.gear_teeth`), поперечные отверстия с цековками, осевые отверстия (`from_face="zmin"` для левого торца, `"zmax"` для правого) и наклонные каналы.
   - ПРАВИЛО ОКРУЖНОСТИ ЦЕНТРОВ (`PCD`) И ГЛУБИНЫ ОСЕВЫХ ОТВЕРСТИЙ: если группа осевых отверстий (`N отв. Ø...` или `N отв. M...`) привязана к делительному диаметру `Ø_pcd` и параллельна оси Z — строй через `cad.bolt_circle(count=N, pcd_mm=Ø_pcd, hole_diameter_mm=..., from_face=...)`. Если отверстия глухие (или входят в торец фланца, за которым идёт длинный вал/корпус), ОБЯЗАТЕЛЬНО указывай `through=False, depth_mm=...` по глубине на разрезе! Если группа отверстий на сечении радиальная (сверлится сбоку в цилиндрическую стенку) — используй ТОЛЬКО `cad.cross_hole(..., count=N)`, а не `bolt_circle`.
   - ПРАВИЛО ВЫНОСНЫХ ПРОТОЧЕК ГОСТ 10549 / 8820 И ЗАПРЕТ ЛИШНИХ ЭЛЕМЕНТОВ: выносные элементы канавок выхода круга или сбега резьбы (`Г(5:1)`, `Д(5:1)`, `Е(4:1)`, `В(...)`) — это мелкие канавки (глубина `0.2..1.5 мм`) строго у уступа ступени или конца резьбы (`z = z_shoulder`), а НЕ глубокие вырезы посреди шейки; `root_diameter_mm` обязан быть строго меньше диаметра этой ступени и соответствовать указанному на выносном элементе. НИКОГДА не выдумывай лишние канавки, отверстия, шпонки или ступени ради числа из текстовой выписки (PCD, сбег, опечатка OCR), если на самом контуре чертежа такого элемента нет!
5. ПРАВИЛО НЕЗАМКНУТОЙ ЦЕПИ И ПАРАЛЛЕЛЬНЫХ БАЗОВЫХ РАЗМЕРОВ (ГОСТ 2.307):
   - ПАРАЛЛЕЛЬНЫЕ размеры, отложенные от одного торца друг внутри друга (например `24,5` внутри `40,5` внутри общей длины `L_total`) — это КООРДИНАТЫ от одной базы, а НЕ последовательные длины ступеней! НИКОГДА не складывай параллельные размеры от одной базы! Вычитай вложенные базы (`40.5 - 24.5`, `L_total - 40.5`).
   - Размерная цепь всегда незамкнута: незаразмеренный замыкающий участок выражай алгебраически `l_closing = L_total - (sum_left + sum_right)`, чтобы сумма длин `outer` и сквозной `bore` ТОЧНО равнялась единственной общей длине `L_total`, и НЕ пиши `assert`, который роняет скрипт! Диаметр расточки `bore` на каждом участке ОБЯЗАТЕЛЬНО строго меньше `outer` на том же участке!
6. ПРАВИЛО ЛИТЫХ / ФЛАНЦЕВЫХ КОРПУСОВ, КРОНШТЕЙНОВ И ОДНОГО ВИДА ПО ГОСТ 2.307:
   - Если это ЛИТОЙ, ФЛАНЦЕВЫЙ или ПРИЗМАТИЧЕСКИЙ КОРПУС (несколько ортогональных видов с разными габаритами по X/Y/Z, патрубки/уши/фланцы по разным осям, рёбра, чугун `СЧ...`) — НИКОГДА не сжимай деталь в одну трубку `revolve_steps`! Строй реальный 3D-корпус универсальными CSG-примитивами (`cad.cylinder`, `cad.cone`, `cad.box`, `cad.prism`, `cad.revolve`) с `op="add"` (каждая деталь с `op="add"` обязана пересекать/перекрывать основное тело, чтобы в результате было ОДНО монолитное тело `Solids=1`, без висящих в воздухе кусков!) и вырезами каналов/отверстий `op="cut"` в нужных осях X/Y/Z, проверяя, чтобы габариты `X × Y × Z` и объём соответствовали видам и массе в штампе!
   - Если на чертеже плоская деталь/планка в ОДНОМ виде, НО указана толщина `s...` (`s3`, `s2,5`) — строй её через `cad.extrude_sketch(..., depth_mm=...)` + `cad.hole(...)` (или `cad.prism`).
   - Если на листе ровно ОДИН плоский вид не-тела-вращения БЕЗ `s...`, БЕЗ глубины и БЕЗ второго вида/разреза — либо честно откажись `cad.refuse("UNDERDETERMINED_SINGLE_VIEW: на листе один вид без толщины/глубины")`, либо (если строишь предварительный 3D-черновик) задекларируй ТОЛЬКО действительно отсутствующие/угаданные размеры через `cad.note_assumption(parameter=..., assumed_mm=..., reason=...)` (НИКОГДА не выдумывай толщину/глубину молча и не записывай в `note_assumption` размеры, которые есть на чертеже).
7. ИНЖЕНЕРНЫЕ ДАННЫЕ (PMI) — СТРОГО БЕЗ ВЫДУМОК:
   - Переноси ТОЛЬКО те допуски, шероховатости, базы, биения, твёрдость и пункты ТТ, которые РЕАЛЬНО написаны на чертеже. Лучше пропустить, чем придумать! Ничего не добавляй «по аналогии» (не выдумывай `HB`, `HRC`, посадки `H8/h11` или биения, если их нет на листе).
8. ЗАПРЕЩЕНО делать `import FreeCAD`, `import Part` и любые импорты кроме `math` — объект `cad` УЖЕ создан!
9. Верни ОДИН готовый исполняемый блок ```python ... ``` (ТОЛЬКО валидный Python-код с вызовами `cad.*`).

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

НАПОМИНАНИЕ API (НЕ импортируй FreeCAD/Part — используй ТОЛЬКО объект `cad` и `math`):
{cheatsheet}

ПРАВИЛА ИСПРАВЛЕНИЯ:
- НЕ удаляй конструктивные элементы детали ради компиляции! Исправь координаты, направление или размеры проблемного элемента, либо замени локальную операцию на CSG-эквивалент (`cad.cylinder(..., op="cut")` / `cad.box(..., op="cut")` / `cad.prism(..., op="cut")`).
- Если произошёл `AssertionError` по сумме длин или `Bore total axial end ... exceeds outer total length` — по ГОСТ 2.307 одно из звеньев цепи является замыкающим: проверь выписку размеров выше и вычисли длину незаразмеренного участка через вычитание `l_closing = L_total - sum_known_steps`, чтобы сумма ступеней `outer` (и сквозной расточки `bore`) ТОЧНО равнялась `L_total`. Удали хрупкие `assert`, если они ломают выполнение до вызова `cad.*`.
- Исправь причину ошибки (неверные аргументы, порядок операций после объединения тел, незамкнутый/самопересекающийся эскиз, отверстие/паз выходит за пределы тела, диаметр расточки >= наружного, `axial_start_mm + length_mm > L_total`), сохранив ВСЮ геометрию детали.
Верни ПОЛНЫЙ исправленный код в одном блоке ```python ... ```."""

_AUDIT_PROMPT = """Ты — инженер-контролёр CAD.
СЛЕВА на картинке — исходный чертёж. СПРАВА — проекции 3D-модели, только что построенной в FreeCAD, и её реальные B-Rep замеры.

ОТЧЁТ ЯДРА FREECAD:
- Габариты X × Y × Z: {bounds}
- Объём: {volume} мм³, тел: {bodies}, внутренняя полость/расточка: {bore}
- Цилиндрические диаметры на теле: {diameters}
- Резьбы: {threads}
- Совпадение надписей листа: {cov_summary}
- Пропущенные надписи листа: {missing}
{envelope_warning}

ТЕКУЩИЙ КОД `CadBuilder`:
```python
{code}
```

Сверь форму и ВСЕ ТРИ ортогональных габарита (`X`, `Y`, `Z`) со вторым видом или разрезом (`А-А`, вид слева, вид сверху) — убедись, что глубина/ширина по третьей оси взята именно из бокового вида или разреза, а НЕ скопирована с наружного диаметра! Также проверь максимальный наружный диаметр/фланец, длину, внутреннюю полость/расточку (и внутренний конус, если он есть!), патрубки/уши/рёбра, отсутствие лишних канавок/отверстий (включая сквозные осевые отверстия через весь вал вместо глухих во фланце!), шпоночные пазы и резьбы слева и справа.
- Отвечай `VERIFIED` если главная форма, максимальные габариты по всем трём осям (`X`, `Y`, `Z`), внутренняя полость и ключевые элементы совпадают с чертежом слева (НЕ добавляй лишние ступени, канавки или отверстия ради шумных надписей, PCD или выносных сбегов, которых нет на контуре!).
- Если есть реальные геометрические расхождения (неверный габарит, пропущен фланец/бурт, несвязные плавающие куски, лишние глубокие канавки посреди шейки, сквозные отверстия на всю длину вала, перепутан внутренний и наружный профиль или пропущены реальные элементы) — выдай ПОЛНЫЙ исправленный скрипт в блоке ```python ... ```."""


@dataclass
class CadApiPipelineResult:
    ok: bool
    refused: bool = False
    reason: str = ""
    sheet_kind: str = "detail"
    candidate: FeatureTreeCandidate | None = None
    artifacts: Any | None = None
    kernel_report: dict[str, Any] = field(default_factory=dict)
    compatibility_spec: dict[str, Any] | None = None
    part_info: dict[str, Any] = field(default_factory=dict)
    pmi: dict[str, Any] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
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
    """Shared Stage-1 output: oriented raster, zone notes, labels, and regions."""

    arr: Any
    pil_full: Any
    overview_b64: str
    merged_notes: str
    extracted_labels: list[str]
    detected_regions: list[dict[str, Any]]
    notes: list[str]
    is_scheme: bool
    vlm_model_name: str


def _envelope_penalty(disc_list: list[str]) -> int:
    return sum(1 for d_line in disc_list if "КРИТИЧНО" in d_line)


def compute_hard_discrepancies(
    b_sum: dict[str, Any],
    cov_dict: dict[str, Any],
    *,
    extracted_labels: list[str],
    part_info: dict[str, Any] | None,
    merged_notes: str,
    soft_warnings: list[str] | tuple[str, ...] = (),
    drop_list: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Compare compiled B-Rep measurements against read drawing labels and stamp mass."""
    from app.ai.cad_views.labels import parse_label

    disc: list[str] = []
    cov_m = cov_dict.get("missing") or []
    b_max_d = max(b_sum.get("diameters_mm") or [0.0])
    b_max_b = max(b_sum.get("bounds_mm") or [0.0])
    notes_low = (merged_notes or "").lower()
    is_sheet_metal_unfolded = (
        (part_info or {}).get("archetype") == "sheet_metal"
        or "развёртк" in notes_low
        or "развертк" in notes_low
    )
    unfolded_cap = (
        sum(float(v) for v in (b_sum.get("bounds_mm") or [0.0]) if isinstance(v, (int, float)))
        * 1.15
    )
    m_big_d = [
        lab.value
        for t in cov_m
        for lab in (parse_label(t),)
        if lab.kind == "diameter" and lab.value and lab.value > b_max_d * 1.05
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
    if m_big_d:
        disc.append(
            f"- КРИТИЧНО (РАСХОЖДЕНИЕ ДИАМЕТРА): на чертеже прочитан диаметр Ø{max(m_big_d):g}, "
            f"но максимальный диаметр построенного тела всего Ø{b_max_d:g} — обязательно добавь наружный бурт/фланец!"
        )
    if m_big_l:
        disc.append(
            f"- КРИТИЧНО (РАСХОЖДЕНИЕ ДЛИНЫ/ГАБАРИТА): на чертеже прочитан размер {max(m_big_l):g} мм, "
            f"но максимальный габарит построенного тела всего {b_max_b:g} мм — исправь замыкающее звено размерной цепи!"
        )
    if sheet_spans and b_max_b > max(sheet_spans) * 1.06:
        disc.append(
            f"- КРИТИЧНО (ПРЕВЫШЕНИЕ ПОЛНОЙ ДЛИНЫ ДЕТАЛИ): построенный габарит {b_max_b:g} мм "
            f"БОЛЬШЕ максимального размера на всём чертеже ({max(sheet_spans):g} мм) — параллельные размеры "
            f"от одной базы были ошибочно сложены вместо вычитания! Полная длина обязана равняться общему габариту чертежа."
        )
    linear_spans: set[float] = {round(v, 2) for v in linear_vals}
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
                linear_spans.add(round(top_links[i] + top_links[j] + top_links[k], 2))

    plausible_spans: set[float] = set()
    if len(linear_vals) + len(diam_vals) >= 2:
        plausible_spans.update(linear_spans)
        plausible_spans.update(round(d, 2) for d in diam_vals)
        plausible_spans.update(radius_lug_spans)
        for link_len in chain_links:
            for d in diam_vals:
                plausible_spans.add(round(link_len + 0.5 * d, 2))
                plausible_spans.add(round(link_len + d, 2))

    bounds = [
        float(v)
        for v in (b_sum.get("bounds_mm") or [])
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    bounds_str = " × ".join(f"{v:g}" for v in bounds)
    if plausible_spans:
        seen_unconfirmed_ax: set[float] = set()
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
                    f"- КРИТИЧНО (ГАБАРИТ ОСИ НЕ ПОДТВЕРЖДЁН РАЗМЕРАМИ ЛИСТА): габарит построенного тела "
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
        disc.append(
            f"- КРИТИЧНО (НЕСООТВЕТСТВИЕ МАССЫ И ОБЪЁМА ДЕТАЛИ): по штампу масса "
            f"{mass_kg:g} кг ({mat_label}, ожидаемый объём ~{expected_vol:.0f} мм³), "
            f"а построенное тело имеет объём {built_vol:.0f} мм³ (оценка массы ~{est_mass:.3f} кг) — "
            f"пропущен корпус/фланец/бобышка или деталь ошибочно сведена к тонкой трубке!"
        )
    n_solids = int(b_sum.get("solid_count") or b_sum.get("body_count") or 1)
    archetype = str((part_info or {}).get("archetype") or "").strip().lower()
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
        m = re.search(
            r"(?:масса|mass)[^\d]{0,16}(\d+(?:[.,]\d+)?)\s*(?:кг|kg)?",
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

    if w >= 1100 and h >= 700:
        # Always guarantee 100% spatial coverage with overlapping bands so fragmented
        # OpenCV contours never leave shaft ends or outer overall dimensions in a blind spot.
        main_left = pil_full.crop((0, 0, int(w * 0.58), int(h * 0.68)))
        main_right = pil_full.crop((int(w * 0.42), 0, w, int(h * 0.68)))
        bottom_band = pil_full.crop((0, int(h * 0.46), w, h))
        zones = [
            ("ГЛАВНАЯ ПРОЕКЦИЯ — ЛЕВАЯ ПОЛОВИНА И ТОРЕЦ", main_left),
            ("ГЛАВНАЯ ПРОЕКЦИЯ — ПРАВАЯ ПОЛОВИНА, ВИД С ТОРЦА И ВЕРХНИЕ СЕЧЕНИЯ", main_right),
            (
                "НИЖНИЙ ПОЯС — ДОПОЛНИТЕЛЬНЫЕ РАЗРЕЗЫ/СЕЧЕНИЯ, ВЫНОСНЫЕ ЭЛЕМЕНТЫ, ТТ И ШТАМП",
                bottom_band,
            ),
        ]
    elif max(w, h) >= 1100:
        left_crop = pil_full.crop((0, 0, int(w * 0.58), h))
        right_crop = pil_full.crop((int(w * 0.42), 0, w, h))
        zones = [("ЛЕВАЯ ПОЛОВИНА ЛИСТА", left_crop), ("ПРАВАЯ ПОЛОВИНА ЛИСТА", right_crop)]
    else:
        zones = [("ВЕСЬ ЛИСТ", pil_full)]

    hint = ""
    if geometry_lines:
        max_sym = max(sym_scores) if sym_scores else 0.0
        hint = (
            "=== ГЕОМЕТРИЧЕСКИЙ АНАЛИЗ ВИДОВ ЛИСТА (OpenCV) ===\n"
            + "\n".join(geometry_lines)
            + (
                "\nПодсказка по форме: обнаружено несколько крупных видов с невысокой осевой "
                "симметрией — проверь, не является ли деталь составным/литым/фланцевым корпусом "
                "(используй составные extrude_sketch/extrude_box/extrude_cylinder + placement, а не одну тонкую трубку)."
                if len(top_views) >= 2 and max_sym < 0.48
                else ""
            )
        )
    return {"zones": zones, "regions": regions, "geometry_hint": hint}


def _encode_pil_png(image: Any, max_side: int) -> str:
    img = image.copy()
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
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


async def _ask_vlm_free(
    prompt: str,
    image_b64: str,
    *,
    router: Any,
    confidential: bool = True,
    max_tokens: int = 4096,
    temperature: float = 0.1,
    timeout_s: float = 180.0,
    thinking: bool | None = False,
    thinking_level: str | None = None,
) -> str:
    """Call the routed vision model WITHOUT strict json_schema grammar (Hermes-style)."""
    from app.ai.schemas import AIRequest, ChatMessage

    profile = _resolve_cad_model_profile(router)
    eff_thinking = None if (thinking and not profile.thinking_supported) else thinking
    eff_level: str | None = None
    if eff_thinking is True:
        if thinking_level and thinking_level in profile.thinking_levels:
            eff_level = thinking_level
        else:
            eff_level = profile.default_thinking_level

    eff_max_tokens = int(max_tokens)
    num_ctx = 12288
    if profile.max_context_tokens is not None:
        eff_max_tokens = min(eff_max_tokens, max(1024, profile.max_context_tokens // 2))
        num_ctx = min(num_ctx, profile.max_context_tokens)

    eff_timeout_s = max(float(timeout_s), 600.0 if eff_thinking else 300.0)
    inf_params: dict[str, Any] = {"num_ctx": num_ctx}
    if profile.min_temperature is None or temperature >= profile.min_temperature:
        inf_params["temperature"] = temperature

    req = AIRequest(
        task=profile.read_task,
        messages=[ChatMessage(role="user", content=prompt)],
        images=[image_b64],
        confidential=confidential,
        allow_cloud=profile.allow_cloud,
        preferred_model=profile.model_key,
        thinking=eff_thinking,
        thinking_level=eff_level,
        max_output_tokens=eff_max_tokens,
        inference_params=inf_params,
        metadata={},
    )
    async with asyncio.timeout(eff_timeout_s):
        resp = await router.run(req)
    return (resp.text or "").strip()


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


async def read_drawing_sheet(
    gray: Any,
    *,
    router: Any,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    record: Any | None = None,
    stage_prefix: str = "cad_api",
    vlm_model_name: str | None = None,
) -> SheetReading:
    """Shared Stage 1: rotated vertical readout, auto-rotation, and zone OCR/VLM reading."""
    import numpy as np
    from PIL import Image

    model_name = vlm_model_name or _resolve_cad_vlm_model()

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
    rotated_90_cw = pil_full.transpose(Image.Transpose.ROTATE_270)
    rot_txt = ""
    try:
        rot_txt = await _ask_vlm_free(
            _ROTATED_READ_PROMPT,
            _encode_pil_png(rotated_90_cw, 1800),
            router=router,
            confidential=confidential,
            max_tokens=3072,
            temperature=0.1,
            timeout_s=140.0,
            thinking=False,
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
                    "thinking": "",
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
            vert_after_rot = await _ask_vlm_free(
                _ROTATED_READ_PROMPT,
                _encode_pil_png(pil_full.transpose(Image.Transpose.ROTATE_270), 1800),
                router=router,
                confidential=confidential,
                max_tokens=3072,
                temperature=0.1,
                timeout_s=120.0,
                thinking=False,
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
        zone_texts.append(
            f"=== ВЕРТИКАЛЬНЫЕ РАЗМЕРЫ ЛИСТА (прочитано с поворотом 90°) ===\n{rot_txt}"
        )
        vlm_texts.append(rot_txt)
        rotated_vlm_texts.append(rot_txt)

    sheet_analysis = _analyze_sheet_regions_and_geometry(arr, pil_full)
    zones = sheet_analysis["zones"]
    detected_regions = sheet_analysis["regions"]
    geometry_hint = sheet_analysis["geometry_hint"]
    if geometry_hint:
        zone_texts.append(geometry_hint)

    for z_title, z_img in zones:
        try:
            txt = await _ask_vlm_free(
                _ZONE_READ_PROMPT,
                _encode_pil_png(z_img, 2048),
                router=router,
                confidential=confidential,
                max_tokens=4096,
                temperature=0.1,
                timeout_s=150.0,
                thinking=False,
            )
            await _log(
                read_stage,
                "running",
                f"Прочитана зона: {z_title[:80]}",
                {
                    "_model_output": {
                        "kind": read_stage,
                        "model": model_name,
                        "prompt": f"[{z_title}]\n{_ZONE_READ_PROMPT}",
                        "answer": txt,
                        "thinking": "",
                        "parsed": bool(txt),
                    }
                },
            )
            if txt:
                zone_texts.append(f"=== {z_title} ===\n{txt}")
                vlm_texts.append(txt)
                upright_vlm_texts.append(txt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_api_zone_read_failed", zone=z_title, error=str(exc)[:200])

    merged_notes = "\n\n".join(zone_texts).strip()
    if seed_passport and isinstance(seed_passport, dict):
        merged_notes = (
            f"=== ПАСПОРТ ЧЕРТЕЖА ===\n{json.dumps(seed_passport, ensure_ascii=False)}\n\n"
            + merged_notes
        )
    all_read_text = f"{rot_txt}\n" + "\n\n".join(vlm_texts)
    if upright_vlm_texts:
        # Take bare linear numbers strictly from upright zone passes so sideways OCR typos
        # on the 90°-rotated pass (e.g. reading horizontal 185 as 195) never pollute hard checks,
        # while still keeping vertical structured callouts (Ø..., M..., R..., N отв., c×45°).
        merged_labels: list[str] = []
        seen_labels: set[str] = set()
        for tok in [
            *_extract_labels_from_notes("\n\n".join(upright_vlm_texts), structured_only=False),
            *_extract_labels_from_notes("\n\n".join(rotated_vlm_texts), structured_only=True),
        ]:
            if tok not in seen_labels:
                seen_labels.add(tok)
                merged_labels.append(tok)
        extracted_labels = merged_labels[:160]
    else:
        extracted_labels = _collect_vlm_labels(vlm_texts)
    is_scheme_decl = bool(
        re.search(r"(?im)^\s*(?:[-*]\s*)?SHEET_KIND\s*:\s*scheme\b", all_read_text)
    )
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
            {"zones": len(vlm_texts), "labels_count": len(extracted_labels)},
        )

    overview_b64 = _encode_pil_png(pil_full, 2048)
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
    synth_max_tokens = 16384 if use_thinking else 6144
    raw_reply = await _ask_vlm_free(
        synth_prompt,
        overview_b64,
        router=router,
        confidential=confidential,
        max_tokens=synth_max_tokens,
        temperature=0.1,
        timeout_s=300.0,
        thinking=use_thinking,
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
                "thinking": "",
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
                    part_info=attempt_build.part_info,
                    pmi=attempt_build.pmi,
                    labels=extracted_labels,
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
                repair_max_tokens = (
                    (8192 if model_profile.supports_low_effort else 12288) if use_thinking else 6144
                )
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
                            "thinking": "",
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
            labels=extracted_labels,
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
    try:
        projected_views = await project_candidate(candidate, views=("front", "top", "side"))
        overlay_png = render_orthographic_audit_panel(arr, projected_views, brep_summary)
    except Exception as proj_exc:  # noqa: BLE001
        logger.warning("cad_api_project_failed", error=str(proj_exc)[:200])

    def _compute_hard_discrepancies(
        b_sum: dict[str, Any],
        cov_dict: dict[str, Any],
        b_res: CadApiBuildResult,
        drop_list: list[str],
    ) -> list[str]:
        return compute_hard_discrepancies(
            b_sum,
            cov_dict,
            extracted_labels=extracted_labels,
            part_info=b_res.part_info,
            merged_notes=merged_notes,
            soft_warnings=b_res.soft_warnings,
            drop_list=drop_list,
        )

    # Stage 4: Closed-loop visual orthographic self-audit (up to 2 refinement rounds)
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
                audit_b64 = base64.b64encode(overlay_png).decode("ascii")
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
                    code=code[:8000],
                )
                audit_max_tokens = 12288 if use_thinking else 6144
                audit_reply = await _ask_vlm_free(
                    audit_prompt,
                    audit_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=audit_max_tokens,
                    temperature=0.1,
                    timeout_s=240.0,
                    thinking=use_thinking,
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
                            "thinking": "",
                            "parsed": bool(audit_reply.strip()),
                        },
                    },
                )
                if (
                    audit_reply.strip().upper().startswith("VERIFIED")
                    and not critical_discrepancies
                ):
                    notes.append("визуальная сверка проекций FreeCAD: VERIFIED")
                    break
                rev_code = extract_python_code(audit_reply)
                if not rev_code or rev_code == code or "cad." not in rev_code:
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
                        old_score = (
                            -_envelope_penalty(hard_discrepancies),
                            -len(critical_discrepancies),
                            -len(build_res.soft_warnings),
                            round(old_kcov, 3),
                            -len(kernel_report.get("warnings") or []) - len(dropped_reasons),
                        )
                        rev_critical = [d for d in rev_hard if "КРИТИЧНО" in d]
                        new_score = (
                            -_envelope_penalty(rev_hard),
                            -len(rev_critical),
                            -len(rev_build.soft_warnings),
                            round(rev_kcov, 3),
                            -len(rev_rep.get("warnings") or []) - len(rev_dropped),
                        )
                        excessive_bloat = (
                            not critical_discrepancies
                            and not rev_critical
                            and len(rev_cand.features) > len(candidate.features) + 8
                            and (rev_kcov - old_kcov) < 0.05
                        )
                        if new_score >= old_score and not excessive_bloat:
                            build_res = rev_build
                            candidate = rev_cand
                            artifacts = rev_art
                            kernel_report = rev_rep
                            coverage = rev_cov
                            code = rev_code
                            brep_summary = rev_sum
                            dropped_reasons = list(rev_dropped)
                            accepted_revision = True
                            try:
                                projected_views = await project_candidate(
                                    candidate, views=("front", "top", "side")
                                )
                                overlay_png = render_orthographic_audit_panel(
                                    arr, projected_views, brep_summary
                                )
                            except Exception:  # noqa: BLE001
                                pass
                            notes.append(
                                f"уточнено после сверки проекций FreeCAD (раунд {audit_round}, "
                                f"покрытие ядра {old_kcov:.0%}→{rev_kcov:.0%})"
                            )
                            if not rev_critical:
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

    # Final hard-discrepancy check (runs even if visual audit was skipped or disabled).
    final_hard = _compute_hard_discrepancies(brep_summary, coverage, build_res, dropped_reasons)
    assumptions = [
        str(a).strip()
        for a in (getattr(build_res, "assumptions", None) or candidate.missing_data or [])
        if str(a).strip()
    ]
    raw_reasons = [
        *build_res.soft_warnings,
        *dropped_reasons,
        *(line.lstrip("- ").strip() for line in final_hard if "КРИТИЧНО" in line),
    ]
    if assumptions:
        raw_reasons.append(
            "Угаданные размеры (требуется подтверждение): " + "; ".join(assumptions[:4])
        )
    review_reasons: list[str] = []
    for item in raw_reasons:
        cleaned_reason = str(item).strip()
        if cleaned_reason and cleaned_reason not in review_reasons:
            review_reasons.append(cleaned_reason)
    review_reasons = review_reasons[:10]
    degraded = bool(review_reasons)

    notes.extend(build_res.notes)
    notes.append(
        f"FreeCAD B-Rep: {' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм, "
        f"объём {brep_summary['volume_mm3']:g} мм³, тел: {brep_summary['body_count']}"
    )
    await _log(
        "cad_api.compile",
        "completed",
        f"CAD API (FreeCAD): тело построено ({' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм)",
        {**brep_summary, "degraded": degraded, "review_reasons": review_reasons},
    )
    coverage = {
        **coverage,
        "kernel_only": evaluate_unified_kernel_coverage(extracted_labels, kernel_report),
    }
    return CadApiPipelineResult(
        ok=True,
        sheet_kind="detail",
        candidate=candidate,
        artifacts=artifacts,
        kernel_report=kernel_report,
        compatibility_spec=build_res.compatibility_spec,
        part_info=build_res.part_info,
        pmi=build_res.pmi,
        labels=extracted_labels,
        coverage=coverage,
        overlay_png=overlay_png,
        code=code,
        notes=notes,
        regions=detected_regions,
        degraded=degraded,
        review_reasons=review_reasons,
        turns=turns,
    )
