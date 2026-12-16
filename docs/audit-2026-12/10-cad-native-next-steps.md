# Оцифровка 3D: что доработать после Пакета B (`cad_native`) — передача следующей сессии

Состояние на 2026-12-15: коммит `94219e68` в `main`. Есть два движка: `cad_api` (по умолчанию и для `auto`) и `cad_native` (FreeCAD `Part` Python в `infra/cad-freecad-runner` под gVisor, базовый признак `brep`, B-Rep хранится в MinIO по `brep_ref`). Контекст: `docs/audit-2026-12/09-cad-api-freecad-audit.md`, память `project_cad_native_freecad_runner_2026_12_15.md`. Результаты корпуса лежат на хосте в `/tmp/cadaudit/cad_api_eval/{baseline,after,native}` (это `/tmp`, при перезагрузке пропадут; при необходимости прогнать заново).

## Честные оговорки по результатам Пакета B
- Покрытие `cad_native` (69,5%) и `cad_api` (65,6%) **несопоставимо 1:1**. `_extra_dims_from_measurements` в `backend/app/ai/cad_native/pipeline.py` засчитывает как «объяснённые» все попарные расстояния между плоскими уровнями (до 12 соседей) и тем самым завышает линейное покрытие. У `cad_api` линейные размеры берутся из заявленных скриптом `extra_linear_dims`. Эталонной геометрии (STEP) для 13 листов нет.
- Сквозной прод-путь через Celery (`cad_trace` → `_run_cad_native_method` → `_persist_direct_views_emg_and_sheet` → EMG → лист ЕСКД → редактор) **вживую не прогонялся**: корпус шёл прямым вызовом пайплайна, лист проверен отдельным probe. UI `/cad` с выбором `cad_native` в браузере не проверялся.

## P0 — корректность и интеграция (делать первым)
1. **Живой e2e `cad_native` через продукт — ВЫПОЛНЕНО (2026-12-15).**
   - Прогнаны 3 листа через прод-контур Celery (`run_cad_trace` → `_run_cad_native_method` → `_persist_direct_views_emg_and_sheet` → MinIO → EMG → лист ЕСКД → STEP/STL/DXF):
     - `part_07_korpus_gost.png` (`46f7a678-2211-4ab7-a7e3-6556cabcd588`): `125×50×79 мм`, `<id>_cad_native.brep` (265 КБ, SHA-256 проверен), EMG r0, лист ЕСКД `other` (`front/side/top`, 21 размер, 848 сущностей, `verify_dxf_roundtrip=True`), STEP/STL/DXF валидны.
     - `detal_126.png` (`3b26f888-a8f2-44c0-a263-407095159b17`): `102×102×470 мм`, `<id>_cad_native.brep` (24,8 КБ, SHA-256 проверен), EMG r0, лист ЕСКД `other` (19 размеров, 415 сущностей, `verify_dxf_roundtrip=True`), живое добавление радиального отверстия `hole` поверх `brep` через `add_feature_to_graph` прошло (`ok=True`, EMG r1).
     - `src1.jpg` (`ef6b27ad-1af4-46a8-afe0-89eee979b5e4`): `112×44×215 мм`, `<id>_cad_native.brep` (293 КБ, SHA-256 проверен), EMG r0, лист ЕСКД `other` (18 размеров, 585 сущностей, `verify_dxf_roundtrip=True`), живое добавление фаски `chamfer` по `edge_key` поверх `brep` через `add_feature_to_graph` прошло (`ok=True`, объём `155 798,2 → 155 791,2 мм³`, `features=['brep', 'chamfer']`, `brep` сохранён в MinIO).
   - Найденные и сразу исправленные живые дефекты: (а) утечка `brep_zlib_b64` в `kernel_report.feature_results[0].requested_params` — закрыта и в `infra/cad-kernel/server.py`, и в `backend/app/services/cad_kernel.py` (подтверждено полное отсутствие `brep_zlib_b64` в Postgres `gen.params` и EMG); (б) отсутствие ветки `brep` в `verify_solid_against_spec` (`cad_solid.py`) и сохранение `brep`-пути в `_store_editor_build`; (в) пред-очистка `_clean_boolean_shape` перед `_resolve_edges` по `edge_key` в `infra/cad-kernel/server.py`; (г) `get_solid_preview` self-heal prefix и `param_provenance` (`origin="measured"`) для `brep_ref`.
   - Добавлен Playwright-спек с mock API: `frontend/tests/e2e/cad-native-engine.spec.ts` (`2/2 passed` — выбор `cad_native` на `/cad`, отчёт/покрытие/скрипт в `ViewsReadingPanel` на `/cad/[id]`, отображение `brep` в `FeatureTreePanel` на `/cad/[id]/editor`).
