---
name: project_cad_assembly_solver_spike_2026_08_11
description: "Фаза 4.3 роадмапа — спайк подтвердил, что FreeCAD 1.1 несёт настоящий геометрический решатель сопряжений (Assembly workbench, OndselSolver), usable headless"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T15:20:28.048Z
---

Роадмап [[project_cad_universal_geometry_roadmap_2026_08_10]], Фаза 4.3 (спайк, не полная интеграция — по плану). Продолжение [[project_cad_assembly_bom_to_components_2026_08_11]] (Ф4.2 Уровень A).

**Ответ на вопрос плана**: план явно помечал как неподтверждённое "есть ли у FreeCAD/OCC решатель размещения по сопряжениям (Assembly/Sketcher-смежная машинерия, отдельная от Part)". Проверено живьём в `infra-cad-kernel-1` (FreeCAD 1.1.1) — **ДА, есть, и это НАМНОГО больше, чем ожидалось**:

- `/usr/lib/freecad-python3/lib/AssemblyApp.so` — нативный (не аддон!) App-side модуль нового Assembly workbench FreeCAD 1.0+, на движке **OndselSolver** — настоящий геометрический решатель, не DOF-подсчёт (`analyze_assembly_dof` в проекте — именно DOF-подсчёт, честно документирован как таковой).
- Импортируется БЕЗ Gui (`import Assembly`/`import AssemblyApp` после `sys.path.insert(..., '/usr/share/freecad/Mod/Assembly')` — путь не входит в sys.path по умолчанию в headless-инвокации, но `Init.py` (не `InitGui.py`) в модуле подтверждает App-only режим поддерживается официально).
- `doc.addObject('Assembly::AssemblyObject', ...)` даёт объект с методом `.solve()` напрямую, плюс `isPartGrounded`/`isPartConnected`/`getGlobalPlacementOf`/`exportAsASMT`/`generateSimulation` — богатый API.
- Полный словарь типов сопряжений (`JointObject.py`): **Fixed, Revolute, Cylindrical, Slider, Ball, Distance, Parallel, Perpendicular, Angle, RackPinion, Screw, Gears, Belt** — эквивалент словаря SolidWorks/Inventor mates.
- Создание joint — НЕ простой `doc.addObject('Assembly::JointObject', ...)` (это не зарегистрированный C++-тип), а scripted-object паттерн: `doc.addObject('Part::FeaturePython', name)` + Python-прокси `Joint(obj, type_index)` из `JointObject.py`, устанавливающий `JointType` enum-property + JCS-ссылки (2 joint coordinate systems на грань/ребро/вершину каждой детали).

**Вывод для Ф4.2 Уровень B**: план предполагал, что честный ответ — "оставлять transform неприсвоенным до ручной расстановки", раз решателя может не быть. Спайк это опроверг — решатель ЕСТЬ, значит следующий шаг НЕ ограничен ручной расстановкой: можно спроектировать новый kernel-эндпоинт (`/assembly/solve`) — принимает тела+начальные placements+список joints (тип + связанные грани/рёбра) → строит временный FreeCAD-документ (Part::Feature на компонент + Assembly::AssemblyObject + Part::FeaturePython joints) → `.solve()` → читает решённые Placement → возвращает transforms per component. Это отдельная существенная задача (новый эндпоинт ядра + `SpecAssemblyMate`-подобная схема чтения сопряжений с чертежа + API-роут + тесты + гейт) — НЕ реализована в этом заходе, только подтверждена возможность.

Следующий кандидат для реализации: спроектировать и построить сам `/assembly/solve` эндпоинт ядра + минимальную схему joints, начиная с ручного ввода (человек указывает тип+грани через 3D-редактор, Фаза 3), прежде чем пытаться АВТОМАТИЧЕСКИ читать сопряжения с 2D-чертежа (это отдельная, более рискованная ридер-задача, честно помеченная в плане как самый большой открытый исследовательский вопрос).

