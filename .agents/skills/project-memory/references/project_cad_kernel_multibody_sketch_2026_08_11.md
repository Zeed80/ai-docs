---
name: project_cad_kernel_multibody_sketch_2026_08_11
description: Фаза 2.1 (multi-body compile) и 2.2 (general line/arc sketch profile) ядра CAD закрыты и live-верифицированы
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T03:18:44.227Z
---

Продолжение [[project_emg_native_graph_phase1_2026_08_10]] — Фаза 2 роадмапа [[project_cad_universal_geometry_roadmap_2026_08_10]] (расширение словаря операций ядра). Обе задачи закрыты 2026-08-11, коммиты b2e3ada (2.1) и a800d24 (2.2) → main, backend+celery+cad-kernel пересобраны и передеплоены.

**2.1 — компиляция нескольких тел**: `_build_shape` в `infra/cad-kernel/server.py` раньше жёстко требовал ровно один base-feature на весь кандидат; `cad_solid.py::_rotation_feature_tree` читал все `parts[]`, но строил только `parts[0]`. Теперь `Feature3D.body_index`/kernel `Feature.body_index` (default 0, полная обратная совместимость), `_build_shape` группирует по body_index, каждое тело строится через извлечённый `_build_one_body` (тот же код, просто параметризован), N>1 тел кладутся без перекрытия (offset по Y, никогда не гадая реальное взаимное положение) и склеиваются в `Part.Compound` (как уже делает `compile_assembly`). `compile_candidate`'s STEP reopen теперь ждёт `len(shape.Solids)` вместо хардкода 1.

**2.2 — общий line/arc эскиз-профиль**: `SpecPrismaticProfile.shape` было `Literal["rectangle","circle"]`. Добавлен `shape="sketch"` + `SpecSketchSegment` (line: `to=[x,y]`; arc: `to`+`center`+`clockwise` — БЕЗ bulge, ридер даёт то, что реально видит). Все вершины — от implicit (0,0), той же centre-relative рамки что и у holes/slots (никакой отдельной corner-конвенции). Замыкание проверяется ПРЯМОЙ геометрией (обход + допуск 0.01мм), НЕ через `cad_ir/constraints.py`'s DOF-solver — он решает НЕДОопределённую систему, а тут все вершины уже абсолютные числа, решать нечего (сознательное отклонение от буквы плана, но не от духа). Kernel: `_sketch_extrude_base` строит `Part.Wire` из `Part.LineSegment`/3-точечных `Part.Arc` (midpoint — единственное вычисляемое значение), новый `footprint_axis_centred` флаг (отделён от `axis_centred`) — эскиз-база всё ещё "box-like" по Z (top_z=depth), но footprint-проверка использует radius-from-origin форму как у revolve/loft (т.к. координаты центро-относительные), радиус — консервативная bounding-окружность по угловым точкам bbox (корректно даже для несимметричных эскизов).

**Живая верификация** (эфемерная копия `cad-kernel` образа, порт 18092, НЕ прод-контейнер): оба этапа — L-shape/filleted-corner/sketch+hole точные объёмы (shoelace/аналитика совпали с OCC до rel_tol=0.01), duplicate body_index → 422, open loop → 422, hole вне footprint → 422 (не silent no-op). Паттерн эфемерного теста: `docker build -t cad-kernel-test -f cad-kernel/Dockerfile cad-kernel/`, `docker run --rm -d --network infra_app -p 18092:8092`, raw HTTP `/compile` POST — переиспользовать для будущих шагов Фазы 2 (2.3-2.7), не трогать `infra-cad-kernel-1` напрямую.

**ГОЧА для будущих шагов**: rectangular boss/pocket на sketch/axis_centred базе имеет тот же corner-anchored inline-баг что уже был у revolve/loft (не регрессия, но известный пробел — circle boss/pocket и hole уже правильно используют `footprint_axis_centred`). Ephemeral test-контейнеры для backend нужен `pip install pytest ruff` + `docker cp scripts/schemas/examples/test_vector_files` (образ prod без dev-зависимостей и без этих директорий смонтированных).

Следующие: 2.3 (некруглые boss/pocket + повёрнутый паз), 2.4 (sweep+loft), 2.5 (паттерны/draft/rib), 2.6 (перенос источника фич-дерева на EMG-граф), 2.7 (листовой металл).
