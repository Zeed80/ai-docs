---
name: project-live-verification-2026-06-12
description: "Живая верификация прода 2026-06-12 — найденные баги (event loop в celery, очередь Ollama) и итоги"
metadata: 
  node_type: memory
  type: project
  originSessionId: 942c3b12-adbf-46eb-981f-217db10d589a
---

Полная живая верификация прод-стека 2026-06-12 после рефакторинга агента ([[project-agent-refactor-2026-06]]) и spec-таблиц ([[project-spec-tables]]). Итог: E2E чертёж→ТП 14/14, live LLM-тесты 14/14, extraction quality passed (qwen3.5:9b: text 0.9624, micro 0.9475), полный пользовательский сценарий таблиц в WS-чате работает (LLM строит spec_table; правки 0 LLM за ~15 мс).

Найденные и исправленные баги:
1. **Celery + async engine**: `asyncio.get_event_loop().run_until_complete` в 7 задачах падал «no current event loop»; замена на `asyncio.run` дала «attached to a different loop» (пул кешированного движка привязан к первому loop). Решение: `backend/app/tasks/async_runner.py` — `run_async()` с персистентным loop на процесс воркера. Применять его во ВСЕХ async celery-задачах, трогающих БД.
2. **Очередь Ollama**: хостовый сервис с OLLAMA_MAX_QUEUE=8 зависал с фантомными запросами (503 на /api/embed при пустой GPU); лечится restart; поднято до 64 через drop-in `/etc/systemd/system/ollama.service.d/queue-override.conf` (NUM_PARALLEL=1 сохраняет последовательность).
3. **E2E клиент**: prod Traefik 301→HTTPS с self-signed на localhost — фикстура live_client получила verify=False.
4. **LLM-мусор в spec**: модель шлёт header:true/DESCENDING — добавлены lenient-валидаторы + структурная ошибка вместо 422 (агент самокорректируется).

**Why:** деплой-ловушка — у celery-воркеров СВОИ образы (infra-celery-worker и т.д.): пересборка только backend НЕ обновляет код воркеров.

**How to apply:** при деплое всегда `build backend celery-worker celery-worker-gpu celery-beat`; live-тесты гонять последовательно (GPU одна, параллель даёт таймауты); extraction quality — с `INVOICE_QUALITY_MODEL=qwen3.5:9b`; vllm-server (VLM чертежей) сейчас выключен — drawing_analysis_vlm деградирует штатно.
