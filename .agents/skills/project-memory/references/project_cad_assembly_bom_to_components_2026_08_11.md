---
name: project_cad_assembly_bom_to_components_2026_08_11
description: Фаза 4.2 Уровень A роадмапа — BOM-строки связываются с EngineeringAssemblyComponent.component_revision_id через уже существующий /projections-механизм
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T14:29:20.302Z
---

Роадмап [[project_cad_universal_geometry_roadmap_2026_08_10]], Фаза 4.2 Уровень A, коммит 58914d0 → main, backend пересобран/передеплоен 2026-08-11. Продолжение [[project_cad_assembly_bom_wired_2026_08_11]] (Ф4.1).

**Ключевая находка**: `EngineeringAssemblyComponent.component_revision_id` (FK на `engineering_revisions.id`) и связь Drawing↔EngineeringRevision УЖЕ существовали как отдельные независимые механизмы — `POST /revisions/{id}/projections` (entity_type="drawing") с 2026-05 сеттит `Drawing.engineering_revision_id` напрямую. Никакой новой связи изобретать не пришлось — новый эндпоинт `POST /assemblies/{id}/components/from-bom` просто СОЕДИНЯЕТ уже существующие точки: `DrawingAssemblyBOM.drawing_number` → ищет `Drawing` с таким же `drawing_number` (нормализация регистра/пробелов) И `engineering_revision_id IS NOT NULL` → копирует в `component_revision_id`.

**Fail-closed по всем трём осям неопределённости**: 0 совпадений → `no_match`, >1 совпадений → `ambiguous` (никогда не гадает какое), пустой `drawing_number` → `missing_drawing_number`. Все три остаются в `component_revision_id=None` + попадают в ответе в `unresolved[]` для человека.

**Идемпотентность через upsert, не replace**: в отличие от Ф4.1 (там `DELETE+INSERT` безопасен, т.к. BOM = чисто производные данные), здесь upsert по `instance_key=f"bom-{item_no}"` — обновляет только `designation/quantity/component_revision_id/metadata.bom`, НЕ трогает `transform/bounds/suppressed`, которые человек мог уже выставить руками в 3D-редакторе (Фаза 3). Повторный запуск после исправленной оцифровки детали не теряет ручную работу.

**assembly_as_graph не пришлось трогать вовсе** — подтверждён Ф4.4 плана: проектор дак-тайпит ORM-строки `EngineeringAssemblyComponent`, ему всё равно, кто их создал (человек через `POST /components` или новый reader).

**Ruff-урок закреплён повторно**: 2 из 14 "новых" находок при первом прогоне in-place diff оказались реально мои длинные строки (сигнатуры/summary), 12 — тоже мои (тестовые dict-литералы); ещё 1 — рост существующей длинной import-строки (398→418 символов) НЕ фиксил, задокументировал как приемлемый дрейф той же категории. Разница между "случайно совпавшая длина с чем-то pre-existing" и "реально новая строка" проверяется через `git diff --unified=0 | grep '^+[^+]' | awk length>100` — надёжнее, чем сверка по тексту ruff-сообщения.

Следующий шаг — Фаза 4.2 Уровень B (позиционирование компонентов, помечен в плане как исследовательский — баллон-координаты НЕ являются позицией детали) либо Фаза 4.3 (спайк решателя сопряжений FreeCAD).
