---
name: project_cad_editor2_ribbon_phases0_3_2026_08_12
description: "Полностью новый ленточный CAD-редактор (editor2), Фазы 0-3 закрыты и живьём проверены — Cad3dPanel удалён"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-12T17:21:56.374Z
---

План `/root/.claude/plans/starry-mapping-hippo.md` (переписан заново в этой сессии — старый 22-пунктный
роадмап полностью выполнен, см. [[project_cad_editor_b2_b3_bounds_click_2026_08_12]]). Пользователь
явно отверг «объединить два редактора» в пользу **полностью нового** — лента/меню/панели, full-screen,
и (раз уже используем FreeCAD) настоящий эскизный редактор (выбрано через AskUserQuestion).

**Фазы 0-3 закрыты за одну сессию** (временный маршрут `/cad/[id]/editor2`, промоушен в `/editor` — Фаза 5):
- Ф0: каркас `CadEditorShell2.tsx` (копия `CadEditorShell.tsx`) + `Ribbon.tsx` (4 вкладки-заглушки).
- Ф1: действия (пересобрать/принять/экспорт) переехали в ленту, `Viewport.tsx` вынесен.
- Ф2: **ключевое архитектурное решение** — новый эндпоинт `POST .../model-graph/features` +
  Celery `add_feature_to_graph` НЕ переиспользует `_rebuild_from_spec` (та всегда пересобирает
  candidate ЗАНОВО из spec через `feature_tree_from_spec`, что стёрло бы человеком добавленную фичу
  при следующей пересборке!) — вместо этого стартует от `feature_tree_from_graph(текущий_граф)`,
  добавляет один `Feature3D`, `persist_feature_tree_revision` + `_build_spec_solid` переиспользованы
  без изменений. Попутный баг: `provenance_origin` dict в `cad_emg_compat.py` (2 копии) не знал про
  `origin="human"` — новая фича показывалась как «Предположение» вместо «Инженер», починено.
- Ф3: fillet/chamfer/shell/thread добавлены (та же `AddedFeatureRequest`-валидация). **Клик-выбор ребра
  НЕ сделан** — `CadModelViewer` даёт только грани (per-face topology), не рёбра; нужен новый
  edge-topology сайдкар в ядре — честно отложено, НЕ выдано за готовое. Вместо клика — выпадающий
  список (`report.edges`, теперь прокинут в `kernel_report`, раньше терялся).
  **Два реальных бага найдены живой проверкой, не предусмотренных планом**:
  1. `verify_solid_against_spec`'s length/diameter/volume-checks считают «построенное = профиль +
     вырезы» — аддитивная фича (бобышка на торце) законно ломает это допущение, блокировала сборку.
     Новый `require_envelope_match=False` для add-feature (считается, репортится, не блокирует;
     topology/feature_complete по-прежнему блокируют).
  2. Celery-таск может быть `SUCCESS`, но его СОБСТВЕННЫЙ payload — `{error, built: false}`
     (осознанный паттерн `cad_trace.py` — не бросает исключение, чтобы остаться в журнале). ОБА
     редактора (`CadEditorShell.tsx` и `CadEditorShell2.tsx`) проверяли только `task.status`, молча
     показывая устаревшие данные как успех — исправлено в обоих (`task.result.error`).
  `Cad3dPanel.tsx` удалён (931 строка) + старый эндпоинт + его тесты + e2e-спек (условие удаления по
  плану достигнуто: паритет по добавлению фич + больше).

**Живая проверка** (та же тестовая генерация detal_126.png весь сеанс): boss→pocket→resin→thread
добавлены ПОСЛЕДОВАТЕЛЬНО, каждая пережила следующую (граф-first подход подтверждён, не как в
`Cad3dPanel`); скругление с несвежим `edge_key` корректно ОТКАЗАЛО с понятной ошибкой вместо тихого
устаревшего успеха (фикс #2 подтверждён на реальном отказе, не только в теории); классический
`/cad/[id]` без Cad3dPanel рендерится штатно.

**Осталось**: Ф4 (настоящий Sketcher — самая рискованная фаза, `backend/app/api/cad_sketch.py` +
`sketch_export.py` + `SketchCanvas.tsx`), Ф5 (промоушен editor2→editor, удаление старых компонентов).

Commits: `91b96ac`(Ф0), `ae2804b`(Ф1), `11c6600`(Ф2), `290c061`(Ф3). Всё задеплоено на ptsai.ru.
