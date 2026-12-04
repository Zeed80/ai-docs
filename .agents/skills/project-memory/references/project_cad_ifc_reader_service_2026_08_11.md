---
name: project_cad_ifc_reader_service_2026_08_11
description: Фаза 5.1 роадмапа — офлайн-скрипт project_ifc_views.py стал сервисом (app/ai/ifc_reader.py) + новый читатель произвольного IFC в ConstructionModel
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T15:04:09.778Z
---

Роадмап [[project_cad_universal_geometry_roadmap_2026_08_10]], Фаза 5.1, коммит 3c8f34b → main, backend пересобран/передеплоен 2026-08-11. Продолжение [[project_cad_assembly_solver_spike_2026_08_11]] — первый шаг Фазы 5 (строения) после того как Фаза 4 (сборки) дошла до разумной паузы.

**Что сделано**: `scripts/project_ifc_views.py::project_ifc()` (реальный, рабочий hidden-line проектор через ifcopenshell) перенесён БУКВАЛЬНО в новый `app/ai/ifc_reader.py`, скрипт стал тонкой CLI-обёрткой (не дублирует логику). Добавлен НОВЫЙ `ifc_to_construction_model()` — читает ЛЮБОЙ внешний IFC-файл (не только свой) в уже существующую схему `ConstructionModel`, которую `construction_as_graph`/`POST .../construction-model-graph` уже потребляют БЕЗ ИЗМЕНЕНИЙ. Новый эндпоинт `POST /api/engineering/construction/ifc/parse` (multipart upload, БЕЗ записи в БД — чистый конвертер, «отдающий ConstructionModel» как и просил план) — вызывающий сам решает, отправлять ли результат как `payload.construction_model` при создании `EngineeringRevision`.

**Архитектурное решение (та же дисциплина, что и Ф4.1/4.2)**: НЕ стал делать Celery-таск (как буквально просил план) — перепроверил реальную архитектуру и увидел, что для IFC-адjacent CPU-работы (`compile_construction_ifc`) уже используется `anyio.to_thread.run_sync` внутри синхронного FastAPI-эндпоинта, а не очередь — детерминированный парсинг без LLM-вызовов не нуждается в retry/queue-семантике Celery. Последовал существующему прецеденту, а не букве плана.

**2 бага, оба найдены и исправлены через round-trip тест** (построил `ConstructionModel` → `compile_construction_ifc` → temp-файл → `ifc_to_construction_model` → сравнение):
1. **`ifcopenshell.util.element.get_container(..., ifc_class=...)` не резолвит элемент, агрегированный НАПРЯМУЮ под этажом через `IfcRelAggregates`/`Decomposes`** (только ходит по `ContainedInStructure`) — `IfcSpace` (пишется через `assign_object`, не `assign_container`) молча терялся с `no_storey`. Фикс — ручной fallback: если `get_container` вернул `None`, пройти цепочку `get_parent` вручную и проверить `is_a("IfcBuildingStorey")` на каждом шаге.
2. **Единицы измерения перепутаны**: `ifcopenshell.geom`-тесселяция ВСЕГДА в SI (метрах), НЕЗАВИСИМО от объявленной единицы проекта (у меня был mm → `unit_scale=0.001`); а `get_storey_elevation()` возвращает сырое значение В ЕДИНИЦАХ ПРОЕКТА, нуждается в `unit_scale`. Одна общая `to_mm()`-функция для обоих источников давала 1000-кратную ошибку на геометрии. Разделил на `geom_to_mm` (× 1000, без unit_scale) и `storey_elevation_to_mm` (× unit_scale × 1000). Оригинальный `project_ifc()` уже НЕЯВНО знал об этом (комментарий "Geometry output is SI by default"), просто раньше это не проверялось на geometry-производных box-координатах, только на elevation.

**Fail-closed границы (сознательно не гадается)**: неизвестные IFC-классы (IfcBeam/IfcRoof/…) просто вне охвата (не ошибка); элемент без резолвящегося этажа/host — исключается, попадает в `report["skipped"]`; если после фильтрации 0 этажей или 0 элементов — `model=None`, `report["blocked"]=True`; если `ConstructionModel.validate_hierarchy` всё равно отклоняет (повёрнутая стена, проём не corner-contains в axis-aligned боксе — честная реальность для многих настоящих зданий) — тоже `blocked`, не падение с 500.

Следующие кандидаты по плану — Фаза 5.2 (читатель 2D архитектурного чертежа → `ConstructionModel`, зеркалирует `spec_fragments.py`) или снова Фаза 4 (Уровень B — `/assembly/solve`, рецепт уже задокументирован в [[project_cad_assembly_solver_spike_2026_08_11]]).