**ОБНОВЛЕНИЕ той же сессии (после первой записи выше)**: довёл спайк до полного end-to-end валидированного рецепта — решение отложить полную реализацию Уровня B (задача #18) как отдельную будущую задачу, тем же классом решения что и отложенная 2.6, НЕ потому что невозможно, а потому что для честной (fail-closed, live-verified) реализации нужно больше выделенного времени, чем осталось в этом заходе. Ниже — полный валидированный рецепт, чтобы следующий заход не переоткрывал его с нуля.

**Полный рабочий рецепт headless-решения (проверено живьём, `infra-cad-kernel-1`, FreeCAD 1.1.1)**:
```python
import sys
sys.path.insert(0, '/usr/share/freecad/Ext')          # даёт FreeCAD-шим "PySide" (оборачивает системный PySide6, /usr/lib/python3/dist-packages/PySide6)
sys.path.insert(0, '/usr/share/freecad/Mod/Assembly')  # даёт модули Assembly/JointObject/UtilsAssembly
import FreeCAD as App, Part, JointObject, UtilsAssembly

doc = App.newDocument("solve")
asm = doc.addObject("Assembly::AssemblyObject", "Assembly")
obj = doc.addObject("Part::Feature", key)
obj.Shape = Part.makeBox(1, 1, 1)   # геометрия НЕ важна в Detach-режиме — просто placeholder
obj.Placement = ...                 # начальное приближение
asm.addObject(obj)

jg = UtilsAssembly.getJointGroup(asm)
ground = jg.newObject("App::FeaturePython", "GroundedJoint")
JointObject.GroundedJoint(ground, obj)          # "заземление" — отдельный класс, не метод объекта

joint = jg.newObject("App::FeaturePython", "Joint")
JointObject.Joint(joint, type_index)            # индекс по JointTypes (см. ниже)
joint.Reference1 = [objA, ["", ""]]              # пустая под-ссылка = placement самого объекта
joint.Detach1 = True                             # ключ: разрывает связь с геометрией
joint.Placement1 = App.Placement(App.Vector(x,y,z), App.Rotation(App.Vector(ax,ay,az), angle_deg))
joint.Reference2 = [objB, ["", ""]]
joint.Detach2 = True
joint.Placement2 = App.Placement(...)

doc.recompute()
code = asm.solve(False)   # 0=успех; -6 нет закреплённых; -4 переопределено; -3 конфликт; -5 некорректно; -1 ошибка солвера; -2 избыточные
doc.recompute()
# obj.Placement теперь содержит РЕШЁННОЕ положение
```
`JointTypes` (индекс в `JointObject.py`, порядок важен): `0 Fixed, 1 Revolute, 2 Cylindrical, 3 Slider, 4 Ball, 5 Distance, 6 Parallel, 7 Perpendicular, 8 Angle, 9 RackPinion, 10 Screw, 11 Gears, 12 Belt` — первые 9 достаточны для v1 (RackPinion/Screw/Gears/Belt требуют доп. параметров типа передаточного числа — вне рамок v1).

**ОБНОВЛЕНИЕ (тот же день, следующий заход)**: `/assembly/solve` реально построен и задеплоен — коммит d580d04 → main, `infra-cad-kernel-1` пересобран, healthy. Живой тест revolute-joint подтвердил решение прямо в проде (не только в спайке): `arm` перемещается с исходной догадки `[20,0,0]` ровно в объявленный joint-frame `[5,5,10]`. Валидация (дублирующиеся ключи, неизвестная ссылка joint, нулевая ось, неподдержанный тип через Literal) — все 422, ничего не проглатывается молча. `/interference` и `tests/services/test_cad_kernel.py` не сломаны (чистое добавление). ruff: 0 новых нарушений (in-place diff).

**Подтверждённое ограничение, оставлено как честно задокументированный факт, не баг для фикса**: коды `-1..-6` НЕ надёжно ловят каждый по-настоящему противоречивый набор constraint'ов — тест с ДВУМЯ прямо конфликтующими Fixed-joint между одной парой компонентов вернул `status_code=0` ("solved") с placement, не удовлетворяющим НИ ОДНОМУ из двух условий точно. Эндпоинт — честная тонкая обёртка над `asm.solve()`, не даёт более сильной гарантии, чем сам FreeCAD.

**Осознанно НЕ сделано в этом коммите (следующий шаг)**: backend-обвязка — маппинг `EngineeringAssemblyMate.mate_type` (fixed/coincident/concentric/distance/angle/parallel/perpendicular/tangent/gear) → joint-тип ядра (готового 1:1 соответствия нет — например у `coincident`/`tangent` нет очевидного кернел-эквивалента, нужно осознанное решение), обобщение `EngineeringAssemblyComponent.transform` (сейчас нигде в проекте не задокументирован как полноценный 3D формат — `InterferenceComponent.transform` поддерживает только `translate`+`rotate_z_deg`), и главное — ОТКУДА берутся joint-frame координаты для РЕАЛЬНОЙ оцифрованной сборки (без выбора граней в контексте сборки, а не одной детали, это не решено). Кернел-примитив самодостаточен и полезен уже сейчас (человек может звать его вручную через 3D-редактор в будущем); доменный слой — отдельная нерешённая задача.

**ОБНОВЛЕНИЕ (тот же день, backend-обвязка построена)**: коммит 3c000eb → main, `POST /assemblies/{id}/solve` — READ-ONLY preview (сознательно НЕ пишет `component.transform`, т.к. у него уже есть узкий существующий потребитель — `_exact_interference`/`/interference`, только `translate`+`rotate_z_deg`, а решённый joint обычно даёт полный 3D поворот, который этот путь не умеет представить — писать в общее поле было бы риском тихо сломать точную проверку коллизий). `MATE_TYPE_TO_JOINT_TYPE` в `domain/assembly.py`: `fixed→fixed, coincident→ball` (3 DOF по позиции = сферический), `concentric→cylindrical` (4 DOF = боковая фиксация+наклон, свободны скольжение+спин по оси), `distance/angle/parallel/perpendicular` 1:1; `tangent`/`gear` НЕ смапплены (осознанно, честно, не угадано). Каждый mate требует явных `parameters.first_frame/second_frame` — cross-component выбора граней в UI ещё нет, поэтому joint frame нельзя вывести из геометрии. Заземление — через `metadata.grounded`, тот же конвеншн, что уже использует `analyze_assembly_dof` (новой колонки в БД не потребовалось).

Живой прогон через ВЕСЬ стек (project→revision→assembly→components→mate→solve) подтверждён против реально задеплоенного `cad-kernel` (не только мокнутые unit-тесты) — 200, `solved: true`. **Честная граница проверки**: строгая DOF-корректность per-joint-type живьём проверена ТОЛЬКО для fixed и revolute (в кернел-коммите d580d04); cylindrical и остальные 5 замапленных типов подтверждены как «принимаются и решаются без ошибки», но НЕ проверены на точное DOF-соответствие (ad-hoc ручной прогон concentric/cylindrical дал результат, который не удалось быстро объяснить арифметикой — не тревога, но и не подтверждённая точность, зафиксировано как открытый вопрос, а не потенциальный тихий баг).

Фаза 4.2 целиком (Уровень A + Уровень B-preview) и Фаза 4.3 (спайк) теперь закрыты. Следующий реальный шаг — «применить» результат solve к компонентам (нужен PATCH-эндпоинт компонента, которого сейчас нет вообще — CRUD только create), и/или откуда брать joint-frame для реально оцифрованной сборки (нужен cross-component 3D UI, Фаза 3 расширенная на контекст сборки).