2. **Лист ЕСКД у `cad_native` с размерами и DXF roundtrip — ВЫПОЛНЕНО (2026-12-15).**
   - Реализован вариант (б): `_build_compat_spec` переносит объяснённые надписи покрытия (`parse_label` + обогащение допусками из `PMI`), 3 ортогональных вида (`front/top/side`) и PMI-аннотации; `_persist_direct_views_emg_and_sheet` сохраняет `views_spec` для `cad_native`; `classify_part` классифицирует `engine="cad_native"` как `"other"`; `_candidate_feature_dimensions` переведён на валидный контракт `dimensions_from_kernel` (`view_index`, `DistanceX`/`DistanceY`/`Diameter`, `anchors_mm`) и привязывает прочитанные диаметры/резьбы/линейные размеры к реальным окружностям и рёбрам проекций (работает и при `geometry_only=True`, и при `False`).
   - Проверка на всём 13-чертёжном корпусе `p0_native`: **`13/13` листов имеют размеры (`4–20` размеров, `147–884` сущностей, 3 вида `front/side/top`) и `13/13` проходят `verify_dxf_roundtrip=True`**.
3. **Честная метрика сравнения движков — ВЫПОЛНЕНО (2026-12-15).**
   - В `backend/app/ai/cad_native/pipeline.py::_extra_dims_from_measurements` убрано завышение по 12 соседям (оставлены только габариты, соседние уровни и базы от торцов).
   - В `backend/app/ai/cad_api_constructor/inspection.py` добавлена единая метрика `evaluate_unified_kernel_coverage(labels, kernel_report)` (строго по отчёту ядра без `extra_dims` скрипта), подключена в обоих пайплайнах и `cad_api_corpus_eval.py` (`kcov`).
   - В `infra/cad-kernel/server.py` добавлен `POST /compare-step-iou` (3D Volumetric IoU по 24 поворотам $SO(3)$, 3 проверки в `cad_kernel_smoke.py` — `58/58 passed`), клиент `compare_step_iou` в `cad_kernel.py` и бенчмарк `backend/scripts/cad_step_iou_eval.py` на 8 эталонных деталях (`housing`, `shaft`, `flange`, `plate`, `true_orientation=True`): `cad_api` — `8/8 ok`, mean **IoU = `0.8033`** (`kcov 67.5%`); `cad_native` — `7/8 ok`, mean **IoU = `0.7858`** (`kcov 69.1%`). Таблица в `09-cad-api-freecad-audit.md` пересчитана (`64.7%` vs `64.7%` на 13 реальных чертежах).
4. **Укрепление песочницы — ВЫПОЛНЕНО (2026-12-15).**
   - В `infra/cad-freecad-runner/runner.py` введены allowlist'ы атрибутов `ALLOWED_APP_ATTRS` и `ALLOWED_PART_ATTRS` (с отслеживанием алиасов и `ImportFrom`), расширены `FORBIDDEN_NAMES` (`format`) и `FORBIDDEN_ATTRS` (`open`, `importBrep*`, `exportBrepToString`, `save*`, `getDocument`, `listDocuments`, `format`, `format_map`, `makeWireString` и др.).
   - В `infra/cad-freecad-runner/harness.py` добавлена runtime-защита `_ReadOnlyModuleProxy` для `FreeCAD`, `Part` и внутреннего enum-модуля FreeCAD 1.1 `PartEnums` (это также устранило C++-выход `exit(1)` на `Part.makeCompound`), плюс `sys.stderr.flush()`.
   - Расширен `infra/cad-freecad-runner/test_runner.py` (31 негативный кейс + семафор), добавлен живой smoke `backend/scripts/cad_runner_smoke.py` и цель `make cad-runner-smoke` (**`10/10 passed`**).
