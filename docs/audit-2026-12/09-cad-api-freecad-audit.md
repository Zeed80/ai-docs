# 09. Аудит оцифровки CAD API (FreeCAD) и результаты доработки (пакет A+)

**Дата:** 2026-12-15  
**Контур:** `backend/app/ai/cad_api_constructor/` (`pipeline.py`, `builder.py`, `inspection.py`), `infra/cad-kernel/server.py`, `backend/app/tasks/cad_trace.py`, `backend/app/services/cad_ir_store.py`.  
**Модель на проде:** `strata_qwen4_35b_a3b` (`qwen4-35b-a3b-ud-q4_k_xl`, Strata `0.1.79`, `timeout_seconds=600.0`), FreeCAD `1.1.4` headless (`infra-cad-kernel`).

---

## 1. Главный ответ: в чём причина — в распознавании чертежа или в работе с API FreeCAD?

**Основная причина — в нашем конвейере поверх модели и в прослойке `CadBuilder` ↔ `cad-kernel`, а не в самом FreeCAD 1.1.4 и не в способности Qwen4-35B-A3B.**

Это подтверждено прямой контрольной пробой:
- На том же чертеже литого корпуса `src1.jpg` («Корпус», СЧ18-36, масса 2,200 кг) та же модель `qwen4-35b-a3b` с включённым рассуждением (`reasoning_effort=high`) за 39,5 с написала нативный скрипт `FreeCAD`/`Part`, который в изолированном контейнере `infra-cad-kernel` с первой попытки собрал валидный `Part.Solid` (`150 × 50 × 118 мм`, объём `260 269 мм³`) с горизонтальным корпусом, вертикальной трубой, квадратным фланцем, верхним ухом и пересекающимися каналами.
- Внутри же прежнего конвейера `cad_api` этот же чертёж в базовом прогоне (`baseline`) **полностью упал** (`ok=False` за 4 попытки с повторяющейся ошибкой `Unknown method/attribute 'Placement'`), а в предыдущих прод-прогонах сжимался в узкую трубку `30 × 28,6 × 132,5 мм` (`V = 22 062 мм³` — в **14 раз** меньше расчётного объёма по массе `305 556 мм³`).
- Распознавание тоже деградировало, но вторично — главным образом из-за принудительно выключенного рассуждения (`thinking=False`) и переобученных на одном чертеже (`detal_126.png`) шаблонов промптов.

---

## 2. Найденные дефекты (с доказательствами и цифрами проб)

1. **Принудительно выключенное рассуждение (`thinking=False`).**  
   В `pipeline.py` функция `_cad_thinking_enabled()` возвращала `False`, если в `ai_config` не выставлен отдельный флаг `cad_thinking`. В `router.py:502` параметр запроса имеет приоритет над `task_routing`, поэтому настройка оператора `cad_spec_read: thinking=True, thinking_level=high` полностью игнорировалась.  
   *Доказательство:* на `detal_126.png` без рассуждения (17,7 с) модель потеряла фланец `Ø102`, записала конус расточки `Ø56,55` в наружный профиль `outer` и собрала тело `80 × 80 × 470 мм`. С `thinking=True` (55,6 с) на том же коде сразу получены `Ø102h6`, `Ø80js6/h6`, конус `7:24`, `12 отв. Ø4` на `Ø70` и габарит `102 × 102 × 470 мм`.

2. **Ядро `cad-kernel` сдвигало тела, участвующие в булевых операциях (`offset_y`).**  
   В `infra/cad-kernel/server.py::_build_shape` в ветке нескольких тел любые тела без `placement` раскладывались вдоль оси `Y` с зазором `margin_mm=20.0`, даже если далее они объединяются операцией `boolean(fuse/cut)`.  
   *Доказательство:* проба из двух перекрывающихся `extrude_box(100,50,10)` + `extrude_box(20,20,40)` с авто-fuse выдала `bounds=100 × 90 × 40 мм`, `V=66 000 мм³` (два разнесённых тела) вместо `100 × 50 × 40 мм`, `V=62 000 мм³`, при этом отчёт молча показывал `bodies=1`.

