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
    render_orthographic_audit_panel,
    summarize_kernel_brep,
)
from app.ai.cad_ir.feature_tree import FeatureTreeCandidate

logger = structlog.get_logger(__name__)

_ROTATED_READ_PROMPT = """Ты — инженер-конструктор. Перед тобой чертёж, повёрнутый на 90° по часовой стрелке, чтобы ВСЕ вертикальные размеры ГОСТ (диаметры Ø на торцах валов/втулок и вертикальные высоты) читались ГОРИЗОНТАЛЬНО слева направо!
Выпиши кратко и ТОЧНО:
1. Ориентация исходного листа: если основная надпись (штамп с названием детали) на ЭТОЙ повёрнутой картинке встала ГОРИЗОНТАЛЬНО в правом нижнем углу (то есть исходный скан был повёрнут боком на 90° против часовой стрелки), напиши строго `SHEET_ROTATION_NEEDED: 90_CW`. Иначе напиши `SHEET_ROTATION_NEEDED: NONE`.
2. Если это 2D-схема (электрическая, гидравлическая, P&ID) — напиши `SHEET_KIND: scheme`.
3. Если на листе показан РОВНО ОДИН плоский вид не-тела-вращения (нет второго вида, нет разреза, нет толщины `s...` и нет глубины по 3-й оси — например сварной кронштейн только спереди) — напиши `UNDERDETERMINED_SINGLE_VIEW: yes`. Иначе `UNDERDETERMINED_SINGLE_VIEW: no`.
4. Выпиши ВСЕ размеры, которые на этой повёрнутой картинке стоят ГОРИЗОНТАЛЬНО слева направо (особенно диаметры `Ø...` на левом и правом краю детали, допуски `h6/H7/js7`, внутренние диаметры, высоты `30`, `76`, `100`, `72` и т.п.) цифра в цифру, без повторов."""

_ZONE_READ_PROMPT = """Ты — ведущий инженер-конструктор. Перед тобой фрагмент технического чертежа в высоком разрешении.
Выпиши кратко и ТОЧНО всё, что видно на этом фрагменте:
1. Основная надпись (штамп): название детали, обозначение, материал, масштаб, масса, формат (если виден штамп).
2. Виды, разрезы, сечения, выносные элементы (например: «главный разрез», «вид слева», «Б-Б», «В-В», «Г-Г», «выносной элемент А»).
3. ОБЯЗАТЕЛЬНО раздели диаметры по ГОСТ 2.305 на три группы:
   - НАРУЖНЫЕ диаметры (`OUTER`): размерные линии снаружи заштрихованных стенок, ступени вала/фланца, посадки вала строчными буквами (`h6`, `js6`, `k6`, `g6`, `m6`), наружные резьбы. Вертикальный размер `Ø...`, размерные линии которого охватывают верхнюю и нижнюю наружные образующие у самого левого или правого торца, задаёт истинный наружный диаметр цилиндра вплоть до этого торца! Если на одном торце разреза стоят два концентричных `Ø`, больший (по наружному контуру заштрихованной стенки) — это `OUTER`, а меньший внутри незаштрихованной полости — `BORE`.
   - ВНУТРЕННИЕ диаметры расточки (`BORE`): стрелки внутри незаштрихованного осевого канала, посадки отверстия ЗАГЛАВНЫМИ буквами (`H7`, `H8`), внутренние конусы (`▷ 7:24`, `1:10`, `1:20`), внутренние резьбы, внутренние проточки/канавки и внутренние шпоночные пазы ступиц (размер `d + t2`, например `33,3` при отверстии `Ø30`).
   - ПОПЕРЕЧНЫЕ (РАДИАЛЬНЫЕ) ОТВЕРСТИЯ В СТЕНКЕ (`CROSS_HOLES`): малые диаметры `Ø...` (и наружные/внутренние цековки `Ø...` глубиной `...`), вынесенные полками от узких поперечных каналов, прорезающих заштрихованную стенку поперёк оси (часто с цепочкой межосевых расстояний вдоль оси до ближайшего торца) — НИКОГДА не записывай их в наружные ступени `OUTER`!
4. Все линейные размеры (отдельно выдели ЕДИНСТВЕННЫЙ полный габарит длины `L_total` от крайнего левого до крайнего правого торца, и параллельные размеры от баз/торцов — их нельзя складывать между собой!), фаски (`1×45°`, `6 фасок`), радиусы (внимательно проверяй десятичную запятую в малых радиусах на выносных элементах, например `R1,6` vs `R16`, `R0,5` vs `R5`), канавки, шпоночные пазы (наружные на валу, внутренние в отверстии ступицы, сегментные `R...`), шлицы (`D-z×d×D×b`), таблицы параметров зубчатых колёс (`Модуль m`, `Число зубьев z`, `Делительный диаметр d`), отверстия (осевые по окружности центров `Ø_pcd`, наклонные каналы под углом `45°` от окружности `Ø_pcd`, поперечные/радиальные с цековкой).
5. ВСЮ шероховатость (`Ra 0,80`, `1,6`, `3,2`, общая в правом верхнем углу `6,3 (✓)`), базы (`Д`), допуски формы/биения (`↗ 0,008 Д`, `↗ 0,03 Д`), твёрдость (`HRC 58...62`) и ВСЕ нумерованные пункты Технических требований (`1...N`) ДОСЛОВНО!
6. Если это 2D-схема (электрическая, гидравлическая, P&ID) — напиши `SHEET_KIND: scheme`.
7. Если на листе ровно ОДИН плоский вид не-тела-вращения БЕЗ толщины `s...`, БЕЗ глубины и БЕЗ второго вида/разреза — напиши `UNDERDETERMINED_SINGLE_VIEW: yes`.
Отвечай структурированным простым текстом (без огромных JSON-массивов, без повторов)."""