5. **Конкурентность runner — ВЫПОЛНЕНО (2026-12-15).**
   - В `infra/cad-freecad-runner/runner.py` введён `threading.BoundedSemaphore(MAX_CONCURRENT_EXECUTIONS)` (по умолчанию `2`, настраивается через `CAD_RUNNER_MAX_CONCURRENCY`), при занятости — `HTTP 429` с заголовком `Retry-After: 2`, в `/health` добавлен `max_concurrency`.
   - В `backend/app/ai/cad_native/runner_client.py` добавлен повтор с ожиданием на `429` (`max_busy_retries=6`, учёт `Retry-After` / экспоненциальный backoff) и перевод исчерпания в `NativeRunnerUnavailable` (без холостого LLM-ремонта). Проверено юнит-тестами и живым `make cad-runner-smoke` (`statuses=[200, 200, 429]`, followup `200`).

### Итоги корпусного прогона после P0 (1, 2, 4, 5) — 13 чертежей (`after`/`native` → `p0_cad_api`/`p0_native`)
Артефакты на хосте: `/tmp/cadaudit/cad_api_eval/{p0_cad_api,p0_native}` (включая `p0_native/sheet_check.json`).

| Чертёж (`stem`) | `cad_api` (`after` → `p0_cad_api`) | `cad_native` (`native` → `p0_native`) | Лист ЕСКД `p0_native` |
| --- | --- | --- | --- |
| `bearing_housing_section` | `200.0×199.9×80.0` (93.8%) → `200.0×199.9×80.0` (75.0%) | `200.0×199.9×200.0` (53.8%) → `200.0×199.9×80.0` (66.7%) | 7 dims / 180 ents / DXF ok |
| `detal_126` | `102.0×102.0×470.0` (66.3%) → `102.0×102.0×470.0` (90.0%) | `102.0×102.0×470.0` (63.2%) → `102.0×102.0×350.0` (54.5% deg) | 19 dims / 485 ents / DXF ok |
| `flange_detail` | `560.0×560.0×20.0` (72.7%) → `560.0×560.0×20.0` (72.7%) | `560.0×560.0×20.0` (63.6%) → `560.0×560.0×20.0` (60.0%) | 6 dims / 147 ents / DXF ok |
| `part_01_shaft_wikimedia` | `42.0×42.0×182.0` (81.8%) → `42.0×42.0×182.0` (81.8% deg) | `42.0×42.0×186.5` (83.6%) → `42.0×42.0×186.5` (87.0% deg) | 19 dims / 333 ents / DXF ok |
| `part_02_val_gost` | `60.0×60.0×58.0` (44.0%) → `45.0×45.0×58.0` (50.0% deg) | `45.0×45.0×58.0` (63.0%) → `46.0×46.0×58.0` (33.3% deg) | 8 dims / 168 ents / DXF ok |
| `part_03_vtulka_gost` | `55.0×55.0×20.0` (45.8%) → `55.0×55.0×24.0` (75.9%) | `55.0×55.0×24.0` (61.8%) → `55.0×55.0×30.0` (60.0% deg) | 18 dims / 324 ents / DXF ok |
| `part_04_planka_gost` | `90.0×100.0×3.0` (50.0%) → `90.0×96.0×3.0` (52.9% deg) | `90.0×100.0×3.0` (62.5%) → `90.0×100.0×3.0` (62.5% deg) | 9 dims / 200 ents / DXF ok |
| `part_05_krishka_gost` | `115.0×65.0×70.0` (55.8%) → `111.7×77.5×70.0` (48.8%) | `115.0×65.0×70.0` (81.4%) → `155.0×70.5×62.0` (70.3%) | 18 dims / 361 ents / DXF ok |
| `part_06_gear_gost` | `46.0×46.0×15.0` (88.2%) → `46.0×46.0×15.0` (88.2% deg) | `46.0×46.0×15.0` (78.9%) → `46.0×46.0×15.0` (87.5% deg) | 15 dims / 205 ents / DXF ok |
| `part_07_korpus_gost` | `125.0×74.0×72.0` (81.0%) → `92.0×45.0×70.0` (75.4% deg) | `125.0×50.0×70.0` (87.9%) → `125.0×50.0×72.0` (86.4%) | 19 dims / 771 ents / DXF ok |
| `shaft_detail` | `50.0×50.0×840.0` (66.7%) → `50.0×50.0×840.0` (54.5%) | `50.0×50.0×840.0` (80.0%) → `50.0×50.0×840.0` (80.0%) | 8 dims / 170 ents / DXF ok |
| `src1` | `108.0×64.0×215.0` (70.8%) → `215.0×80.0×122.0` (74.6%) | `215.0×80.0×138.0` (86.9%) → `91.0×100.0×215.0` (92.1%) | 20 dims / 884 ents / DXF ok |
| `welded_bracket` | `600.0×60.0×380.0` (36.4%) → `600.0×10.0×380.0` (30.8%) | `600.0×20.0×380.0` (36.4%) → `600.0×10.0×380.0` (33.3%) | 4 dims / 164 ents / DXF ok |
| **Итого / Среднее** | **`13/13 ok`**, `deg 5/13`, **`67.0%`**, `151.9 с` | **`13/13 ok`**, `deg 6/13`, **`67.2%`**, `166.3 с` | **`13/13 dims>0, 13/13 DXF ok`** |

