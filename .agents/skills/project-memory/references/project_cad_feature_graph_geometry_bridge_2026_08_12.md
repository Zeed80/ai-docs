---
name: project_cad_feature_graph_geometry_bridge_2026_08_12
description: "Ф2.6b — правка описательного Feature-графа теперь реально доходит до геометрии через зеркало в compatibility spec, не только UI/провенанс"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-12T04:19:31.044Z
---

Продолжение [[project_cad_phase26_already_done_2026_08_11]]. Пользователь процитировал мою же оговорку
(«первый [Feature-граф] не влияет на компиляцию, только на UI/провенанс... отдельная, более глубокая задача»)
и попросил её закрыть. Коммит `4e8c7a7` → main.

**Диагностика перед фиксом**: в кодовой базе ДВА параллельных 3D-редактора для одной и той же генерации —
`Cad3dPanel.tsx`/`CadWorkspace.tsx` (старый Ф10, работает над 2D-IR ranked-гипотезами, `compileFeatureTreeCandidate`,
СОВСЕМ не касается EMG) и `EngineeringModelGraphPanel.tsx` (`/cad/[id]` вкладка «model_graph» — реальный
EMG-редактор с human GraphPatch). Именно второй — то место, где живёт «правка графа напрямую».

**Находка-причина**: у чекбокса «пересобрать» в `EngineeringModelGraphPanel.tsx` УЖЕ был жёсткий гейт
`assertion.subject_id === "product:legacy-spec"` — то есть UI сам знал об ограничении и прятал пересборку для
Feature-узлов. Причина в бэкенде: `_apply_compat_spec_update` (`image_generation.py`) зеркалило правку в
`spec_corrected` ТОЛЬКО для assertions с subject `product:legacy-spec`.

**Фикс**: `cad_emg_compat.feature_spec_path(feature_id)` — декодирует стабильный id фичи
(`assign_stable_feature_ids`'ин формат `f"{body_index}:{list_name}:{index}"`) обратно в dotted JSON-путь
спеки (`"0:chamfers:0"` → `"main_view.chamfers[0]"`). Это не догадка о чертеже, а инверсия СВОЕГО ЖЕ
формата. `_apply_compat_spec_update` теперь зеркалит `feature.param.<name>`/`feature.location` через эту
функцию на тот же spec-leaf, и дальше срабатывает УЖЕ существующий, ничем не изменённый rebuild
(`feature_tree_from_spec` → EMG-граф) — специально НЕ копирование значения напрямую в `operation.param.*`,
потому что часть kernel-параметров ВЫЧИСЛЯЕМЫЕ (например `bolt_circle_diameter_mm`+`start_angle_deg` →
`center_x_mm`/`center_y_mm` через тригонометрию в `cad_solid._cut_features`) — прямое копирование значения
было бы неверным именно в этих случаях, а пересчёт через spec — универсально верен.

**Осознанно НЕ сделано** (задокументировано в коммите, не потеряно): edge `BuildOperation --realizes--> Feature`
для чистой обозримости/провенанса (сегодня по графу нельзя визуально проследить «эта операция была
скомпилирована из этой фичи») — требует протащить исходный `feature_id` через ~15 builder-функций
`cad_solid.py` (grooves/keyways/cross_holes/axial_holes/circular_hole_patterns/edge features/base sections),
механическая, но объёмная работа, отдельная от того, что реально просил пользователь (чтобы правка ДЕЙСТВОВАЛА
на геометрию — это уже работает).

**ГОЧА**: JSX-комментарий `{/* feature.param.*/feature.location ... */}`  — `*/`  внутри текста комментария
преждевременно ЗАКРЫВАЕТ `{/* ... */}`, ловится только `tsc --noEmit`, не эффект ни в рантайме (в dev просто
сломанный JSX), ни в ESLint напрямую (ошибка вида TS1005/TS1381). Никогда не писать `.*/` или любую
последовательность с `*/`  внутри JSX-комментария.

**ГОЧА 2**: PostToolUse-хук в этой среде — форматтер (Prettier), запускается на КАЖДЫЙ Edit файла и
переформатирует ВЕСЬ файл под текущий `.prettierrc`, не только тронутый регион. Если исходный файл уже был
не отформатирован (легко проверить `npx prettier --check <file>` на HEAD-версии) — это ожидаемо раздувает
диф (в этот раз 10 строк намерения → 800 строк изменений). Не боевая проблема (переформат = чистый
whitespace/wrap, тут же проверено `git diff -w`), но надо upfront предупреждать в коммит-сообщении, иначе
выглядит подозрительно много изменений для маленькой задачи.

Живая проверка: 44/44 релевантных теста зелёные (ephemeral-контейнер на образе `infra-backend`, реальная
`aiworkspace_test` БД через сеть `infra_app`); 3 сбоя (`test_workflows_seeded_and_listed` и ещё два) —
подтверждено воспроизводятся одинаково на HEAD, не мои; `tsc --noEmit`/`eslint` чисто; ruff baseline-diff по
счётчикам кодов идентичен до/после.