_CAD_API_CHEATSHEET = """ДОСТУПНЫЙ API `cad` (Python + `math`, уже создан объект `cad = CadBuilder()`):
- `cad.set_part(name="...", designation=None, material=None, scale=None, archetype="rotation"|"plate"|"prismatic"|"weldment"|"sheet_metal"|"assembly", default_roughness=None, mass_kg=None, sheet_format=None)`
- `cad.refuse(reason="...")` — ТОЛЬКО если это 2D-схема или на чертеже ровно ОДИН плоский вид без второго вида/разреза и без указанной толщины/глубины (3D принципиально неопределимо).

1) ТЕЛА ВРАЩЕНИЯ (валы, шпиндели, втулки, фланцы, ступенчатые полые детали; ось вращения +Z от z=0 слева направо):
- `cad.revolve_steps(outer=[{"d": 102, "l": 14, "tolerance": "h6(-0,022)", "roughness": "Ra 1,6"}, {"d": 75, "l": 18, "thread": "M75x1,5", "pitch": 1.5}, (d, L), (d_start, L, d_end)], bore=[{"d": 56.55, "l": 78, "taper": "7:24", "expanding": False, "roughness": "Ra 0,80"}, {"d": 44, "l": 50, "tolerance": "H7(+0,025)"}, ...], bore_start_mm=0.0, bore_from="left"|"right", body_index=0)`
  * `outer` — ступени СЛЕВА НАПРАВО, сумма `L` = полная длина детали `L_total`. В чертежах ГОСТ 2.307 размерная цепь всегда НЕЗАМКНУТАЯ: задан общий габарит `L_total` и размеры крайних участков/баз, а длина одного (замыкающего) участка вычисляется строго вычитанием `l_closing = L_total - (...)`, чтобы сумма длин ступеней ТОЧНО равнялась `L_total` по построению! НЕ пиши `assert`, который роняет скрипт до вызова `cad.*`.
  * `bore` — внутренняя расточка (если на разрезе деталь полая!). Для сквозного отверстия сумма длин `bore` = полной длине. Для конуса внутри укажи `(d_start, L, d_end)` или `{"d": ..., "l": ..., "taper": "7:24", "expanding": False}`.
- `cad.revolve_profile(outer_rz=[(r0, z0), (r1, z1), ...], bore_rz=[(rb0, zb0), ...], bore_runs=None, body_index=0)` — произвольный контур `(r, z)` в мм.
- `cad.keyway(axial_start_mm, length_mm, width_mm, depth_mm, angle_deg=0.0, end_type="closed", tolerance=None, roughness=None)` — НАРУЖНЫЙ призматический шпоночный паз на валу.
- `cad.internal_keyway(width_mm, bore_height_mm=None, depth_mm=None, axial_start_mm=0.0, length_mm=None, angle_deg=0.0, tolerance=None)` — ВНУТРЕННИЙ шпоночный паз в отверстии зубчатого колеса/втулки/шкива по ГОСТ 23360 (`bore_height_mm` = размер `d + t2`, например `33.3` при отверстии `Ø30`; НИКОГДА не используй наружный `cad.keyway` для паза в отверстии!).
- `cad.woodruff_keyway(axial_center_mm, width_mm, depth_mm, cutter_radius_mm=None, cutter_diameter_mm=None, angle_deg=0.0, tolerance=None)` — сегментный шпоночный паз (ГОСТ 24071).
- `cad.gear_teeth(module_mm, teeth, width_mm=None, axial_start_mm=0.0, pitch_diameter_mm=None, tip_diameter_mm=None)` — зубья цилиндрического зубчатого колеса по таблице параметров ГОСТ 2.403 (`Модуль m`, `Число зубьев z`, `Делительный диаметр d`).
- `cad.splines(count, inner_diameter_mm, outer_diameter_mm, width_mm, axial_start_mm, length_mm, internal=False)` — прямобочные шлицы по ГОСТ 1139 (например `D-6×23×28×6` → `count=6, inner_diameter_mm=23, outer_diameter_mm=28, width_mm=6`).
- `cad.flats(axial_start_mm, length_mm, across_flats_mm=None, flat_distance_mm=None, count=2, start_angle_deg=0.0)` — фрезерованные лыски под ключ (`count=2`), 3 лыски на фланце (`count=3`) или шестигранник (`count=6`) на теле вращения!
- `cad.groove(axial_z_mm, width_mm, depth_mm=None, root_diameter_mm=None, internal=False, tolerance=None, roughness=None)` — кольцевая проточка/канавка (наружная или внутренняя в расточке при `internal=True`).
- `cad.face_groove(outer_diameter_mm, inner_diameter_mm, depth_mm, from_face="zmin"|"zmax")` — кольцевая торцевая выточка.
- `cad.cross_hole(diameter_mm, axial_z_mm, count=1, angle_deg=0.0, spacing_deg=None, through=True, depth_mm=None, single_wall=False, counterbore_diameter_mm=None, counterbore_depth_mm=None, inner_counterbore_diameter_mm=None, inner_counterbore_depth_mm=None, tolerance=None)` — радиальные (поперечные) отверстия; ставь `single_wall=True`, если канал на разрезе прорезает только ОДНУ стенку полого вала, и задавай наружную/внутреннюю цековку при наличии.
- `cad.bolt_circle(count, pcd_mm, hole_diameter_mm, through=True, depth_mm=None, start_angle_deg=0.0, spacing_deg=None, from_face="zmax"|"zmin", entry_offset_mm=0.0, thread=None, pitch_mm=None, inclination_deg=None, radial_direction="outward"|"inward", tolerance=None)` — осевые отверстия по окружности (указывай `from_face="zmin"` для отверстий в левом торце/фланце!) и наклонные масляные каналы (`inclination_deg=45, radial_direction="outward"`).
- `cad.thread(spec, diameter_mm, length_mm, axial_start_mm=0.0, pitch_mm=None, internal=False, tolerance=None)`

2) ПЛИТЫ, ФЛАНЦЫ, ПРИЗМАТИЧЕСКИЕ КОРПУСА, ШЕСТИГРАННИКИ, ЛИСТОВЫЕ И СВАРНЫЕ УЗЛЫ:
- `cad.extrude_box(width_mm, height_mm, depth_mm, corner_radius_mm=None, centered=False, body_index=0, placement=None)` — коробка (`centered=False`: `x∈[0,W], y∈[0,H], z∈[0,D]`; `centered=True`: центр в `(0,0)`).
- `cad.extrude_cylinder(diameter_mm, depth_mm, bore_diameter_mm=None, body_index=0, placement=None)` — круглый фланец/диск с центром в `(0, 0)`.
- `cad.extrude_polygon(sides, depth_mm, across_flats_mm=None, circumdiameter_mm=None, bore_diameter_mm=None, body_index=0)` — шестигранник (`sides=6, across_flats_mm=S`) и др.
- `cad.extrude_sketch(contour=[(x0,y0), (x1,y1), ...], depth_mm=..., body_index=0, placement=None)` — замкнутый контур пластины/кронштейна/корпуса. Для дуг используй `cad.arc_points(cx, cy, r, start_deg, end_deg, steps=16)`!
- `cad.sheet_metal_bend(flanges_mm=[...], turns=[1, -1, ...], radius_mm=..., thickness_mm=..., width_mm=...)` — гнутая листовая деталь.
- **Сложные составные детали**: можно вызывать несколько `extrude_box` / `extrude_cylinder` / `extrude_sketch` с `body_index=0` — `cad` АВТОМАТИЧЕСКИ объединит их (`fuse`). Для вырезов используй `cad.cut_box(...)` или `cad.cut_cylinder(...)`.
- `cad.hole(diameter_mm, center_x_mm=0, center_y_mm=0, through=True, depth_mm=None, from_face="zmax", thread=None, on_plane=None, placement=None, body_index=0)`
- `cad.pocket(...)` / `cad.boss(...)` / `cad.rib(...)` / `cad.slot_cut(...)` / `cad.intersect_view(...)` / `cad.cut_prism(...)` / `cad.shell(...)` / `cad.boolean(...)`
- `cad.chamfer(size_mm, at_z_mm=..., diameter_mm=...)` / `cad.fillet(radius_mm, at_z_mm=..., diameter_mm=...)`

3) ДОПУСКИ, ШЕРОХОВАТОСТЬ, БАЗЫ, БИЕНИЕ, ТВЁРДОСТЬ И ТЕХНИЧЕСКИЕ ТРЕБОВАНИЯ (ОБЯЗАТЕЛЬНО ЗАПОЛНЯЙ ВСЕ!):
- `cad.add_tolerance(target="Ø102", tolerance="h6(-0,022)", nominal_mm=102.0)`
- `cad.add_roughness(value="Ra 0,80", target="шейка Ø80js6")` / `cad.add_roughness("Ra 6,3", default=True)`
- `cad.add_datum(symbol="Д", target="шейка Ø80js6")`
- `cad.add_gdt(symbol="↗", value_mm=0.008, datum="Д", target="конус 7:24")`
- `cad.add_hardness(text="HRC 58...62", target="шейка Ø80")`
- `cad.set_technical_requirements(["1. Т.О. ...", "2. Острые кромки притупить.", ...])`"""