## P1 — качество построения (ВЫПОЛНЕНО 2026-12-15)
6. **Проверка габаритов по каждой оси — ВЫПОЛНЕНО.** В `compute_hard_discrepancies` (`backend/app/ai/cad_api_constructor/pipeline.py`) добавлены Check A (каждый габарит B-Rep по оси должен совпадать с прочитанным размером или 2/3-звенной суммой/разностью / ухом `L+R`/`L+2R`/`L+D/2`/`L+D`) и Check B (куб `D×D×D` на несферической детали при отсутствии линейного `D`). Промпты аудита (`_AUDIT_PROMPT`, `NATIVE_AUDIT_PROMPT`) дополнены требованием сверять все 3 оси по второму виду/разрезу.
7. **Однопроекционные листы (`welded_bracket`) — ВЫПОЛНЕНО.** Добавлены явная декларация угаданных размеров `cad.note_assumption(...)` / `assumptions` (`cad_api`) и `PART["assumptions"]` (`cad_native`) + вариант честного отказа `UNDERDETERMINED_SINGLE_VIEW`. Заявленные допущения записываются в `candidate.missing_data`, `ParamProvenance(origin="guessed")` и `review_reasons` (`degraded=True`, `build_status="preview_review_required"`). На `welded_bracket` оба движка теперь честно помечают результат `degraded=True` с перечислением угаданных величин. *(Заметка для P2: уточнить в промптах, чтобы модель писала в `assumptions` только отсутствующие/угаданные размеры, а не пояснения к прочитанным с листа — сейчас модель активно использует поле как журнал комментариев, что повысило долю `degraded`.)*
8. **Тела вращения в `cad_native` — ВЫПОЛНЕНО.** В `NATIVE_SYNTHESIS_PROMPT` и `NATIVE_AUDIT_PROMPT` перенесены общие правила ГОСТ 2.305 / 2.307 (строгое разделение `outer`/`bore`, торцевой диаметр по штриховке, обязательный `Ø_max`, цикл `PCD`, вычитание параллельных баз и незамкнутая цепь до `L_total`, объединение местных сечений) без код-эвристик и литералов `detal_126`. На корпусе `p1_native`: `part_01_shaft_wikimedia` вышел в точные `42×42×182`, `part_02_val_gost` восстановил `Ø60` (`60×60×58`), `part_03_vtulka_gost` — точные `55×55×24`.
9. **Резьбы и PMI у `cad_native` — ВЫПОЛНЕНО.** В схему `PMI` (`NATIVE_API_GUIDE`) добавлен раздел `threads`; `_normalize_pmi_threads` в `cad_native/pipeline.py` создаёт валидированные `Feature3D(kind="thread")` (попадают в `kernel_report["cosmetic_threads"]` и EMG) и переносит резьбы в `compat_spec["threads"]` + `compat_spec["dimensions"]` на лист ЕСКД. В `p1_native` ядро вернуло 10 реальных `cosmetic_threads` на 3 чертежах (`detal_126`: `M75x1,5`, `M54,5x2`; `part_07_korpus_gost`: `M45x1,5`, `M12x1,25`, `M10x1`, `M8`, `M4`, `M3`; `src1`: `M24x2`, `M36x2`), а все `13/13` листов ЕСКД получили размеры (`5–19` размеров) и `verify_dxf_roundtrip=True`.

