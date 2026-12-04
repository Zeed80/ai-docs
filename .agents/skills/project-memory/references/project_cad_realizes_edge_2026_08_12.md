---
name: project_cad_realizes_edge_2026_08_12
description: Ф2.6c — edge BuildOperation --realizes--> Feature; связал два ранее не связанных EMG-графа для наблюдаемости
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-12T04:36:48.040Z
---

Продолжение [[project_cad_feature_graph_geometry_bridge_2026_08_12]]. Пользователь явно попросил сделать
edge `BuildOperation --realizes--> Feature`, который в прошлом ходе был осознанно отложен как отдельная
задача. Коммит `1e0a246` → main.

**Дизайн-развилка, которая имела значение**: сначала хотел переиспользовать существующий `depends_on`
(документация `assertion_impact_report` буквально говорит «operation depends_on feature» как готовый паттерн)
— но `critical_assertion_ids` (строка ~588 `engineering_model_graph.py`) ТОЖЕ обходит `depends_on` для
подсчёта `unresolved`/`provisional`/`production_export_allowed`. Раз `feature.kind`/`feature.param.*`
ассёршены ВСЕГДА `assurance="proposed"` (никогда `constraint_validated`/`human_approved`, пока человек не
поправит), переиспользование `depends_on` сделало бы КАЖДУЮ деталь с хотя бы одной фаской/канавкой
`provisional` — тихая, серьёзная регрессия блокировки релиза. Поймано ЧТЕНИЕМ кода до реализации, не тестом.
Вместо этого — новый инертный тип `"realizes"`: добавлен в `EdgeType` и в `DOMAIN_ADAPTERS["mechanical"]`, и
ТОЛЬКО в `assertion_impact_report`'s `reverse`-набор (влияет только на UI-панель «что затронет правка», не на
критичность сборки) — специально НЕ добавлен в `critical_assertion_ids`. Регрессия на это свойство закреплена
отдельным тестом.

**Побочная находка при протаскивании id через `cad_solid.py`**: `spec_vectorize._sections_from_list`
(используется КАЖДОЙ секцией `outer[]`/`bore[]`) молча выбрасывал `"id"` в компактной форме — без этого фикса
САМЫЙ ценный кейс (ступенчатый вал) вообще никогда не получил бы realizes-рёбер. Нашёл только когда
собственный тест `test_base_revolve_source_feature_ids_cover_outer_and_bore_sections` упал с `[]` вместо
списка id.

**Новое поле** `Feature3D.source_feature_ids` — НАМЕРЕННО отдельное от уже существующего
`source_entity_ids` (это id 2D-IR CadIR-сущностей из старого Ф10-механизма, другое пространство id) — смешение
дало бы неоднозначную провенанс-семантику. Протянуто через ~15 мест построения `Feature3D` в `cad_solid.py`
(groove/keyway/cross_hole+цековка/осевые и круговые паттерны/фаска/фильтр/базовый revolve+резьба) через
маленький хелпер `_source_feature_ids(*items)`. Зеркалировано в `infra/cad-kernel/server.py`'s `Feature`
(accepted-but-unused, тот же паттерн, что и `source_entity_ids`, `extra="forbid"`).

**⚠️ Требует деплоя backend+cad-kernel ВМЕСТЕ**, не по отдельности: если backend задеплоить раньше kernel,
свежий payload с `source_feature_ids` полем будет отвергнут СТАРЫМ kernel (`extra="forbid"` на 422). Деплой
НЕ выполнялся в этой сессии — только код и тесты, не менял живые контейнеры.

**Ещё найдено и починено попутно**: `schemas/engineering-model-graph-1.0.schema.json` +
`schemas/graph-patch-1.0.schema.json` были УЖЕ устаревшими (`scripts/export_emg_schemas.py --check` красный)
ДО моих правок тоже (не автогенерируются на CI, только через ручной запуск скрипта) — перегенерировал сразу
с новым `"realizes"` в enum, минимальный дифф (3 строки на файл).

**ГОЧА (повторно!)**: та же ошибка «прочитал файл с `limit`, `Edit` матчил только до предела чтения» —
осиротевший assert из `test_a_plain_shaft_still_builds_exactly_as_before` прилип к концу моего нового теста.
Третий раз за сессию такая же категория бага — пора взять за правило: перед Edit в конец файла всегда сверять
`wc -l` с последней прочитанной строкой, а не доверять тому, что `Read` без `limit` показал «весь файл».

Живая проверка: 325/325 тестов (unit + API/DB) зелёные в контейнере на образе `infra-backend` против реальной
`aiworkspace_test` БД; ruff baseline-diff чист по счётчикам кодов на всех 7 изменённых Python-файлах.
