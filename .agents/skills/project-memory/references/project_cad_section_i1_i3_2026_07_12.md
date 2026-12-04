---
name: project-cad-section-i1-i3-2026-07-12
description: "Самодостаточный раздел /cad (I1-I3 плана DXF CAD) построен, задеплоен и проверен живьём — standalone-редактор, импорт DXF, декомпозиция монолита, командная строка/статус-бар/multi-select"
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнены I1-I3 из DXF_CAD_DEVELOPMENT_PLAN.md (коммиты a78866e, 6a53dd5, 3bf0e16; 2026-07-12), всё задеплоено на прод и проверено Playwright-смоуками под claude@test.com.

**I1 — раздел /cad**: `frontend/app/cad/page.tsx` (список чертежей: оцифровки/ручные листы/импорт, поиск, статусы, миниатюры, «Новый лист», «Импорт DXF»), `frontend/app/cad/[id]/page.tsx` (standalone-редактор, поллинг статуса «в работе»). Новый endpoint `POST /api/image-gen/import-dxf` + адаптер `backend/app/ai/cad_ir/adapters/from_dxf.py` — точная инверсия dxf_render (слои↔line_class, $INSUNITS, y-flip, углы дуг [-ea,-sa], INSERT через virtual_entities, SourceInfo.kind="import"). Студия/очередь/push-уведомление ведут в /cad/{id}; GenerationDetail показывает ссылку вместо встроенного редактора.

**I2 — декомпозиция**: монолит VectorWorkspace (2452 строки) удалён; `frontend/components/cad/`: geometry.ts (snap/пересечения/касательные/parseCoordinate/selectByRect), EntityShape, CommandLine, StatusBar, ReviewPanel (свои фильтр/страницы), ValidationPanel (свои параметры/ограничения), Cad3dPanel (ВСЁ состояние feature-tree/3D своё, инвалидация через revision prop), ядро CadWorkspace (canvas, инструменты, selection, единый apply(IrPatchOp[])).

**I3 — AutoCAD-UX**: командная строка снизу канваса — алиасы RU/EN (line/линия/l...), undo/redo/delete/confirm/fit, координаты `100,50`/`@50,0`/`@50<45` (мм при известном масштабе), history (стрелки), pending-prompt механизм заменил ВСЕ window.prompt (размер/фаска/копия/текст: requestValue→Promise, Enter/Esc). Статус-бар: координаты в мм, OSNAP (вкл/выкл снапов), жёсткий ORTHO. Multi-select: Shift+клик, window (слева-направо, синяя)/crossing (справа-налево, зелёная пунктир) рамка, групповые confirm/delete/line_class, пакетное перемещение стрелками. Живой тест: line+координаты+undo через командную строку на проде — OK.

**Остаток I-раздела**: контекстное меню, автодополнение команд, GRID (I3 sub); I4 (lock/freeze/lineweight слоёв, печать PDF) и I5 (переименование/метаданные) не начаты. Следующее по очередности плана: B2+B6 (семантика чертежа + review UX).

**How to apply**: смоук-скрипты в scratchpad сессии (login-паттерн Authentik: uidField→Enter→password→Enter); деплой = build+up frontend/backend из infra/ с prod-оверлеем. [[project-vectorize-topology-b0b1b3-2026-07-12]]