3. **Порядок операций в ядре не совпадал с порядком вызовов в скрипте.**  
   Ядро строит каждое тело по стадиям (`base → profile_operations → turned_cuts → holes → edge_operations → shell → annotations`) и лишь после этого применяет все `boolean`.  
   *Доказательство:* `hole(diameter=20, through=True)`, объявленный после авто-fuse двух плит `100 × 100 × 10`, прорезал только первую плиту (`V=196 858 мм³` вместо `193 717 мм³`).

4. **Потеря `placement` и отсутствие универсальных CSG-примитивов по X/Y/Z.**  
   `_placement_matrix` в `cad-kernel` читал только `{position_mm, axis, angle_deg}`; формат `{origin, axis, ref}`, разрешённый `_normalize_placement` для базовых тел, молча ставил тело в `(0, 0, 0)`. В шпаргалке `_CAD_API_CHEATSHEET` формат `placement` вообще не описывался, из-за чего модель пыталась вызывать несуществующий `cad.Placement(...)` и 4 раза подряд падала на `src1.jpg` и `welded_bracket.png` в `baseline`.

5. **Переобучение промптов на одном чертеже (`detal_126.png`) и выдумывание PMI.**  
   14 из 15 прод-прогонов делались на `detal_126.png`, а в промптах были зашиты литеральные числа `102`, `56.55`, `470`, `240`, `150`, `27`, `0,008 Д`, `HRC 58...62`, `Ø80js6`, `44H7`. Требования «ОБЯЗАТЕЛЬНО ЗАПОЛНЯЙ ВСЕ / 100%» заставляли модель додумывать несуществующие посадки, биения и твёрдость (`H8`, `HB 180...250`, `◎0,1` на «Корпусе»).

6. **Загрязнение метрик покрытия и ложные критические тревоги.**  
   В `merged_notes` попадал блок `geometry_hint` с пиксельными координатами OpenCV (`[x0, y0, x1, y1]`) и JSON паспорта, после чего `_extract_labels_from_notes` извлекал числа вроде `1654`, `1471`, `2412` как «размеры в мм», провоцируя ложное `КРИТИЧНО (РАСХОЖДЕНИЕ ДЛИНЫ)`. Кроме того, `\s*` в регулярке `Ø` захватывал перенос строки (`"Ø80\nM8"`).

7. **Выбранный пользователем тип оцифровки (`digitization_type`) не передавался в `cad_api`.**  
   `_run_cad_api_method` в `cad_trace.py` игнорировал `rotation_body` / `arbitrary_mechanical_part` / `sheet_metal_part`.

8. **«Мягкий» фолбэк маскировал деградацию под успешную сборку.**  
   При `soft_asserts=True` и изоляции `_compile_with_isolation` расточка молча обрезалась, а элементы отбрасывались, но результат возвращался с `ok=True`, `build_status="built_unverified"` и пустыми `blockers`.

9. **Удаление STEP/STL из MinIO при сохранении IR-ревизии (`cad_ir_store.py`).**  
   `save_revision` сносил `step_path`/`stl_path` как «устаревшие» после 3D-first сборки (у прогона `772a9a38` файлы STEP/STL отсутствовали в MinIO). Исправление `preserve_paths` уже присутствовало в рабочем дереве WIP и подтверждено на `7eeb3e6f`.

10. **Прочие дефекты конвейера:**  
    - `_claim_base_body` позволял `op="cut"` / `cut_box` до создания базового тела;  
    - панель визуального аудита `1920 × 960` делала мелкие размеры на чертеже нечитаемыми;  
    - ответы VLM на этапах `read/synth/repair/audit` не сохранялись в `params.cad_model_outputs`;  
    - `_REPAIR_PROMPT` обрезал `merged_notes` до 3500 символов и не запрещал удалять элементы ради компиляции;  
    - `cad_trace` писал в журнале «из верифицированного 3D-тела» даже при статусе `built_unverified`;  
    - ошибки AST (`Unknown method/attribute`, `Invalid call arguments`) не подсказывали модели близкие методы и реальные сигнатуры.