_SYNTHESIS_PROMPT = """Ты — главный инженер-конструктор CAD. Построй точную 100%-копию детали с чертежа в 3D через FreeCAD API `cad` и перенеси ВСЕ допуски, шероховатости, базы, биения, твёрдость и технические требования.

ПРАВИЛА ИНЖЕНЕРА:
1. Внимательно изучи обзорный чертёж на изображении И высокоточные выписки размеров всех зон ниже.
2. ВСЕГДА строй деталь в номинальных миллиметрах 1:1 по написанным на чертеже цифрам (не умножай и не дели числа на масштаб штампа 1:2 / 4:1).
3. СТРОГО РАЗДЕЛЯЙ НАРУЖНЫЙ ПРОФИЛЬ (`outer`), ВНУТРЕННЮЮ РАСТОЧКУ (`bore`) И ПОПЕРЕЧНЫЕ ОТВЕРСТИЯ ПО ГОСТ 2.305:
   - НИКОГДА не ставь внутренний диаметр расточки (стрелки внутри незаштрихованного канала, посадки отверстия заглавными буквами `H7`/`H8`, внутренний конус, внутреннюю резьбу) в `outer`! Они принадлежат ТОЛЬКО `bore`!
   - ПРАВИЛО ТОРЦЕВОГО ДИАМЕТРА (ГОСТ 2.305): когда у одного торца разреза полой детали стоят ДВА концентричных размера `Ø`, проверь заштрихованную стенку! Если заштрихованная стенка доходит до самого торца по большему `Ø_out` (часто с посадкой вала `h6/js6` или соседней наружной резьбой `M...`), то `Ø_out` — это наружная ступень `outer` ВПЛОТЬ до торца (`z = 0` или `z = L_total`), а меньший концентричный `Ø_in` (и внутренняя резьба `M...`) внутри незаштрихованной полости принадлежит СТРОГО `bore` (а внутренние проточки внутри расточки — `cad.groove(..., internal=True)`). НИКОГДА не уменьшай `outer` у торца до диаметра внутренней расточки или малого отверстия!
   - ПРАВИЛО РАДИАЛЬНЫХ ОТВЕРСТИЙ И ЦЕКОВОК: строй КАЖДОЕ поперечное отверстие из `CROSS_HOLES` строго через `cad.cross_hole(diameter_mm=..., axial_z_mm=..., single_wall=True/False, counterbore_diameter_mm=..., counterbore_depth_mm=..., inner_counterbore_diameter_mm=..., inner_counterbore_depth_mm=...)` (для цепочки от правого торца вычисляй `axial_z_mm = L_total - dist_from_right`), а НЕ как ступени `outer`!
   - Самый большой наружный диаметр/фланец из вертикальных размеров у торца ОБЯЗАТЕЛЬНО должен быть в `outer`!
4. ОБЪЕДИНЯЙ ВСЕ МЕСТНЫЕ РАЗРЕЗЫ, СЕЧЕНИЯ, ЗУБЬЯ, ШЛИЦЫ И ВЫНОСНЫЕ ЭЛЕМЕНТЫ НА ОДНО ТЕЛО:
   - Дополнительные разрезы/сечения (`Б-Б`, `В-В`, `Г-Г`), вид с торца и выносные элементы (`А`) показывают элементы ТОЙ ЖЕ детали — переноси ВСЕ их ступени, канавки (наружные и внутренние), наружные и внутренние (`cad.internal_keyway`) шпоночные пазы, сегментные шпонки (`cad.woodruff_keyway`), шлицы (`cad.splines`, если есть обозначение `D-z×d×D×b`), зубья (`cad.gear_teeth`, если есть таблица `Модуль m / Число зубьев z`), поперечные отверстия с цековками, осевые отверстия (правильно указывая `from_face="zmin"` для левого торца и `from_face="zmax"` для правого!) и наклонные каналы.
   - ПРАВИЛО ОКРУЖНОСТИ ЦЕНТРОВ (`PCD`): если группа отверстий (`N отв. Ø...` или `N отв. M...`) на виде с торца или на местном разрезе привязана к делительному диаметру `Ø_pcd` — в том числе наклонные масляные/дренажные каналы под углом `45°` от окружности `Ø_pcd` — ВСЕГДА строй их через `cad.bolt_circle(count=N, pcd_mm=Ø_pcd, hole_diameter_mm=..., inclination_deg=..., from_face=...)` (а не `cross_hole`), чтобы точно воспроизвести и `Ø_pcd`, и наклон!
5. ПРАВИЛО НЕЗАМКНУТОЙ ЦЕПИ И ПАРАЛЛЕЛЬНЫХ БАЗОВЫХ РАЗМЕРОВ (ГОСТ 2.307):
   - ПАРАЛЛЕЛЬНЫЕ размеры, отложенные от одного торца друг внутри друга (например `24,5` внутри `40,5` внутри общей длины `58`, или `27` внутри `150` внутри `240` внутри `470`) — это КООРДИНАТЫ от одной базы, а НЕ последовательные длины ступеней! НИКОГДА не складывай параллельные размеры от одной базы (это раздувает длину детали больше габарита `L_total`!). Вычитай вложенные базы (`40.5 - 24.5`, `58 - 40.5`)!
   - Размерная цепь всегда незамкнута: незаразмеренный замыкающий участок выражай алгебраически `l_closing = L_total - (sum_left + sum_right)`, чтобы сумма длин `outer` и сквозной `bore` ТОЧНО равнялась единственной общей длине `L_total`, и НЕ пиши `assert`, который роняет скрипт! Диаметр расточки `bore` на каждом участке ОБЯЗАТЕЛЬНО строго меньше `outer` на том же участке!
6. ПРАВИЛО ОДНОГО ВИДА ПО ГОСТ 2.307:
   - Если на чертеже плоская деталь/планка в ОДНОМ виде, НО указана толщина `s...` (`s3`, `s2,5`) — строй её через `cad.extrude_sketch(..., depth_mm=...)` + `cad.hole(...)`.
   - Вызывай `cad.refuse("...")` ТОЛЬКО если ровно ОДИН плоский вид не-тела-вращения БЕЗ `s...` и БЕЗ второго вида/разреза.
7. ОБЯЗАТЕЛЬНО ПЕРЕНЕСИ 100% ИНЖЕНЕРНЫХ ДАННЫХ В СКРИПТ:
   - В `cad.set_part(...)`: `name`, `designation`, `material`, `scale`, `default_roughness` (если есть в правом верхнем углу).
   - На ступенях `outer`/`bore` и пазах: `"tolerance"` и `"roughness"`, плюс `cad.add_tolerance(...)`, `cad.add_roughness(...)`, `cad.add_datum(...)`, `cad.add_gdt(...)`, `cad.add_hardness(...)`, `cad.set_technical_requirements([...])` со ВСЕМИ пунктами ТТ дословно!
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
- Если произошёл `AssertionError` по сумме длин или `Bore total axial end ... exceeds outer total length` — по ГОСТ 2.307 одно из звеньев цепи является замыкающим (без отдельного размера на чертеже): проверь выписку размеров выше и вычисли длину незаразмеренного/среднего участка через вычитание `l_closing = L_total - sum_known_steps`, чтобы сумма ступеней `outer` (и сквозной расточки `bore`) ТОЧНО равнялась `L_total`. Удали хрупкие `assert`, если они ломают выполнение до вызова `cad.*`.
- Исправь причину ошибки (неверные аргументы, незамкнутый/самопересекающийся эскиз, отверстие/паз выходит за пределы тела, диаметр расточки >= наружного, `axial_start_mm + length_mm > L_total`), сохранив всю верную геометрию детали.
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

Сверь форму, максимальный наружный диаметр/фланец, длину, внутреннюю полость/расточку (и внутренний конус, если он есть!), отверстия, шпоночные пазы и резьбы слева и справа.
- Отвечай `VERIFIED` ТОЛЬКО если главная форма, максимальные габариты (включая наибольший наружный Ø бурта/фланца и длину!), внутренняя полость и ключевые элементы действительно совпадают с чертежом слева.
- Если пропущен фланец/бурт (например на чертеже Ø102, а тело построено только Ø80), перепутан внутренний и наружный конус, неверна длина или пропущены ключевые элементы — ОБЯЗАТЕЛЬНО выдай ПОЛНЫЙ исправленный скрипт в блоке ```python ... ```."""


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
    turns: int = 0


