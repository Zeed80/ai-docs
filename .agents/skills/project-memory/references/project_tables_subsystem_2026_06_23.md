---
name: project_tables_subsystem_2026_06_23
description: "Единая Excel-подобная подсистема таблиц (грид/правка/листы/формулы/vector-graph-sql/макросы) — все 6 фаз готовы+тесты"
metadata: 
  node_type: memory
  type: project
  originSessionId: 662fef31-099b-446d-857b-6cd729f13c89
---

Большая фича «полноценная работа с таблицами» (план `/root/.claude/plans/quizzical-floating-pine.md`, ветка main). Решения пользователя: запись в БД через approval + черновые листы; полный движок формул; расширить каталог + guarded SQL; макросы = рецепты + Python-скрипты.

**Готово и протестировано (фазы 1-4):**
- **Фаза 1** — единый `frontend/components/grid/` (DataGrid.tsx, EditableCell.tsx, format.ts, ActionCell.tsx, useGridPrefs.ts, types.ts). TanStack + dnd-kit resize/reorder/sort/edit. `CanvasTable` → тонкая обёртка над DataGrid (поведение не менялось).
- **Фаза 2** — редактирование spec-таблиц с записью через approval. В `table_spec.py`: `WRITEBACK` реестр (invoices/suppliers/warehouse), `apply_cell_writeback`, `execute_spec` отдаёт скрытый `__pk` + флаг `editable` в колонках. Endpoint `POST /api/workspace/agent/spec-table/cell-edit` → `DraftAction` + `Approval(table_apply_diff)`, исполнение в `approvals._execute_approved_action`. Capability `workspace.spec_table_cell_edit` (gate-action, в policy_engine RISKY). Фронт: CanvasTable шлёт правку editable-ячеек.
- **Фаза 3** — черновые листы. Модель `WorkspaceSheet` (миграция `20260623_0001`, guarded), `backend/app/api/sheets.py` (create/get/list/patch_cells/add_row/add_column/set_formula/delete/from_spec), capability `sheets`, блок-тип `sheet`, `frontend/components/canvas/canvas-sheet.tsx`.
- **Фаза 4 (бэкенд+функционально)** — движок формул `backend/app/domain/formula_engine.py` (AST-whitelisted, ленивое разрешение зависимостей + cycle-detection; SUM/AVG/MIN/MAX/COUNT/ROUND/ABS/IF/AND/OR/NOT, ссылки A1/A1:A10/по ключу столбца). Вычисляемые столбцы + per-cell формулы. Считается на сервере, фронт показывает computed, правит сырую формулу (`getEditValue`/`editValue`). **НЕ сделано:** HyperFormula для мгновенного клиентского пересчёта (сейчас round-trip на сервер).

Тесты: `test_sheets.py`, `test_formula_engine.py`, +4 в `test_spec_tables.py`. 69 связанных тестов зелёные.

**Фаза 5 (готово+тесты)** — виртуальные источники в `table_spec.py`: `vector_search` (Qdrant, `embed_text` confidential→local + `search_similar`) и `graph_query` (KnowledgeNode/Edge, neighbourhood вокруг центра по title/canonical). `VIRTUAL_SOURCES`/`_VIRTUAL_PROVIDERS`/`_finalize_virtual` (проекция/сортировка/limit в Python). Guarded SQL поднят: `workspace.sql_table` → `/api/workspace/agent/generated/sql-table` добавлен в `_DISPATCH` + манифест. Тесты `test_virtual_sources.py`, `test_guarded_sql.py`.

**Фаза 6 (готово+тесты)** — табличные макросы работают через существующий `recipes.py`: gate-карта исключает `spec_table_cell_edit`, цепочки `spec_table`/`spec_table_patch`/`sheets.*`/`sql_table`/`analytics.table_export_excel` записываются, sheet_id → data-flow `{{step.0.sheet_id}}`. Python-скрипты: расширил `_SYSTEM_PROMPT` в `capability_builder.py` табличным API (httpx уже разрешён, скрипты ходят на `localhost:8000/api/...`). Тесты в `test_recipes_unit.py`.

Итог: 86 связанных тестов зелёные.

**Excel-режим (2026-06-23, доп.):** `DataGrid` проп `spreadsheetMode` — буквы столбцов (A,B,C, `colLetter()`, совпадает с движком формул) + левый sticky-гаттер номеров строк + угол. Включён в `canvas-sheet.tsx` И `canvas-table.tsx`. Буква = адрес ячейки, header = имя столбца.

**Доп. (2026-06-23): переименование/шаблоны/обучение агента.**
- Переименование столбца: двойной клик по заголовку (DataGrid `onRenameColumn`/SortableHeader) → `sheets.rename_column` (меняет header, key-адрес неизменен). ВАЖНО: in-place мутация JSON-dict в sheets.py не трекается SQLAlchemy + `refresh` откатывает → везде делать `[dict(c) for c in ...]` (починил rename_column и set_formula).
- Шаблоны листов: `backend/app/domain/sheet_templates.py` (estimate/price_comparison/budget/payment_schedule, с формулами) + `sheets.from_template`/`sheets.templates`. Резолв по key или синониму.
- Обучение агента: `aiagent/prompts/role-data-analyst.md` — playbook (spec_table+vector/graph / sql_table / sheets+формулы+шаблоны / cell_edit / capability_propose для скриптов). `sheets` добавлен в `_CORE_CAPABILITIES` (agent_loop.py, доступен всем ролям, безопасен). `agent_control` добавлен в allowlist data_analyst (gateway.yml).
- `sheets.delete` → gate_actions (classify_capability_action_risk('delete')==high; контракт-чекер требует gate). Пред-существующий красный контракт-тест `vault` НЕ мой (фейлит и на чистом дереве).

**Деплой (2026-06-23):** пересобрано `make prod-build`, миграция применилась, маршруты живые. **Баг, пойманный живым тестом:** миграция создала `created_at/updated_at` без `server_default=now()` (модель использует server_default из TimestampMixin; в тестах create_all строит из модели и баг не виден). Исправлено: добавил `server_default=sa.text("now()")` в миграцию + `ALTER TABLE workspace_sheets ALTER COLUMN ... SET DEFAULT now()` на проде. Урок: ручные миграции таблиц с TimestampMixin ОБЯЗАНЫ дублировать server_default. Фронт-правки в бандле есть (проверено grep по `.next`), PWA sw.js — network-first HTML + хэш-статика (не кэширует устаревшее).

**Важно:** пре-существующий флейки-тест `test_agent_workspace_realistic.py::test_agent_table_search_by_number` падает и на чистом main (порог pg_trgm), НЕ моя регрессия. См. [[project_spec_tables]], [[project_agent_refactor_2026_06_19]].