### Итоги корпусного прогона после P0.3 + P1 (`p0 → p1`, 13 чертежей, единый `kcov`)
Артефакты на хосте: `/tmp/cadaudit/cad_api_eval/{p1_cad_api,p1_native}` и `/tmp/cadaudit/step_iou_eval/`.

| Чертёж (`stem`) | `cad_api` (`p0 → p1`, `kcov`) | `cad_native` (`p0 → p1`, `kcov`) | `p1_native` резьбы и лист ЕСКД |
| --- | --- | --- | --- |
| `bearing_housing_section` | `200.0×199.9×80.0` (75.0%) → `200.0×199.9×80.0` (**78.6%**) | `200.0×199.9×80.0` (66.7%) → `200.0×199.9×160.0` (**50.0%**) | — · 7 dims / DXF ok |
| `detal_126` | `102.0×102.0×470.0` (90.0%) → `102.0×102.0×470.0` (**60.2%**) | `102.0×102.0×350.0` (54.5%) → `102.0×102.0×458.0` (**69.4%**) | `M75x1,5`, `M54,5x2` · 19 dims / DXF ok |
| `flange_detail` | `560.0×560.0×20.0` (72.7%) → `560.0×560.0×20.0` (**60.0%**) | `560.0×560.0×20.0` (60.0%) → `560.0×560.0×20.0` (**63.6%**) | — · 6 dims / DXF ok |
| `part_01_shaft_wikimedia` | `42.0×42.0×182.0` (81.8%) → `42.0×42.0×182.0` (**80.0%**) | `42.0×42.0×186.5` (87.0%) → `42.0×42.0×182.0` (**76.4%**) | — · 19 dims / DXF ok |
| `part_02_val_gost` | `45.0×45.0×58.0` (50.0%) → `45.0×45.0×58.0` (**48.3%**) | `46.0×46.0×58.0` (33.3%) → `60.0×60.0×58.0` (**40.0%**) | — · 9 dims / DXF ok |
| `part_03_vtulka_gost` | `55.0×55.0×24.0` (75.9%) → `55.0×55.0×24.0` (**51.7%**) | `55.0×55.0×30.0` (60.0%) → `55.0×55.0×24.0` (**57.6%**) | — · 13 dims / DXF ok |
| `part_04_planka_gost` | `90.0×96.0×3.0` (52.9%) → `90.0×100.0×3.0` (**66.7%**) | `90.0×100.0×3.0` (62.5%) → `90.0×100.0×3.0` (**73.3%**) | — · 10 dims / DXF ok |
| `part_05_krishka_gost` | `111.7×77.5×70.0` (48.8%) → `115.0×65.0×70.0` (**66.0%**) | `155.0×70.5×62.0` (70.3%) → `155.0×65.0×70.0` (**76.2%**) | — · 17 dims / DXF ok |
| `part_06_gear_gost` | `46.0×46.0×15.0` (88.2%) → `46.0×46.0×15.0` (**82.4%**) | `46.0×46.0×15.0` (87.5%) → `46.0×46.0×15.0` (**82.4%**) | — · 14 dims / DXF ok |
| `part_07_korpus_gost` | `92.0×45.0×70.0` (75.4%) → `110.0×50.0×72.0` (**65.2%**) | `125.0×50.0×72.0` (86.4%) → `59.5×50.0×72.0` (**78.5%**) | `M45x1,5`, `M12x1,25`, `M10x1`, `M8`, `M4`, `M3` · 19 dims / DXF ok |
| `shaft_detail` | `50.0×50.0×840.0` (54.5%) → `50.0×50.0×840.0` (**63.6%**) | `50.0×50.0×840.0` (80.0%) → `50.0×50.0×840.0` (**63.6%**) | — · 7 dims / DXF ok |
| `src1` | `215.0×80.0×122.0` (74.6%) → `85.0×50.0×215.0` (**78.3%**) | `91.0×100.0×215.0` (92.1%) → `215.0×55.0×137.0` (**60.3%**) | `M24x2`, `M36x2` · 18 dims / DXF ok |
| `welded_bracket` | `600.0×10.0×380.0` (30.8%) → `600.0×10.0×380.0` (**40.0%**) | `600.0×10.0×380.0` (33.3%) → `600.0×120.0×380.5` (**50.0%**) | — · 5 dims / DXF ok |
| **Итого / Среднее** | **`13/13 ok`**, **`kcov 64.7%`**, `150.5 с` | **`13/13 ok`**, **`kcov 64.7%`**, `155.7 с` | **`13/13 dims>0, 13/13 DXF ok`** |

