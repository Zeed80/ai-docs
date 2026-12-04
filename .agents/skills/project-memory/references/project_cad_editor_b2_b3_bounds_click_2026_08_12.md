---
name: project_cad_editor_b2_b3_bounds_click_2026_08_12
description: B2/B3 (клик по 3D-модели ↔ подсветка assumed-геометрии) реализованы БЕЗ новой работы в ядре — changed_bounds_mm уже существовал
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-12T15:07:17.137Z
---

Новый full-screen EMG-редактор (`/cad/<id>/editor`, [[project_cad_universal_geometry_roadmap_2026_08_10]]) получил
B2 (клик по геометрии на модели → выбор операции в дереве) и B3 (визуальная рамка assumed-геометрии на модели).

**Изначально предположил (ошибочно), что нужна новая работа в ядре** — провенанс "грань → операция" через
OCC `BRepAlgoAPI.Generated/Modified`, протащенный через `_build_shape` по ~15 видам операций. Пользователь
согласился на этот путь ("Строить provenance в ядре"). Перед началом проверил код `infra/cad-kernel/server.py`
внимательнее и нашёл, что **это уже есть**: `_operation_localization()` (существовала до этой сессии) уже
считает точный axis-aligned bounding box B-Rep-дельты каждой операции (`before.cut(after)`/`after.cut(before)`)
и кладёт его в `operation_audit[i]["changed_bounds_mm"]` → `_feature_results()` → `report.json["feature_results"]`
→ `SolidVerification.checks["feature_results"]` → `solid_3d.verification.feature_results` (уже доезжает до
фронтенда, ничего нового на бэкенде добавлять не пришлось). `feature_index` там — та же позиция в
`candidate.features`, что `cad_emg_compat.py` использует для `operation:{index}` id узла графа — готовая
привязка 1:1, без каких-либо изменений бэкенда.

Реализация полностью на фронтенде:
- `lib/emg-tree.ts`: `operationBoundsFromFeatureResults()` — чистая репроекция уже существующих данных.
- `components/studio/CadModelViewer.tsx`: `THREE.Box3Helper` по каждой flagged/selected операции (янтарь/голубой),
  переведённый в те же centered-координаты сцены, что и STL/topology.json (та же `-center`, которую вьюер уже
  вычисляет). Клик — raycast в существующую per-face/merged-mesh цель → hit-point → containment-тест против
  bounds-боксов (наименьший объём побеждает при перекрытии) → `onOperationClick(id | null)`.
- `components/cad/editor/CadEditorShell.tsx`: пробрасывает bounds/flagged/selected/onOperationClick.

**Живая проверка (Playwright, тот же shaft `detal_126.png`):** выбор "Отверстие" в дереве — голубая рамка легла
ровно на нужное отверстие (Ø14, совпало с панелью свойств); клик прямо по канавке на модели — дерево само
переключилось на "Канавка", рамка легла на неё. 0 ошибок консоли.

**Урок:** прежде чем говорить пользователю "для этого нужна новая инженерная работа" и предлагать выбор — стоит
дочитать код существующего аудита/verification-слоя до конца, не только topology/TopologyElement-граф
([[project_cad_topology_export_2026_08_10]] честно отметил ТОЛЬКО отсутствие face-графа, не отсутствие
bounds-аудита операций — это разные вещи, и я их спутал).

Commits: `c9005e5` (сам редактор + фикс origin="assumed" over-flagging), `fafbc88` (B2/B3 bounds).