---

## 3. Что исправлено (пакет A+)

- **Ядро (`infra/cad-kernel/server.py`):**
  - В `_build_shape` тела, участвующие в `boolean` (`boolean_bodies`), освобождены от искусственной раскладки по `Y`.
  - `_placement_matrix` поддерживает и `{position_mm, axis, angle_deg}`, и локальный кадр `{origin, axis, ref}` (через `_feature_frame_matrix`), и fail-closed возвращает `422`, если не задан ни один из них.
  - В `backend/scripts/cad_kernel_smoke.py` добавлены две живые проверки (всего `54/54 passed`).
- **Конструктор (`backend/app/ai/cad_api_constructor/builder.py`):**
  - Добавлены 5 CSG-методов в глобальных координатах со строгим порядком выполнения `fuse`/`cut`: `cylinder`, `cone`, `box`, `revolve`, `prism` (`XY -> +Z`, `YZ -> +X`, `XZ -> -Y`, поддержка `centered=True`).
  - Запрещён `cut` до создания базового тела.
  - Введена защита порядка (`_fuse_targets`, `_boolean_targets`): локальные операции (`hole`, `groove`, `keyway`, `pocket`, `chamfer`, `fillet`, `boss`, `rib`, `shell`) после объединения/булевой операции отклоняются с действенной подсказкой перейти на CSG `op="cut"` (`thread` разрешён всегда).
  - В `_SafeAstEvaluator` добавлены подсказки: похожие методы (`difflib`), явная подсказка по `Placement`/`Vector`/`Part`/`FreeCAD`, и реальная сигнатура `inspect.signature` при `TypeError`.
- **Пайплайн и аудит (`pipeline.py`, `inspection.py`, `cad_trace.py`):**
  - `_cad_thinking_enabled()` теперь уважает `ai_config.cad_thinking -> task_routing.thinking -> True`; синтез, ремонт и аудит всегда идут с рассуждением (`max_tokens`: 16384 / 12288 / 12288; таймауты: 300 / 240 / 240 с; `budget_s=600`; проверено, что `ProviderKind.STRATA` имеет httpx `timeout_seconds=600.0`).
  - Обзорное изображение поднято до `2048 px`, панель аудита — до `2400 × 1200 px`, до 2 раундов визуального аудита.
  - Полностью убраны литералы `detal_126` из всех промптов (закрыто тест-стражем) и требование выдумывать PMI.
  - Проброшен `digitization_type` из `cad_trace.py` в `run_cad_api_pipeline`.
  - `extracted_labels` собираются строго из ответов VLM (`_collect_vlm_labels`), без пиксельных координат и JSON паспорта; исправлен перенос строки в регулярках.
  - Добавлены `degraded` и `review_reasons` (пробрасываются в `build_status="preview_review_required"` и `blockers`), логирование `_model_output` на всех этапах VLM, и честная подпись в `views.sheet_direct`.
- **Тесты:** `55 passed` в `test_cad_api_constructor.py` + `test_cad_body_placement.py` + `test_cad_digitization_type.py`; `ruff check` и `ruff format --check` чистые.
  *Примечание:* тест `test_cad_thinking_enabled_defaults_false_without_import_error` заменён на `test_cad_thinking_enabled_respects_config_and_routing`, закрепляющий новый приоритет `ai_config -> task_routing -> True`.

---

## 4. Сравнение на корпусе из 13 чертежей (`baseline` vs `after`)

