---
name: project_cad_editor2_sketcher_phase4_2026_08_12
description: Ф4 нового CAD-редактора — настоящий эскиз-редактор (Sketcher) закрыт и живьём проверен
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-12T18:13:52.454Z
---

Фаза 4 плана `/root/.claude/plans/starry-mapping-hippo.md` (полностью новый CAD-редактор, замена
Cad3dPanel+CadEditorShell) закрыта. Commit `188c3d6` на `main`. Задача пользователя была
«Продолжай в Фазу 4» — настоящий constraint-based 2D sketch editor, не просто числовые формы.

**Что сделано**: `backend/app/api/cad_sketch.py` (3 stateless эндпоинта /solve /evaluate
/export-profile, без generation_id/БД, in-memory blank CadIR через существующий
`constraints.py`); `backend/app/ai/cad_ir/sketch_export.py`
(`cad_ir_profile_to_sketch_segments` — обход графа Segment/Arc-сущностей в замкнутый контур);
фронтенд `SketchCanvas.tsx`/`SketchToolbar.tsx`/`useSketchSolver.ts` (клик-рисование line/rect/
circle, chain-mode auto-close, live DOF через debounce); `sketch-geometry.ts` вынесен из
`ConstraintsPanel.tsx` для переиспользования.

**Два реальных бага, оба пойманы ТОЛЬКО живым прогоном, не юнит-тестами**:
1. `mutFetch` (lib/auth.ts) не ставит `Content-Type` сам — все 3 вызова 422-лись.
2. Кернел (`_sketch_point`) требует `[x,y]` СПИСКИ, не `{x,y}` объекты — первая версия
   `sketch_export.py` эмитила объекты, юнит-тесты этого не поймали (проверяли только
   само-согласованность). Второй, более глубокий баг: `_sketch_wire`'s `start` ВСЕГДА жёстко
   `(0.0, 0.0)` во ВСЕХ точках вызова (`infra/cad-kernel/server.py` — база профиля И
   boss/pocket/sweep/loft-инструмент, без исключений) — контур в абсолютных координатах канваса
   не замыкается, если не ре-базирован в локальный (0,0). Фикс: `cad_ir_profile_to_sketch_segments`
   теперь вычитает координаты стартовой вершины обхода из КАЖДОЙ эмитируемой точки (`to` и
   `center`). Добавлены 2 regression-теста: `test_output_shape_matches_the_kernels_sketch_point_contract`
   и `test_profile_drawn_away_from_origin_is_rebased_to_local_zero`.

**Живая проверка**: L-образный (прямоугольник с вырезом) контур нарисован реальными кликами мыши
на `17530b18-86b1-4d7a-8370-962fe7238af0` (detal_126.png), экспортирован, отправлен как pocket
`profile:"sketch"`, ядро построило БЕЗ единого предупреждения — панель свойств показывает ИМЕННО
тот 6-сегментный контур.

**Известный старый лимит графа снова укусил (не новый, задокументирован ещё в Ф3)**: граф не умеет
удалять операции — сломанная (дважды, до и после фикса) попытка sketch-фичи ПЕРСИСТИЛАСЬ до сборки
(`persist_feature_tree_revision` вызывается ДО `_build_spec_solid`), застряла в истории навсегда.
Пришлось дважды вручную чистить граф через `docker exec` скрипт (`feature_tree_from_graph` →
фильтр по индексу → `persist_feature_tree_revision` с новой ревизией → `_build_spec_solid` для
проверки). Заодно почищены 2 старых тестовых fillet-артефакта из Ф3 (дубли с одним edge_key,
один намеренно проверял отказ на несвежем ключе) — они блокировали сборку независимо от Ф4.

**Следующий шаг**: Фаза 5 — финальная замена editor2→editor (перенос файлов, удаление старого
CadEditorShell.tsx/FeatureTreePanel.tsx/PropertiesPanel.tsx/AssumptionsStrip.tsx, коллапс маршрута),
последняя фаза плана. Полный регресс-прогон на 2-3 генерациях разной сложности.

См. также [[project_cad_editor2_ribbon_phases0_3_2026_08_12]] (Ф0-Ф3, если существует) и общий
roadmap-контекст в [[project_cad_universal_geometry_roadmap_2026_08_10]].