## P2 — продукт и скорость (ВЫПОЛНЕНО 2026-12-15)
10. **Выбор движка — ВЫПОЛНЕНО.** По данным единой метрики `kcov` (`64.7%` vs `64.7%`) и 3D Volumetric STEP IoU на 8 эталонных деталях (`cad_api` `0.8033` vs `cad_native` `0.7858`, в т.ч. корпуса `0.375` vs `0.197`) подтверждено решение оставить `auto` → `cad_api` для растровых чертежей и сканов; `cad_native` доступен явным выбором в UI и API. Зафиксировано в [CAD_DIGITIZATION_AUDIT.md](../../CAD_DIGITIZATION_AUDIT.md).
11. **Скорость `cad_native` и переиспользование Stage 1 — ВЫПОЛНЕНО.**
    - В `run_cad_api_pipeline` (`backend/app/ai/cad_api_constructor/pipeline.py`) и `run_cad_native_pipeline` (`backend/app/ai/cad_native/pipeline.py`) добавлен параметр `precomputed_reading: SheetReading | None = None` для повторного использования результатов Stage 1 (`read_drawing_sheet`).
    - В `cad_native/pipeline.py` добавлен пропуск раундов визуального аудита при отсутствии критичных расхождений (`not best_hard`) и высоком покрытии ядра (`kernel_only >= 75%`): на `bearing_housing_section` время упало со `150 с` до `64 с` при `kcov = 91.7%`.
    - Доработка по итогам P1: `CadBuilder.note_assumption` (`builder.py`) теперь принимает строковые `assumed_mm` (например, `"80 x 50 x 80"`), а промпты `assumptions` уточнены (записывать только отсутствующие на чертеже размеры).
12. **Редактирование поверх `brep` и устойчивость ядра — ВЫПОЛНЕНО.**
    - В `backend/scripts/cad_kernel_smoke.py` добавлен сквозной тест постопераций (`hole`, `pocket`, `boss`, `fillet`, `chamfer`) поверх `brep`-базы (`59/59 passed` в `make cad-kernel-smoke`).
    - В ходе прогона корпуса P2 найдены и сразу исправлены 2 живых бага HTTP 500 в `infra/cad-kernel/server.py`: (а) `_edge_key` падал с `TypeError: undefined curve type` на вырожденных рёбрах (`part_05_krishka_gost` в `cad_native`); (б) `_keyway_tool` падал с `ValueError: height of box too small` при `length_mm <= width_mm` (`part_02_val_gost` в `cad_api`, теперь `HTTP 422`).
13. **Обновление `CAD_DIGITIZATION_AUDIT.md` — ВЫПОЛНЕНО.** Добавлен раздел про движок `cad_native`, песочницу, `brep`, постоперации, результаты STEP IoU / `kcov` и решение по маршруту `auto`.

### Итоги корпусного прогона после P2 (`p1 → p2`, 13 чертежей, единый `kcov`)
Артефакты на хосте: `/tmp/cadaudit/cad_api_eval/{p2_cad_api,p2_cad_api_val,p2_native,p2_native_krishka}`.