Харнесс: `backend/scripts/cad_api_corpus_eval.py`, корпус: 13 чертежей (валы, шпиндель, втулка, фланец, планка, крышка, шестерня, два литых корпуса, сварной кронштейн).  
- **Baseline (до правок):** `12/13 ok`, `src1` упал (`4× Unknown method/attribute 'Placement'`).
- **After (после пакета A+):** **`13/13 ok` (100%)**, `0` меток `> 1500` из пиксельных координат, среднее время `146,7 с/файл` (ни один файл не упёрся в бюджет `600 с`).

| Чертёж | Baseline: ok / габариты (мм) / покрытие | After: ok / габариты (мм) / покрытие | Изменение |
| --- | --- | --- | --- |
| `bearing_housing_section` | yes · `200×200×613` · `47.1%` | yes · `200×200×80` · **`93.8%`** | убрано раздутие длины, покрытие +46.7 п.п. |
| `detal_126` | yes · `102×102×470` · `53.9%` | yes · `102×102×470` · **`66.3%`** (`degraded`) | покрытие +12.4 п.п., честный флаг по резьбе `M54,5×2` |
| `flange_detail` | yes · `560×560×20` · `28.6%` | yes · `560×560×20` · **`72.7%`** | покрытие +44.1 п.п. |
| `part_01_shaft_wikimedia` | yes · `42×42×182` · `56.0%` | yes · `42×42×182` · **`81.8%`** (`degraded`) | покрытие +25.8 п.п. |
| `part_02_val_gost` | yes · `45×45×58` · `31.1%` | yes · `60×60×58` · **`44.0%`** | найден фланец `Ø60`, покрытие +12.9 п.п. |
| `part_03_vtulka_gost` | yes · `57×57×24` · `44.4%` | yes · `55×55×20` · **`45.8%`** | стабильно, без деградации |
| `part_04_planka_gost` | yes · `100×102×3` · `35.7%` | yes · `90×100×3` · **`50.0%`** (`degraded`) | покрытие +14.3 п.п. |
| `part_05_krishka_gost` | yes · `50×50×62` · `3.8%` | yes · `115×65×70` · **`55.8%`** (`degraded`) | реальная 3D-крышка вместо трубки, +52.0 п.п. |
| `part_06_gear_gost` | yes · `46×46×15` · `22.0%` | yes · `46×46×15` · **`88.2%`** (`degraded`) | покрытие +66.2 п.п. |
| `part_07_korpus_gost` | yes · `92×56×160` · `35.2%` | yes · `125×74×72` · **`81.0%`** | реальный 3D-корпус, покрытие +45.8 п.п. |
| `shaft_detail` | yes · `50×50×1003` · `35.5%` | yes · `50×50×840` · **`66.7%`** | убрана ошибка цепи длин, +31.2 п.п. |
| `src1` («Корпус», 2.2 кг) | **NO** (`4× Placement`) | **yes** · `108×64×215` · `V=353 254` · **`70.8%`** | переход из падения в 3D-корпус (объём 1.16× от расчётных `305 556 мм³`) |
| `welded_bracket` | yes · `600×120×10` · `4.2%` | yes · `600×60×380` · **`36.4%`** | 3D-кронштейн вместо плоской полосы, +32.2 п.п. |

---

## 5. Оставшиеся риски и рекомендация (пакет B — на решение владельца)

1. **Сложные литые корпуса и пространственная стыковка узлов:** на `src1` модель собрала 3D-корпус с патрубками, резьбами и массой в допуске, но визуальный аудит показывает смещение нижнего монтажного уха относительно корпуса и исходный поворот листа на панели сравнения.
2. **Ограничения промежуточного DSL `CadBuilder`:** на сложных деталях модель периодически пытается вызывать методы вроде `add_dimension` / `set_dimensions` или упирается в `Mechanical STEP reopen failed` на нетривиальных пересечениях до исправления.
3. **Рекомендация — пакет B (на решение владельца):**  
   Для выхода на уровень качества «как на ПК через MCP + FreeCAD/SolidWorks» целесообразно внедрить итеративный контур **нативного FreeCAD Python в изолированной песочнице** (отдельный контейнер по образцу `infra/cad-code-runner`: `network: none`, RO-корень, non-root, жёсткий лимит памяти/CPU/времени) с пошаговой визуальной обратной связью (рендер проекций после каждого шага) и новым базовым типом фичи `brep` в `cad-kernel`, чтобы сохранить полную совместимость с EMG, редактором `/cad/[id]/editor` и построением 2D-листа ЕСКД.