def _encode_pil_png(image: Any, max_side: int) -> str:
    img = image.copy()
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _cad_thinking_enabled() -> bool:
    """Respect operator thinking toggle for CAD reasoning."""
    try:
        from app.api.ai_settings import get_ai_config, thinking_enabled_for

        return bool(thinking_enabled_for(get_ai_config(), "cad"))
    except Exception:  # noqa: BLE001
        return True


def _extract_labels_from_notes(notes_text: str) -> list[str]:
    """Pull verbatim dimension tokens from high-res zone notes without tolerance/GOST noise."""
    found: list[str] = []
    seen: set[str] = set()
    structured_patterns = (
        r"[MМ]\s*\d+(?:[.,]\d+)?(?:\s*[xх×]\s*\d+(?:[.,]\d+)?)?",
        r"[Øø⌀]\s*\d+(?:[.,]\d+)?(?:\s*[A-Za-zА-Яа-я]{1,2}\d+)?",
        r"\d+\s*отв\.?\s*[Øø⌀MМ]?\s*\d+(?:[.,]\d+)?",
        r"(?<![A-Za-zА-Яа-я])R\s*\d+(?:[.,]\d+)?",
        r"\d+(?:[.,]\d+)?\s*[×xх]\s*45°",
    )
    for pat in structured_patterns:
        for m in re.finditer(pat, notes_text):
            tok = m.group(0).strip()
            if tok and tok not in seen:
                seen.add(tok)
                found.append(tok)

    # Mask GOST citations, hardness ranges (HRC/HB/HV), scale/taper ratios (1:2, 7:24, 1:20),
    # inspection-length prose ("на длине 300 мм"), ISO tolerance grades (IT14/2, H14, h14, АТ6),
    # roughness values (Ra 6,3 / Rz 20), numbered list prefixes, and signed tolerance deviations
    # before pulling linear dimensions so overall dimensions are never crowded out.
    cleaned = re.sub(r"ГОСТ\s*[\d.\-]+", " ", notes_text, flags=re.IGNORECASE)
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
) -> str:
    """Call the vision model WITHOUT strict json_schema grammar (Hermes-style)."""
    from app.ai.cad_recognize.spec_vectorize import _first_vision_model, _model_supports_thinking
    from app.ai.schemas import AIRequest, AITask, ChatMessage
    from app.ai.task_routing import get_routing_for

    read_task = (
        AITask.CAD_SPEC_READ
        if get_routing_for(AITask.CAD_SPEC_READ).primary
        else AITask.DRAWING_ANALYSIS_VLM
    )
    seeing_model, _can_see = _first_vision_model(read_task)
    eff_thinking = thinking
    if thinking and not _model_supports_thinking(seeing_model):
        eff_thinking = None

    req = AIRequest(
        task=read_task,
        messages=[ChatMessage(role="user", content=prompt)],
        images=[image_b64],
        confidential=confidential,
        allow_cloud=False,
        preferred_model=seeing_model,
        thinking=eff_thinking,
        max_output_tokens=max_tokens,
        inference_params={"temperature": temperature, "num_ctx": 12288},
        metadata={},
    )
    async with asyncio.timeout(timeout_s):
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
        base_kinds = {"extrude", "revolve", "loft", "sweep", "intersect", "cut_prism", "boolean"}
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


