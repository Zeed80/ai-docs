---
name: project_emg_native_graph_phase1_2026_08_10
description: Фаза 1 (native EMG graph for mechanical parts) of the geometry-coverage roadmap completed and live-verified
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-10T19:39:11.066Z
---

Фаза 1 роадмапа [[project_cad_universal_geometry_roadmap_2026_08_10]] (граф → ядро → 3D-редактор → сборки → строения) закрыта и подтверждена живьём 2026-08-10.

**Что сделано** (commits c0d68b9, 9208ecb → main; then 4592eb1, ade3f9e, c99a97e):
- `assign_stable_feature_ids` даёт каждому cut/hole/section стабильный id (`{body_index}:{list_name}:{index}`), вызывается в `read_spec_best_effort` (все 3 return-пути) и `_revalidated_spec`.
- `cad_ir/correspondence.py` резолвит diameter↔diameter/circle совпадения до конкретных feature id (`same_object_across_views` источник).
- `cad_emg_compat.native_feature_graph_additions()` — новый нативный проектор: Sheet/View/Feature узлы с `feature.kind`/`feature.location`/`feature.param.*` assertions, `represented_by` СТРОГО из `features_shown` (fail-closed, никогда не выводится по близости). Аддитивно к `legacy_spec_as_low_assurance`, не заменяет её.
- `emg_predicates.py`: `feature.kind`/`feature.location` production, новый `feature.param.` templated predicate.
- `verify_graph`: новая ветка `mechanical` в `_domain_rule_issues` — Feature без `represented_by` → **warning** `mechanical_feature_without_view` (не error — намеренно, т.к. ридер ещё не заполняет `features_shown`; см. [[feedback_no_standalone_tracing]]-стиль решение "не поднимать планку раньше данных").

**Живой гейт (Task #6) поймал реальный баг**: на timeout-recovery пути (`_load_cad_partial_spec`, срабатывает часто — 3-pass whole-sheet read regularly hits 480s budget on pass 3, воспроизведено дважды подряд на detal_126.png) `spec` берётся из mid-read snapshot, который НИКОГДА не проходил через `assign_stable_feature_ids` (та обёртка — самая последняя операция в `read_spec_best_effort`, а timeout обходит весь return целиком). Итог: 0 Feature-узлов на реальном прогоне несмотря на то что chamfers/cross_holes были прочитаны. Фикс (commit c99a97e): `_load_cad_partial_spec` теперь сам применяет `assign_stable_feature_ids`. Повторный live-прогон подтвердил: Feature:12 узлов, 12 `feature.kind` assertions (chamfer×2, groove×2, keyway, cross_hole×3, section_outer×4).

**Известный открытый хвост** (не баг, задокументированное ограничение): `represented_by` = 0 на любом реальном прогоне, потому что VLM-ридер ещё не заполняет `SpecView.features_shown` (поле в схеме есть, промпт его не просит содержательно). Это то, что `mechanical_feature_without_view` warning теперь честно отслеживает как метрику регрессии, не блокируя build/release.

**Гейты**: `make emg-validate` OK (3/3 examples), `make emg-regression` OK (4/4 domains, golden fixture обновлён под новые счётчики узлов/рёбер для mechanical-detal-126-v2).

Дальше — Фаза 2 (расширение словаря операций ядра, `infra/cad-kernel/server.py`/`cad_solid.py`), см. трекер задач #7-22 в том же плане.