---

## Пакет B — Нативный движок FreeCAD `Part` Python (`cad_native`) и песочница `cad-freecad-runner`

### 1. Архитектура
Реализован второй 3D-движок **`cad_native`** рядом с `cad_api` (`cad_api` сохранён как движок по умолчанию и для режима `auto`):
- **`infra/cad-freecad-runner/`** (`Dockerfile`, `runner.py`, `harness.py`, `test_runner.py`): изолированный HTTP-сервис на FreeCAD 1.1.4 (порт `8095`), исполняющий сгенерированный VLM чистый Python-скрипт на модуле `Part` и возвращающий сжатый `zlib + base64` B-Rep одного связного валидного твёрдого тела (`result.Solids`) вместе с точными геометрическими измерениями (`bbox`, `volume_mm3`, `area_mm2`, `faces`, `edges`, `cylinder_diameters_mm`, `inner_cylinder_diameters_mm`, `planar_levels_mm`) и метаданными `PART`/`PMI`.
- **Базовый признак `brep`**: добавлен в `infra/cad-kernel/server.py` (`Feature.kind`, `_brep_base`, `_build_shape`, `_build_one_body`), `backend/app/ai/cad_ir/feature_tree.py` (`Feature3D.kind`), `pipeline.py`, `builder.py`, `cad_trace.py` и UI-карты редактора (`FeatureTreePanel.tsx`, `emg-tree.ts`). Это позволяет всему downstream-контуру (`/compile` → STEP/STL/IGES/FCStd/topology, `/project`, `/drawing`, `build_sheet_from_solid`, EMG и 3D-редактор) работать с результатом `cad_native` без изменений.
- **Хранение B-Rep по ссылке (`brep_ref`)**: инлайн-строка `brep_zlib_b64` **никогда** не сохраняется в Postgres или EMG. В `_run_cad_native_method` (`backend/app/tasks/cad_trace.py`) сырой B-Rep загружается в MinIO (`image-gen/<owner>/<id>_cad_native.brep`), а в `solid_3d.feature_tree` и EMG записывается только `brep_ref = {"path": ..., "sha256": ...}`. Перед вызовом `cad-kernel` клиент `backend/app/services/cad_kernel.py` (`_kernel_candidate_json`) подгружает B-Rep из MinIO, проверяет SHA-256 и кэширует сжатый payload в 16-элементном LRU-кэше.
- **Итеративный контур (`backend/app/ai/cad_native/`)**: общий этап чтения листа `read_drawing_sheet` (из `cad_api_constructor/pipeline.py`) → синтез нативного FreeCAD `Part`-скрипта → выполнение в `cad-freecad-runner` + компиляция на `cad-kernel` (до 4 циклов автоисправления по traceback/отказу ядра) → визуальная сверка ортогональных проекций VLM с thinking (до 3 раундов) с сохранением сборки с лучшим скором (`compute_hard_discrepancies` + `_envelope_penalty`).
- **UI**: на `/cad` в выпадающем списке 3D-движка добавлен пункт `FreeCAD Python (нативный, ИИ-скрипт)` (`cad_native`), а `ViewsReadingPanel.tsx` отображает отчёт, покрытие размеров, код скрипта и оверлей проекций для обоих движков.