async def run_cad_api_pipeline(
    gray: Any,
    *,
    router: Any | None = None,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    record: Any | None = None,
    enable_visual_audit: bool = True,
    budget_s: float = 420.0,
) -> CadApiPipelineResult:
    """Run the full Hermes-style FreeCAD API 3D construction pipeline on a raster sheet."""
    import numpy as np
    from PIL import Image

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

    async def _log(
        stage: str, status: str, msg: str, details: dict[str, Any] | None = None
    ) -> None:
        if record is not None:
            await record(stage, status, msg, details or {})

    arr = np.asarray(gray)
    pil_full = Image.fromarray(arr).convert("RGB")
    notes: list[str] = []

    # Stage 1a: 90° CW rotated high-res readout — makes all vertical GOST
    # dimensions (shaft/sleeve end Ø stacks, plate/housing heights) horizontal
    # left-to-right text AND detects sideways-scanned A3/A4 sheets!
    await _log(
        "cad_api.read",
        "started",
        "Чтение чертежа в высоком разрешении (вертикальные размеры + зоны)",
    )
    zone_texts: list[str] = []
    rotated_90_cw = pil_full.transpose(Image.Transpose.ROTATE_270)
    rot_txt = ""
    try:
        rot_txt = await _ask_vlm_free(
            _ROTATED_READ_PROMPT,
            _encode_pil_png(rotated_90_cw, 1800),
            router=router,
            confidential=confidential,
            max_tokens=2560,
            temperature=0.1,
            timeout_s=140.0,
            thinking=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_api_rotated_read_failed", error=str(exc)[:200])

    if pil_full.height > pil_full.width * 1.15 and re.search(
        r"(?im)^\s*(?:[-*]\s*)?SHEET_ROTATION_NEEDED\s*:\s*90_CW\b", rot_txt
    ):
        pil_full = rotated_90_cw
        arr = np.rot90(arr, k=-1).copy()
        notes.append("исходный скан был повёрнут на 90° — автоматически выровнен по штампу")
    elif rot_txt:
        zone_texts.append(
            f"=== ВЕРТИКАЛЬНЫЕ РАЗМЕРЫ ЛИСТА (прочитано с поворотом 90°) ===\n{rot_txt}"
        )

    w, h = pil_full.size
    if w >= 1100 and h >= 700:
        main_left = pil_full.crop((0, 0, int(w * 0.58), int(h * 0.68)))
        main_right = pil_full.crop((int(w * 0.42), 0, w, int(h * 0.68)))
        bottom_band = pil_full.crop((0, int(h * 0.48), w, h))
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

    for z_title, z_img in zones:
        try:
            txt = await _ask_vlm_free(
                _ZONE_READ_PROMPT,
                _encode_pil_png(z_img, 2048),
                router=router,
                confidential=confidential,
                max_tokens=3072,
                temperature=0.1,
                timeout_s=150.0,
                thinking=False,
            )
            if txt:
                zone_texts.append(f"=== {z_title} ===\n{txt}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_api_zone_read_failed", zone=z_title, error=str(exc)[:200])

    merged_notes = "\n\n".join(zone_texts).strip()
    if seed_passport and isinstance(seed_passport, dict):
        merged_notes = (
            f"=== ПАСПОРТ ЧЕРТЕЖА ===\n{json.dumps(seed_passport, ensure_ascii=False)}\n\n"
            + merged_notes
        )
    all_read_text = f"{rot_txt}\n{merged_notes}"
    extracted_labels = _extract_labels_from_notes(merged_notes)
    is_scheme_decl = bool(
        re.search(r"(?im)^\s*(?:[-*]\s*)?SHEET_KIND\s*:\s*scheme\b", all_read_text)
    )
    has_mech_diams = any(t.startswith(("Ø", "ø", "⌀", "M", "М")) for t in extracted_labels)
    if is_scheme_decl and not has_mech_diams:
        await _log("cad_api.read", "completed", "Обнаружена 2D-схема (не 3D-деталь)")
        return CadApiPipelineResult(
            ok=False,
            refused=True,
            reason="Лист является 2D-схемой; построение 3D-тела неприменимо",
            sheet_kind="scheme",
            notes=notes,
        )
    await _log(
        "cad_api.read",
        "completed",
        f"Прочитано зон: {len(zone_texts)}, извлечено размерных обозначений: {len(extracted_labels)}",
        {"zones": len(zone_texts), "labels_count": len(extracted_labels)},
    )

    # Stage 2: Turn 1 CadBuilder script synthesis on full overview + high-res notes
    overview_b64 = _encode_pil_png(pil_full, 1600)
    synth_prompt = _SYNTHESIS_PROMPT.format(
        cheatsheet=_CAD_API_CHEATSHEET,
        zone_notes=merged_notes or "(выписка зон пуста — читай размеры напрямую с обзорного листа)",
    )
    await _log(
        "cad_api.synth", "started", "Синтез параметрического скрипта FreeCAD API (CadBuilder)"
    )
    turns = 1
    use_thinking = _cad_thinking_enabled()
    raw_reply = await _ask_vlm_free(
        synth_prompt,
        overview_b64,
        router=router,
        confidential=confidential,
        max_tokens=8192 if use_thinking else 6144,
        temperature=0.1,
        timeout_s=240.0,
        thinking=use_thinking,
    )
    code = extract_python_code(raw_reply)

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
                    zone_notes=(merged_notes[:3500] or "(выписка зон пуста)"),
                    code=code[:8000],
                    cheatsheet=_CAD_API_CHEATSHEET,
                )
                repair_temp = min(0.45, 0.15 + 0.15 * attempt)
                repaired_reply = await _ask_vlm_free(
                    repair_prompt,
                    overview_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=8192 if use_thinking else 6144,
                    temperature=repair_temp,
                    timeout_s=210.0,
                    thinking=use_thinking,
                )
                repaired_code = extract_python_code(repaired_reply)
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

    # Stage 4: Closed-loop visual orthographic self-audit (1 refinement turn)
    if enable_visual_audit and overlay_png and (deadline - time.monotonic()) < 110.0:
        notes.append(
            "визуальная сверка пропущена по бюджету времени — сохранена валидная 3D-сборка"
        )
    elif enable_visual_audit and overlay_png:
        try:
            turns += 1
            await _log(
                "cad_api.audit",
                "started",
                "Визуальная сверка проекций FreeCAD с исходным чертежом",
                {"bounds_mm": brep_summary["bounds_mm"], "coverage_share": coverage.get("share")},
            )
            audit_b64 = base64.b64encode(overlay_png).decode("ascii")
            cov_found = len(coverage.get("explained") or [])
            cov_miss = coverage.get("missing") or []
            # Flag any major missing Ø diameter exceeding the built radial envelope!
            from app.ai.cad_views.labels import parse_label

            def _compute_hard_discrepancies(
                b_sum: dict[str, Any],
                cov_dict: dict[str, Any],
                b_res: CadApiBuildResult,
                drop_list: list[str],
            ) -> list[str]:
                disc: list[str] = []
                cov_m = cov_dict.get("missing") or []
                b_max_d = max(b_sum.get("diameters_mm") or [0.0])
                b_max_b = max(b_sum.get("bounds_mm") or [0.0])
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
                    if lab.kind == "linear" and lab.value and b_max_b * 1.05 < lab.value <= 1500.0
                ]
                sheet_spans = [
                    lab.value
                    for t in extracted_labels
                    for lab in (parse_label(t),)
                    if lab.kind in ("linear", "diameter")
                    and lab.value
                    and 2.0 <= lab.value <= 2500.0
                ]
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
                if b_res.soft_warnings:
                    disc.append(
                        "- КРИТИЧНО (ПРЕДУПРЕЖДЕНИЕ САМОПРОВЕРКИ СКРИПТА): "
                        + "; ".join(b_res.soft_warnings[:3])
                    )
                oob_drops = [
                    d_msg
                    for d_msg in drop_list
                    if "past the end" in d_msg.lower()
                    or "past the turned outer radius" in d_msg.lower()
                ]
                if oob_drops:
                    disc.append(
                        "- КРИТИЧНО (ЭЛЕМЕНТЫ ВЫШЛИ ЗА ГАБАРИТ ТЕЛА): "
                        + "; ".join(oob_drops[:3])
                        + " — проверь наружные диаметры (фланец) и полную длину!"
                    )
                missing_callouts = [
                    t
                    for t in cov_m
                    if parse_label(t).kind in ("diameter", "thread") or "отв" in t.lower()
                ]
                if missing_callouts:
                    disc.append(
                        "- ВНИМАНИЕ (ПРОПУЩЕННЫЕ ДИАМЕТРЫ/РЕЗЬБЫ/ОТВЕРСТИЯ С ЧЕРТЕЖА): на 3D-теле не найдены "
                        + ", ".join(missing_callouts[:10])
                        + " — сверь с чертежом слева (поперечные отверстия cross_hole с цековкой "
                        "counterbore_diameter_mm / inner_counterbore_diameter_mm, внутренние проточки "
                        "bore/groove(internal=True), ступени вала, шлицы splines, зубья gear_teeth, "
                        "внутренний шпоночный паз internal_keyway) и добавь недостающие элементы!"
                    )
                return disc

            def _envelope_penalty(disc_list: list[str]) -> int:
                return sum(1 for d_line in disc_list if "КРИТИЧНО" in d_line)

            hard_discrepancies = _compute_hard_discrepancies(
                brep_summary, coverage, build_res, dropped_reasons
            )
            envelope_warning = "\n".join(hard_discrepancies)
            if hard_discrepancies:
                envelope_warning += (
                    "\n- ЗАПРЕЩЕНО отвечать VERIFIED: обнаружены расхождения выше! "
                    "ОБЯЗАТЕЛЬНО выдай ПОЛНЫЙ исправленный Python-скрипт в блоке ```python ... ```."
                )
            audit_prompt = _AUDIT_PROMPT.format(
                bounds=" × ".join(f"{v:g}" for v in brep_summary["bounds_mm"]) + " мм",
                volume=brep_summary["volume_mm3"],
                bodies=brep_summary["body_count"],
                bore="да" if brep_summary["has_bore"] else "нет",
                diameters=", ".join(f"Ø{d:g}" for d in brep_summary["diameters_mm"][:16]) or "нет",
                threads=", ".join(brep_summary["threads"][:8]) or "нет",
                cov_summary=f"{cov_found} из {cov_found + len(cov_miss)}",
                missing=", ".join(cov_miss[:16]) or "нет",
                envelope_warning=envelope_warning,
                code=code[:8000],
            )
            audit_needs_think = use_thinking and (
                bool(hard_discrepancies) or float(coverage.get("share") or 0.0) < 0.65
            )
            audit_reply = await _ask_vlm_free(
                audit_prompt,
                audit_b64,
                router=router,
                confidential=confidential,
                max_tokens=8192 if audit_needs_think else 6144,
                temperature=0.1,
                timeout_s=210.0,
                thinking=audit_needs_think,
            )
            if audit_reply.strip().upper().startswith("VERIFIED") and not hard_discrepancies:
                notes.append("визуальная сверка проекций FreeCAD: VERIFIED")
            else:
                rev_code = extract_python_code(audit_reply)
                if rev_code and rev_code != code and "cad." in rev_code:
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
                            old_score = (
                                -_envelope_penalty(hard_discrepancies),
                                -len(hard_discrepancies),
                                -len(build_res.soft_warnings),
                                round(float(coverage.get("share") or 0.0), 3),
                                -len(kernel_report.get("warnings") or []) - len(dropped_reasons),
                            )
                            new_score = (
                                -_envelope_penalty(rev_hard),
                                -len(rev_hard),
                                -len(rev_build.soft_warnings),
                                round(float(rev_cov.get("share") or 0.0), 3),
                                -len(rev_rep.get("warnings") or []) - len(rev_dropped),
                            )
                            if new_score >= old_score:
                                build_res = rev_build
                                candidate = rev_cand
                                artifacts = rev_art
                                kernel_report = rev_rep
                                coverage = rev_cov
                                code = rev_code
                                brep_summary = rev_sum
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
                                    f"уточнено после сверки проекций FreeCAD "
                                    f"(покрытие {old_score[2]:.0%}→{new_score[2]:.0%})"
                                )
                    except Exception as rev_exc:  # noqa: BLE001
                        logger.info("cad_api_audit_revision_rejected", error=str(rev_exc)[:180])
                        notes.append(
                            "ревизия аудита отклонена ядром — сохранена базовая валидная сборка"
                        )
        except Exception as audit_exc:  # noqa: BLE001
            logger.warning("cad_api_audit_failed", error=str(audit_exc)[:180])

    notes.extend(build_res.notes)
    notes.append(
        f"FreeCAD B-Rep: {' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм, "
        f"объём {brep_summary['volume_mm3']:g} мм³, тел: {brep_summary['body_count']}"
    )
    await _log(
        "cad_api.compile",
        "completed",
        f"CAD API (FreeCAD): тело построено ({' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм)",
        brep_summary,
    )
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
        turns=turns,
    )
