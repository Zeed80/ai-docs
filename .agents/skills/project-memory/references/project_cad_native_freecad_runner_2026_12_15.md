---
name: CAD API аудит + нативный движок cad_native / cad-freecad-runner (2026-12-15)
description: Пакет A+ (f0f84c69) и Пакет B — второй 3D-движок cad_native (FreeCAD Part Python в песочнице под gVisor), базовый признак brep с хранением в MinIO по brep_ref, сравнение 13 чертежей
type: project
---

# CAD API аудит и нативный движок `cad_native` (2026-12-15)

## Что сделано
- **Пакет A+ (`f0f84c69`)**: аудит `cad_api` (FreeCAD), включение thinking, добавление CSG-примитивов, исправление булевой раскладки в `cad-kernel`, корпусный харнесс `backend/scripts/cad_api_corpus_eval.py`. Результат на 13 чертежах вырос с `12/13` до `13/13`.
- **Пакет B (нативный движок `cad_native`)**:
  - **Песочница `infra/cad-freecad-runner/`** (порт `8095`, FreeCAD `1.1.4`): исполняет сгенерированный VLM чистый Python-скрипт на модуле `Part` и возвращает сжатый `zlib+base64` B-Rep одного связного валидного solid + измерения (`bbox`, объём, площади, грани, диаметры цилиндров и отверстий, уровни плоскостей) + `PART`/`PMI`.
  - **Изоляция**: контейнер работает под **gVisor (`runtime: runsc`)** (проверено вживую с FreeCAD 1.1.4), `read_only: true`, `tmpfs /tmp:size=256m`, `no-new-privileges:true`, uid `10002` (`cadrunner`), `mem_limit: 2g`, `cpus: 2.0`, `pids_limit: 128`, внутренняя сеть `freecad_sandbox` (`internal: true`, подключены только `cad-freecad-runner`, `backend`, `celery-worker`). AST-гейт (`_ast_gate`: только `FreeCAD`/`Part`/`math`, запрещены `_`/`__`, `open`/`eval`/`exec`/`getattr`, файловые методы FreeCAD), ограниченный `__builtins__`, `RLIMIT_CPU`/`FSIZE`/`NOFILE` (без `RLIMIT_AS` из-за виртуального резервирования OCCT), `os.killpg(..., SIGKILL)` по таймауту.
  - **Базовый признак `brep`**: добавлен в `infra/cad-kernel/server.py` (`Feature.kind`, `_brep_base` с лимитами 16/128 МБ и проверкой `sha256`, `_build_shape`, `_build_one_body`) и `backend/app/ai/cad_ir/feature_tree.py` (`Feature3D.kind` — **держать `Literal` синхронно**, контролируется `backend/tests/ai/test_feature_kind_boundary.py`), а также в UI-карты редактора (`FeatureTreePanel.tsx`, `emg-tree.ts`).
  - **Пайплайн `backend/app/ai/cad_native/`**: переиспользует `read_drawing_sheet` и `compute_hard_discrepancies` из `cad_api_constructor/pipeline.py`, до 4 автоисправлений по traceback/ошибке ядра, до 3 раундов визуальной сверки ортогональных проекций VLM с thinking, сохранение лучшего скора.
  - **UI**: выбор `cad_native` («FreeCAD Python (нативный)») на `/cad` и поддержка отчёта/кода/оверлея в `ViewsReadingPanel.tsx`. Режим `auto` по-прежнему ведёт в `cad_api`.

## Ключевой инвариант хранения B-Rep
- **Инлайн `brep_zlib_b64` НИКОГДА не сохранять в Postgres или EMG.**
- В `_run_cad_native_method` (`backend/app/tasks/cad_trace.py`) сырой B-Rep загружается в MinIO (`image-gen/<owner>/<id>_cad_native.brep`), а в `solid_3d.feature_tree` и EMG пишется только `brep_ref = {"path": ..., "sha256": ...}` (проверяется `assert "brep_zlib_b64" not in json.dumps(ft)`).
- `backend/app/services/cad_kernel.py` (`_kernel_candidate_json`) перед отправкой в `cad-kernel` (`/compile`, `/project`, `/drawing`) подгружает B-Rep из MinIO, сверяет `sha256` и кэширует сжатый payload в 16-элементном LRU-кэше.
- Синхронная `candidate_compile_payload` намеренно **не** подставляет кэшированный `brep_zlib_b64` — она формирует детерминированный канонический дайджест `kernel_payload_sha256` для аудита, а содержимое уже зафиксировано через `brep_ref.sha256`.

## Итоги корпуса из 13 чертежей (`cad_api (after)` vs `cad_native (native)`)
- **`cad_api (after)`**: `13/13 ok`, среднее покрытие `65.6%`, `degraded: 5/13`, среднее время `146.7 с/файл`.
- **`cad_native (native)`**: `13/13 ok`, среднее покрытие **`69.5%`** (+3.9 п.п.), `degraded: 4/13`, среднее время `175.4 с/файл`.
- **`cad_native` сильнее** на корпусах, крышках и пластинах: `src1` (`70.8% → 86.9%`), `part_05_krishka_gost` (`55.8% degraded → 81.4% clean`), `part_07_korpus_gost` (`81.0% → 87.9%`), `part_04_planka_gost` (`50.0% degraded → 62.5% clean`), `detal_126` (`degraded → clean`).
- **`cad_api` сильнее** на стандартных фланцах, зубчатых колёсах и `bearing_housing_section` (`93.8%` против `53.8%`), быстрее и выдаёт полностью редактируемое параметрическое дерево операций в 3D-редакторе.
- **Типичные сбои 1-й попытки, которые успешно закрыл repair**: попытка обратиться к `__name__`/`__class__` (отклонено AST-гейтом), 2 несвязных тела (пересобрано в 1 solid), падение процесса без результата.

## Команды и артефакты
- Юнит-тесты: `backend/.venv/bin/python -m pytest backend/tests/ai/test_cad_api_constructor.py backend/tests/ai/test_cad_native.py backend/tests/ai/test_feature_kind_boundary.py backend/tests/ai/test_cad_body_placement.py backend/tests/ai/test_cad_digitization_type.py infra/cad-freecad-runner/test_runner.py -q` (72 passed).
- Smoke ядра (включая `_check_brep_base`): `make cad-kernel-smoke` (55/55 passed).
- Корпусной прогон в контейнере: `python /tmp/cad_api_corpus_eval.py --method cad_native --tag native --out /tmp/cad_api_eval /tmp/cad_corpus/*`.
- Результаты прогонов на хосте: `/tmp/cadaudit/cad_api_eval/{baseline,after,native}`.
- Полный отчёт: `docs/audit-2026-12/09-cad-api-freecad-audit.md`.

## Следующие шаги
- Подробный план доработок для следующей сессии: `docs/audit-2026-12/10-cad-native-next-steps.md`.
- Приоритет P0: живой e2e `cad_native` через `cad_trace` и UI `/cad`, размеры на листе ЕСКД (`_build_compat_spec`), честная метрика покрытия / IoU со STEP, укрепление песочницы (`FORBIDDEN_ATTRS` / allowlist + `make cad-runner-smoke`) и ограничение конкурентности `cad-freecad-runner` (семафор + 429 retry).