### 2. Модель безопасности `cad-freecad-runner`
Песочница защищена на нескольких независимых уровнях (подтверждено живыми проверками):
1. **gVisor (`runtime: runsc`)**: контейнер `infra-cad-freecad-runner-1` успешно запущен и работает под `runsc` с `read_only: true`, `tmpfs /tmp:size=256m,mode=1777`, `no-new-privileges:true`, `mem_limit: 2g`, `cpus: 2.0`, `pids_limit: 128`, non-root пользователем `cadrunner` (uid `10002`).
2. **Внутренняя сеть `freecad_sandbox` (`internal: true`)**: к ней подключены только `cad-freecad-runner`, `backend` и `celery-worker`. Изнутри `cad-freecad-runner` нет доступа ни к интернету, ни к Postgres/Redis/MinIO/Qdrant (проверено: `http://minio:9000` → `URLError: Temporary failure in name resolution`).
3. **AST-гейт (`_ast_gate`)**: до запуска подпроцесса разрешены только импорты `FreeCAD`, `Part`, `math`; запрещены любые `_`-атрибуты, `__`-имена, `eval`/`exec`/`compile`/`open`/`getattr`/`setattr`/`__import__` и файловые/конфигурационные методы FreeCAD (`openDocument`, `export*`, `read`, `write`, `ParamGet` и др.).
4. **Изоляция подпроцесса (`harness.py`)**: ограниченный `__builtins__` с `_safe_import`, `RLIMIT_CPU`, `RLIMIT_FSIZE=64MB`, `RLIMIT_NOFILE=64` (`RLIMIT_AS` не задаётся из-за виртуального резервирования OCCT — память ограничивает cgroup `2g`), `start_new_session=True` и `os.killpg(..., SIGKILL)` при таймауте (`while True: pass` с `timeout_s=5` завершается за `5.09 с`).
5. **Ограничения на стороне `cad-kernel`**: `_brep_base` ограничивает `brep_zlib_b64` до 16 МБ, распакованный B-Rep до 128 МБ, проверяет `brep_ref.sha256` и валидность ровно одного твёрдого тела (`Volume > 0`).

### 3. Верификация и сравнение на корпусе из 13 чертежей (`cad_api (after)` vs `cad_native (native)`)
- **Юнит-тесты**: `72 passed` (`test_cad_api_constructor.py`, `test_cad_native.py`, `test_feature_kind_boundary.py`, `test_cad_body_placement.py`, `test_cad_digitization_type.py`, `infra/cad-freecad-runner/test_runner.py`).
- **Фронтенд**: `tsc --noEmit`, `eslint` (0 ошибок), `vitest run` (`28 files / 164 tests passed`).
- **Живые проверки**: `cad_kernel_smoke.py` — `55/55 passed` (включая `_check_brep_base`: `cad-freecad-runner` → `/compile`, `/project`, `/drawing`); живой probe MinIO `brep_ref` → `compile_candidate` → `build_sheet_from_solid` — PASS (`valid=True`, `sheet_entities=8`); враждебные скрипты (`import os`, `open`, `().__class__`, `App.openDocument`, `getattr(Part, 'read')`, бесконечный цикл) — 100% заблокированы.
- **E2E HTTP API**: не запускался отдельно (эндпоинты за SSO Authentik); сквозная цепочка `cad_trace` + MinIO `brep_ref` + `build_sheet_from_solid` проверена напрямую в prod-контейнере.