| Чертёж (`stem`) | `cad_api` (`p1 → p2`, `kcov`, время) | `cad_native` (`p1 → p2`, `kcov`, время) |
| --- | --- | --- |
| `bearing_housing_section` | `200×199.9×80` (`78.6%`, 96 с) → `200×200×200` (`53.8%`, 132 с) | `200×199.9×160` (`50.0%`, 150 с) → `200×199.9×80` (**`91.7%`**, **64 с**) |
| `detal_126` | `102×102×470` (`60.2%`, 218 с) → `102×102×470` (**`76.5%`**, **140 с**) | `102×102×458` (`69.4%`, 238 с) → `102×102×470` (**`82.9%`**, 228 с) |
| `flange_detail` | `560×560×20` (`60.0%`, 43 с) → `560×560×20` (`63.6%`, 37 с) | `560×560×20` (`63.6%`, 41 с) → `560×560×20` (`60.0%`, 47 с) |
| `part_01_shaft_wikimedia` | `42×42×182` (`80.0%`, 252 с) → `40×40×182` (`80.0%`, 238 с) | `42×42×182` (`76.4%`, 196 с) → `42×42×182` (`77.4%`, 216 с) |
| `part_02_val_gost` | `45×45×58` (`48.3%`, 155 с) → `45×45×58` (`35.0%`, 120 с) | `60×60×58` (`40.0%`, 153 с) → `46×46×58` (`36.7%`, 207 с) |
| `part_03_vtulka_gost` | `55×55×24` (`51.7%`, 149 с) → `55×55×24` (`61.1%`, 142 с) | `55×55×24` (`57.6%`, 195 с) → `55×55×24` (`61.8%`, 197 с) |
| `part_04_planka_gost` | `90×100×3` (`66.7%`, 123 с) → `90×122×3` (`66.7%`, 204 с) | `90×100×3` (`73.3%`, 152 с) → `90×100×3` (`55.6%`, 204 с) |
| `part_05_krishka_gost` | `115×65×70` (`66.0%`, 107 с) → `130×65×60` (`71.1%`, 90 с) | `155×65×70` (`76.2%`, 87 с) → `115×50×70` (`58.3%`, 132 с) |
| `part_06_gear_gost` | `46×46×15` (`82.4%`, 173 с) → `46×46×15` (`82.4%`, 118 с) | `46×46×15` (`82.4%`, 156 с) → `46×46×23` (`76.5%`, 191 с) |
| `part_07_korpus_gost` | `110×50×72` (`65.2%`, 288 с) → `92×50×46` (`52.3%`, 146 с) | `59.5×50×72` (`78.5%`, 255 с) → `104×56×72` (**`92.6%`**, 249 с) |
| `shaft_detail` | `50×50×840` (`63.6%`, 74 с) → `50×50×840` (`63.6%`, 148 с) | `50×50×840` (`63.6%`, 99 с) → `50×50×840` (**`70.0%`**, **86 с**) |
| `src1` | `85×50×215` (`78.3%`, 122 с) → `108×56×215` (`72.1%`, 146 с) | `215×55×137` (`60.3%`, 220 с) → `85×44×215` (**`74.6%`**, **176 с**) |
| `welded_bracket` | `600×10×380` (`40.0%`, 157 с) → `600×100×380` (`45.5%`, 185 с) | `600×120×380.5` (`50.0%`, 81 с) → `600×100×380` (`40.0%`, 97 с) |
| **Итого / Среднее** | **`13/13 ok`**, `kcov 63.4%`, **`142.0 с`** | **`13/13 ok`**, **`kcov 67.5%`**, `161.0 с` |

## Порядок и правила
- Брать пакетами по 3–5 пунктов: сначала P0 (1, 2, 4, 5), затем 3 → 6–9 → P2.
- После каждого пакета: pytest-профиль из `AGENTS.md`, `make cad-kernel-smoke`, пересборка затронутых образов (`backend` + все `celery-worker*`, `cad-kernel`, `cad-freecad-runner`, `frontend`), прогон корпуса обоими движками (`cad_api_corpus_eval.py --method cad_api|cad_native`), сравнение с предыдущим прогоном **по каждому файлу**, а не только по средним значениям.
- Инварианты: `brep_zlib_b64` не хранить в БД/EMG; `Feature.kind` в ядре синхронен с `Feature3D.kind`; `auto` не переключать на `cad_native` без решения владельца; без `docker image prune -a` и `volume prune`; не трогать `localhost:5432`.
