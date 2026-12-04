---
name: model-assignment-lost-on-restart-2026-08-23
description: "Назначение модели через /routing/{task}, reset и пресеты молча терялось при рестарте; qwen3.5:9b вместо 27b для structured_extraction (2026-08-23)"
metadata: 
  node_type: memory
  type: project
  originSessionId: da73ac04-a04d-4bed-964e-7db8b8c0c437
  modified: 2026-08-23T11:56:22.205Z
---

**Дефект (починен):** старт бэкенда восстанавливает Redis-ключ `task_routing`
из Postgres (`model_runtime_store.hydrate_runtime_cache`), а
`save_task_routing` пишет ТОЛЬКО в Redis. Поэтому модель, выбранная через
`PUT /api/local-models/routing/{task}`, `reset` или пресет оборудования, после
`restart backend` молча возвращалась к прежней — в логах ничего.
Долговечен был только путь `/api/providers/assignments`.

Ловилось тяжело: трассировка `_redis_set` молчала (пишет другой модуль своим
кодом), помог `redis-cli monitor` — он показал клиента и сам SET.

Починка: `model_runtime_store.persist_routing_snapshot(db, tasks)` +
вызов из трёх эндпоинтов `local_models_api`. Тест
`test_routing_change_survives_a_restart` падает, если персист убрать.

**Смена модели извлечения:** `structured_extraction` (общий слот для полей
счетов и строк каталогов) переведён на `qwen3.5:9b`. Замер на стенде: счета —
полей 14/22/16/14/11 против 10/7/9/11/12 у qwen3.8:27b, и 27b дважды исказила
имя поставщика; страницы каталога — те же позиции за 25–39 с вместо 75–124 с.

**ГОЧА:** у qwen3.5:9b размышление включено по умолчанию, и весь бюджет
num_predict (4096) уходил в `thinking` — ноль строк ровно за ~57 с на каждой
странице. Слот добавлен в `TASK_DEFAULT_THINKING` как False (тот же дефект уже
был описан для CAD-слотов).

Полезное при отладке: `preferred_model` в `AIRequest` — это КЛЮЧ КАТАЛОГА
(`ollama_qwen3_8_27b_131072`), а не имя модели провайдера; неизвестное значение
молча игнорируется, и замер идёт на назначенной модели.

Связано: [[project_catalog_visual_search_2026_08_23]],
[[feedback_silent_losses_are_the_expensive_bugs]],
[[project_invoice_extraction_quality]].