| Чертёж (`stem`) | `cad_api (after)` ok | `cad_api` время | `cad_api` габариты (мм) | `cad_api` cov | `cad_api` deg | `cad_native` ok | `cad_native` время | `cad_native` габариты (мм) | `cad_native` cov | `cad_native` deg |
| --- | --- | ---: | --- | ---: | --- | --- | ---: | --- | ---: | --- |
| `bearing_housing_section` | yes | 108.8 с | 200.0×199.9×80.0 | 93.8% | no | yes | 207.0 с | 200.0×199.9×200.0 | 53.8% | no |
| `detal_126` | yes | 287.5 с | 102.0×102.0×470.0 | 66.3% | yes | yes | 241.9 с | 102.0×102.0×470.0 | 63.2% | **no** |
| `flange_detail` | yes | 33.8 с | 560.0×560.0×20.0 | 72.7% | no | yes | 35.3 с | 560.0×560.0×20.0 | 63.6% | no |
| `part_01_shaft_wikimedia` | yes | 167.7 с | 42.0×42.0×182.0 | 81.8% | yes | yes | 225.0 с | 42.0×42.0×186.5 | **83.6%** | yes |
| `part_02_val_gost` | yes | 168.5 с | 60.0×60.0×58.0 | 44.0% | no | yes | 195.4 с | 45.0×45.0×58.0 | **63.0%** | yes |
| `part_03_vtulka_gost` | yes | 88.5 с | 55.0×55.0×20.0 | 45.8% | no | yes | 187.3 с | 55.0×55.0×24.0 | **61.8%** | yes |
| `part_04_planka_gost` | yes | 107.0 с | 90.0×100.0×3.0 | 50.0% | yes | yes | **95.2 с** | 90.0×100.0×3.0 | **62.5%** | **no** |
| `part_05_krishka_gost` | yes | 117.5 с | 115.0×65.0×70.0 | 55.8% | yes | yes | 163.4 с | 115.0×65.0×70.0 | **81.4%** | **no** |
| `part_06_gear_gost` | yes | 155.2 с | 46.0×46.0×15.0 | 88.2% | yes | yes | 186.5 с | 46.0×46.0×15.0 | 78.9% | yes |
| `part_07_korpus_gost` | yes | 213.6 с | 125.0×74.0×72.0 | 81.0% | no | yes | 217.2 с | 125.0×50.0×70.0 | **87.9%** | no |
| `shaft_detail` | yes | 102.6 с | 50.0×50.0×840.0 | 66.7% | no | yes | **80.2 с** | 50.0×50.0×840.0 | **80.0%** | no |
| `src1` | yes | 137.6 с | 108.0×64.0×215.0 | 70.8% | no | yes | 253.6 с | 215.0×80.0×138.0 | **86.9%** | no |
| `welded_bracket` | yes | 218.5 с | 600.0×60.0×380.0 | 36.4% | no | yes | **192.1 с** | 600.0×20.0×380.0 | 36.4% | no |
| **Итого / Среднее** | **13/13** | **146.7 с** | — | **65.6%** | **5/13** | **13/13** | **175.4 с** | — | **69.5%** | **4/13** |

### 4. Выводы: когда какой движок сильнее
- **`cad_native` (`FreeCAD Part` Python)** заметно выигрывает на **корпусных, литых, крышечных и сложных многоосевых деталях**, где свободный OpenCascade (`Part.Wire`/`Face.extrude`, произвольные булевы `fuse`/`cut`, `makeCone`, дуги) снимает ограничения параметрического DSL: `src1` (`70.8% → 86.9%`), `part_05_krishka_gost` (`55.8% degraded → 81.4% clean`), `part_07_korpus_gost` (`81.0% → 87.9%`), `part_04_planka_gost` (`50.0% degraded → 62.5% clean`), а также убирает `degraded` на сложном шпинделе `detal_126` (`102.0×102.0×470.0 мм`).
- **`cad_api` (`CadBuilder`)** остаётся предпочтительным по умолчанию для **стандартных тел вращения, фланцев и зубчатых колёс** (`flange_detail`, `part_06_gear_gost`, `bearing_housing_section`): он быстрее (~147 с против ~175 с), имеет встроенные ГОСТ-примитивы (зубья, шлицы, шпонки, резьбы с локализацией) и выдаёт **полностью редактируемое параметрическое дерево операций** в 3D-редакторе (тогда как `cad_native` хранит единое базовое тело `brep`, поверх которого можно добавлять новые операции).
