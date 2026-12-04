---
name: project_cad_topology_export_2026_08_11
description: "Фаза 3.1 (content-stable face/edge topology export) закрыта — kernel-фундамент для будущего 3D-редактора; glTF недоступен в headless FreeCAD, JSON-сайдкар вместо него"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T03:58:53.006Z
---

Продолжение [[project_cad_patterns_draft_rib_2026_08_11]]. Фаза 3.1 роадмапа [[project_cad_universal_geometry_roadmap_2026_08_10]] закрыта 2026-08-11, коммит 3f9c1ff → main, только `cad-kernel` пересобран/передеплоен (backend/celery не тронуты — чистый kernel-only коммит).

**Открытие**: kernel УЖЕ решил проблему контент-стабильной адресации — но только для РЁБЕР (`_edge_key`, используется для fillet/chamfer resolution с 2026-07). Для ГРАНЕЙ такого не было. Добавил `_face_key` (то же: surface type + area + bbox + отсортированные вершины → sha256), `_face_descriptors`, `_topology_mesh` (per-face tessellation, каждая грань со своим face_key).

**ГОЧА (важно для будущей работы)**: glTF НЕДОСТУПЕН в этом headless FreeCAD-образе — `Mesh.export` кидает "Cannot determine the mesh format" на `.glb`/`.gltf`, `ImportGui` требует GUI которого нет в консольном контейнере. План предполагал нативную поддержку — её нет. Вместо ручного бинарного glTF-writer (гораздо больше риска) сделал plain JSON-сайдкар (`topology.json` в zip) — именно тот fallback, который план сам называл (просто план ошибался, что glTF дешевле).

**Live-верифицировано** (эфемерная копия, НЕ прод): face_key СТАБИЛЕН между независимыми рекомпиляциями ОДНОГО кандидата (ключевое свойство); РАЗНЫЙ кандидат (+ доп. отверстие) даёт больше граней, но НЕТРОНУТАЯ геометрия (напр. нижняя грань) сохраняет ТЕ ЖЕ ключи — хэш действительно по контенту, не по позиции в списке.

**Осознанно НЕ сделано** (scope note в коммите): узлы `TopologyElement` в EMG-графе + `maps_to_topology` рёбра к породившей Feature — НЕ созданы. Точная атрибуция "какая грань от какой операции" требует face-level tracking в `operation_audit` (сейчас только агрегатные bounds на операцию) — реальная будущая работа, не выдумана здесь.

**Дальше — другой род работы**: 3.2 (интерактивный редактор) и 3.3 (GraphPatch-контракт) — это ФРОНТЕНД (`CadModelViewer.tsx`, raycasting, React) впервые за всю сессию, отличается от backend/kernel-паттерна, которым была вся Фаза 1-3.1. Хорошая точка для отчёта пользователю перед продолжением.

**Итог сессии на этот момент**: Фаза 1 (native EMG graph) полностью закрыта + live-verified; Фаза 2 (ядро) 5/7 закрыто (2.6/2.7 осознанно отложены); Фаза 3.1 (kernel topology foundation) закрыта. 7 реальных багов найдено и починено по пути живой верификацией. Commits 4592eb1…3f9c1ff, все на main, весь стек здоров.
