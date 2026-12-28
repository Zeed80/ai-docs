---
name: cad-editing
description: "Редактирование 2D-чертежей ЕСКД и 3D-моделей через cad_editor: работа с контекстом открытого редактора, деревом построения, операциями, ограничениями и откатом ревизий"
---
# Редактирование 2D и 3D в CAD-редакторе

Все правки через `cad_editor` сохраняют историю ревизий (ветка `:design` в 3D и ревизии `CAD IR` в 2D) и не стирают исходное распознавание.

## 1. Контекст открытого редактора
Если в подсказке оркестратора передан `[КОНТЕКСТ АКТИВНОГО CAD-РЕДАКТОРА]` (`generation_id`, `mode`, `selected_operation_id`, `selected_face_key`, `selected_edge_key`, `selected_entity_ids`), **сразу используй этот `generation_id` и выбранные ID** — не переспрашивай их у пользователя.

## 2. Порядок работы с 3D-моделью
1. Сначала прочитай дерево построения: `cad_editor(action="get_model_graph", generation_id=...)` (чтобы увидеть точные `operation_id` **актуальной** ревизии вида `operation:r{revision}:{index:04d}` и их текущие параметры; устаревшие узлы прошлых ревизий могут оставаться в графе — использование старого ID вызывает ошибку устаревшего графа).
2. Учитывай систему координат базовой детали:
   - для призматической заготовки (`extrude`) координаты лежат в `[0..width_mm] × [0..height_mm]` (центр пластины — `(width_mm/2, height_mm/2)`, не `(0, 0)`);
   - для тел вращения и лофта (`revolve`, `loft`) `(0, 0)` — центр оси вращения.
3. При необходимости посмотри историю: `cad_editor(action="get_design_history", generation_id=...)`.
4. Выполни нужное действие:
   - Добавить элемент: `add_feature` с `feature: {kind, ...}` (например `hole`, `boss`, `pocket`, `fillet`, `chamfer`, `shell`, `groove`, `keyway`, `thread`).
   - Изменить параметры существующей операции: `update_feature` с `operation_id` и `params`. Для моделей `cad_native` / `cad_agent` шаги скрипта с маркерами `STEP("имя")` представлены узлами `brep_step` — правка их `params.code` через `update_feature` или удаление через `delete_feature` запускает инкрементальную пересборку через `cad-freecad-runner`.
   - Размножить операцию массивом: `pattern_feature` с `operation_id` и `pattern`.
   - Удалить операцию: `delete_feature` с `operation_id`.
   - Откатить ошибку: `restore_revision` с `target_revision`.
   - Создать деталь с нуля: `create_blank_part` (`base_kind="extrude"|"revolve"`, габариты в мм, `title`).
   - Построить 3D-модель по уже импортированному векторному чертежу (DXF, DWG, векторный PDF / `CAD IR`): `build_3d_from_ir` (`generation_id`, опционально `method="cad_api"|"cad_native"|"cad_agent"`).
   - Запустить новую оцифровку скана/фото: `image_studio(action="generate", operation="vectorize", source_document_ids=[...], params={"vectorize_method": "auto"|"cad_agent"|"cad_api"|"cad_native"|"cad_agent_2d"|"flat_svg"})` (по умолчанию в `auto` и в 3D-режиме растр идёт на `cad_agent`; в 2D по умолчанию используется `flat_svg`, а для перечерчивания по ЕСКД можно явно выбрать `cad_agent_2d`).
5. Ответ write-операций содержит `rebuild_task_id`. Дождись завершения пересборки через `cad_editor(action="get_task_status", task_id=...)` (до статуса `SUCCESS` или `FAILURE`), и только потом сообщай пользователю результат и ссылку `/cad/<generation_id>/editor`.

## 3. Порядок работы с 2D-чертежом (CAD IR)
1. Для новой 2D-оцифровки доступны два подрежима: `flat_svg` («Копия листа», по умолчанию в UI до калибровки независимого 2D-арбитра R1.4/R5) для быстрого контурного переноса и `cad_agent_2d` («Перечертить по ЕСКД (агент)», явный выбор) с ассоциативными размерами `DimensionEntity.refs` и детерминированным 2D-арбитром.
2. Прочитай текущие примитивы и слои: `cad_editor(action="get_ir", generation_id=...)`.
3. Примени детерминированные патчи: `cad_editor(action="patch_ir", generation_id=..., ops=[...])` (`add`, `update`, `delete`, `move`, `copy`, `confirm`, `set_scale`, `set_sheet_format`, `resolve_region`); при правке геометрии ассоциативные размеры с `refs` пересчитывают точки привязки автоматически.
4. При наличии ограничений можно проверить их (`evaluate_constraints`) или решить (`solve_constraints`).
5. Для отката 2D-правки используй `revert_ir(generation_id=..., revision=...)`.

## 4. Безопасность и честность
- Не утверждай, что модель пересобралась успешно, пока `get_task_status` не вернул `SUCCESS` без `result.error`.
- Не принимай чертёж без подтверждения владельца (`image_studio.accept_vectorize` остаётся закрытым гейтом).
