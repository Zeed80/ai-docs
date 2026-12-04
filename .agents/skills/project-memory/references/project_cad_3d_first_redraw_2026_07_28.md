---
name: project-cad-3d-first-redraw-2026-07-28
description: "Оцифровка «Перечертить по чертежу» переведена на 3D-first (спек → тело FreeCAD → проекции TechDraw → лист), ветка cad-3d-first-redraw, 13 коммитов"
metadata: 
  node_type: memory
  type: project
  originSessionId: 132948a1-80d8-4f05-b681-36ab4090d0ba
  modified: 2026-07-27T21:06:26.418Z
---

Режим «Оцифровка → DXF → Перечертить по чертежу» (метод `spec`) переделан с 2D-эмиттера на
3D-first. Ветка `cad-3d-first-redraw` (от main 9831e39), 13 коммитов, **не смержена**.

**Что теперь происходит:** спек → `feature_tree_from_spec` → `/compile` (FreeCAD) →
`build_sheet_from_solid` (новый `backend/app/ai/cad_ir/sheet_from_solid.py`) → `/drawing`
(виды, разрезы, штриховка) → `place_sheet_views` + `dimensions_from_kernel` + рамка/штамп →
CadIR. 2D-чертёжник (`draft_rotation_body`) и «пустой лист отказа» из тракта убраны; при
неудаче сборки — `_fail`, но **прочитанное сохраняется** в `params.spec` для правки и пересборки.

**Решения заказчика (важно при продолжении):** только 3D-first без 2D-фоллбэка; контракт
расширять сразу; неизвестные размеры не блокируют — строить приближённо с пометкой, модель
должна оставаться параметрической.

**ГОЧИ, найденные живьём (тестами не видны):**
- **Булевы операции OCC зависят от порядка.** На эталонном шпинделе три поперечных отверстия
  Ø14→Ø10→Ø9 дают невалидное тело, те же три в обратном порядке — валидное; каждое по
  отдельности строится. `removeSplitter` не спасает. Решение: `_cut_feature` в
  `infra/cad-kernel/server.py` откатывает неудавшийся вырез и пишет warning — деталь не теряется.
- Фаска отвергается OCC **двумя** способами: бросает StdFail_NotDone (120 мм) ИЛИ возвращает
  невалидную форму без исключения (60 мм). Ловить надо оба.
- `getVisibleEdges()` не отдавал индекс — размеры адресуют `Edge{n}`, поэтому простановка была
  невозможна. Добавлен `edge_index` в ответ `/drawing`.
- Диаметр на продольном разрезе меряется **между двумя образующими** → в
  `SheetDimensionRequest` добавлен `second_edge_index`.
- Метки размеров нельзя сопоставлять по позиции: ядро пропускает неудавшиеся размеры, метка
  съезжает на чужую поверхность.
- `verify_views_against_solid` сравнивал масштабированные виды с натуральными габаритами —
  падал на любом листе не 1:1; нужен `scale=`.
- Виды из `/drawing` приходят **уже умноженными** на scale, поэтому масштаб выбирается ДО вызова.

**Ключевые файлы:** `backend/app/ai/cad_ir/sheet_from_solid.py` (построитель листа),
`backend/app/ai/cad_recognize/spec_assumptions.py` (правила достройки: ГОСТ 10948/23360/8724),
`backend/app/ai/cad_recognize/spec_followup.py` (адресные довопросы к VLM),
`infra/cad-kernel/server.py` (kind `groove`/`keyway`, `_resolve_edge`, `_cut_feature`).

**Проверки:** `backend/scripts/cad_kernel_smoke.py` — 14/14 на живом ядре;
`backend/scripts/eval_sheet_from_solid.py` — 9/9 на `tests/fixtures/detal_126_reference_spec_v2.json`.
Оба гонять внутри `infra-backend-1`. Живой прогон detal_126.png: лист A3 1:2.5, 4 вида, 14 размеров.

**Не сделано осознанно:** ветка `text_spec` («по описанию») по-прежнему на 2D-чертёжнике
(слот `cad_spec_draft` помечен `used_for: text_description_only`); ревизии спека отдельной
таблицей не заводились; GD&T переносится текстом.

Связано: [[project-cad-kernel-freecad-11-2026-07-26]], [[project-cad-3d-first-2026-07-25]],
[[project-digitize-accuracy-contract-2026-07-20]].
