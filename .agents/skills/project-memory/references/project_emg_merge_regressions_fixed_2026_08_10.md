---
name: project-emg-merge-regressions-fixed-2026-08-10
description: "Ветка cad-3d-first-redraw (98 коммитов, EMG-граф) слита в main и запушена; 2 регресса в fallback-путях оцифровки починены, стек пересобран и живьём проверен"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-10T15:19:40.257Z
---

Аудит по просьбе пользователя ("покритикуй работу другого специалиста") выявил, что ветка
`cad-3d-first-redraw` (95 коммитов от main, +46k строк) реализует канонический граф
`EngineeringModelGraph` (EMG) — зрелый append-only provenance-граф: closed-union `AssertionValue`,
роль-гварды в `apply_graph_patch` (reader/tracer не могут выставить `constraint_validated`/
`human_approved`), детерминированный `canonical_sha256`, `with_for_update()` + уникальные индексы
на слияние патчей. Формат сам по себе качественный; основная масса тестов (802+ на CAD/EMG-контуре)
была зелёной.

**Найдено и починено (слито в main, закоммичено, запушено origin/main, стек пересобран):**
1. **Главный регресс** — `backend/app/tasks/cad_trace.py`, ветка "solid не построился":
   с первого коммита 3D-first-рефакторинга (`451ac60`, 95 коммитов назад) код сохранял
   прочитанный spec (`_store_failed_reading`), но затем безусловно звал `_fail()` →
   `gen.status=failed`, вместо `done`+`review_required` (контракт из теста
   `test_spec_redraw_with_reader_warning_is_user_reviewable`, который существовал на main ДО
   ветки и всё это время был красным на ветке — просто никто не гонял `tests/ai` целиком).
   Фикс: при неудаче 3D-тела теперь пробуется 2D-фолбэк тем же `draft_from_spec_async`
   (детерминированный `draft_rotation_body`/`draft_prismatic_body`, генеративный — только если
   оба откажутся), результат сохраняется как нормальная `CadIrRevision` с
   `SPEC_READER_UNRESOLVED`; статус — `done`, не `failed`.
2. Второй регресс — `_draft_generative` (тот же файл `spec_vectorize.py`) начал логировать
   `response.model/.usage.latency_ms/.raw` (реальный `AIResponse` их имеет), а тестовый дублёр
   `_FakeResp(text)` в `test_spec_vectorize.py` — нет; `AttributeError` тихо глотался внешним
   `except Exception: pass`. Фикс — только тест (обновлён `_FakeResp` под реальную форму ответа).
3. Рефакторинг: одиночный и пакетный (batch, из незакоммиченной правки специалиста) эндпоинты
   правки assertion в `image_generation.py` дублировали ~140 строк построения
   node/edge/assertion/evidence — вынесено в `_build_human_correction_change` +
   `_apply_compat_spec_update`.

**Метод проверки (важно для следующего раза):** `infra-backend` собирается `build: context:`
(НЕ bind-mount) — живой контейнер крутит код ДО коммита, а не рабочее дерево. Для живой
проверки поднимал ОДНОРАЗОВЫЙ контейнер (`docker run --rm -d --network infra_app -v
.../backend:/app ...`) с env `POSTGRES_HOST=postgres` (алиас в сети `infra_app`,
`POSTGRES_USER=aiworkspace`) и `MINIO_ENDPOINT=minio:9000` — тесты сами резолвят
`aiworkspace_test`/testcontainers (см. `backend/tests/conftest.py`). **ГОЧА, чуть не наделал беды**:
по неосторожности `docker cp` código в ЖИВОЙ `infra-backend-1` (реально обслуживал трафик) —
исправлено `docker compose up -d --force-recreate backend` (сбрасывает writable-слой к образу).
Больше НИКОГДА не эксперименти­ровать в именованном контейнере из compose — только
одноразовые `docker run --rm`.

**celery-worker/celery-worker-gpu/celery-beat — ОТДЕЛЬНЫЕ образы** (тот же Dockerfile/context,
но без `image:` в compose → отдельная сборка от `backend`); `docker compose build backend`
их НЕ трогает. `cad_trace._run` исполняется именно в celery-worker — пересобирать и его тоже,
иначе фикс есть в API-контейнере, а таск-исполнитель всё ещё старый.

**Итог:** main = 243005e, push на `origin/main` сделан, `infra-backend`/`infra-frontend`/
все три celery-сервиса пересобраны и пересозданы, alembic head = `20260809_0002`, live-прогон
115 целевых тестов на пересобранном образе — зелёный.

Связано: [[project-cad-3d-first-redraw-2026-07-28]] (устарела в части "не смержена" —
смержена этой сессией), [[project-cad-kernel-freecad-11-2026-07-26]].
