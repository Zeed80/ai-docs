---
name: project_sequential_pipeline_confidence
description: "Последовательная GPU-очередь, пользовательский порог авто-утверждения, значимые поля, фикс идемпотентности process_approved (2026-06-06)"
metadata: 
  node_type: memory
  type: project
  originSessionId: dd14967c-8dfa-4d1a-a608-32696eda6755
---

Сессия 2026-06-06 (Opus 4.8): аудит и доработка обработки счетов под цели — точность, строгая последовательность, минимум ручного труда.

**Ollama** обновлена 0.21.2 → 0.30.6 (внешний systemd-сервис на сервере, `OLLAMA_URL=http://host-gateway:11434`; `NUM_PARALLEL=1`, `MAX_LOADED_MODELS=1`). Модели целы; `qwen3.5:9b` на text-layer PDF даёт conf=1.0 (12/12 валидаторов), ~7с/док. Scan/JPG требует vision-модели — `qwen3.5:9b` текстовая, не делает OCR картинок.

**Аудит выявил (и исправлено):**
1. Параллельная обработка: `celery_app.py` `worker_concurrency=1` переопределялся docker `-c 4`. → Выделена очередь `gpu` (классиф./extract/verify/embed/drawing) + отдельный воркер `celery-worker-gpu -c 1 -Q gpu`; io-воркер `-c 4` без gpu. Маршруты в `celery_app.py task_routes` (специфичные имена ДО глоба `extraction.*`). Подтверждено логами: задачи строго встык, без наложения.
2. Порог достоверности не был реализован (хардкод 0.95). → `auto_approve_confidence_threshold` (+ `auto_verify_enabled`) в `ai_settings.py` `_DEFAULT_CONFIG`/`ConfigUpdate`; UI-контрол в `settings/page.tsx` вкладка "data".
3. Авто-верификация была off по умолчанию (`Query(False)`). → глобальный флаг `auto_verify_enabled=True`; `extract_invoice` берёт per-upload флаг или глобальный.
4. Бинарное решение. → `significant_fields_confidence()` в `confidence.py` (суммы/товары построчно/реквизиты ИНН-БИК-счета; адрес/телефон/notes исключены). `auto_verify_document` переписан: gate = чексуммы OK + mandatory present + нет значимых полей < порога; иначе needs_review + `metadata.low_confidence_significant`. `_UNVERIFIABLE` 0.9→0.95, дата 0.92→0.96 (чтобы чисто прочитанные значимые поля проходили дефолт 0.95).
5. Двойная векторизация: embed вызывался и в `extract_invoice`, и в `process_approved_document`. → убран из extract; только на approve.
6. **Фикс идемпотентности `process_approved_document`** (extraction.py ~1526): повторная обработка падала на FK. Перед удалением Invoice: null `warehouse_receipt_lines.invoice_line_id`, null `warehouse_receipts.invoice_id`, null `price_history_entries.invoice_id`, delete `payment_schedules`, затем delete InvoiceLine+Invoice.

`gpu_lock.py` — Redis single-flight (страховка; первичная гарантия — `-c 1`). Все GPU-вызовы обёрнуты `gpu_single_flight()`.

Стек — **prod** (`COMPOSE_PROD`, без mount исходников → код запекается, нужен `docker compose ... up -d --build`). API под глобальной auth — для live-проверок звать функции внутри контейнера (`docker exec infra-backend-1 python3`).

**Новые тесты:** `test_confidence_threshold_gate.py` (6), `test_gpu_queue_routing.py` (9) — зелёные; `test_sequential_pipeline_live.py` (skip без `LIVE_STACK=1`). Старые тесты не ловили проблемы из-за `CELERY_TASK_ALWAYS_EAGER` (синхронно, моки `.delay()`).

**OCR think:false фикс (крупный):** `_ollama_vision_ocr` (extraction.py ~750) не отключал thinking → `qwen3.5:9b` (думающая, НО мультимодальная — грузится с `--mmproj`) тратила весь бюджет на reasoning и возвращала пусто за ~300с (`ocr_model_empty_try_next`), затем retry. Добавил `"think": False` + `num_predict: 8192`. Результат на JPG-скане: **328с → 13.3с (25×)** и точнее (ИНН 10 цифр вместо искажённых 9). `generate_json` (ollama_client.py) think:false уже имел. OCR маршрутизирован на `qwen3.5:9b` (model_ocr).

**TurboQuant (Google) НЕ работает здесь:** Ollama 0.30.6 на RTX 3090/CUDA — ggml `llama-server` отклоняет `--cache-type-k tq4` (`Unsupported cache type`); машинерия `mlx_hadamard_transform` только для MLX-движка (Apple). Применение `OLLAMA_KV_CACHE_TYPE=tq4` ломало загрузку моделей → откатил на `q4_0` в `/etc/systemd/system/ollama.service.d/override.conf`. Ollama-конфиг: `OLLAMA_NUM_PARALLEL=1`, `MAX_LOADED_MODELS=1`, `FLASH_ATTENTION=1`, `KEEP_ALIVE=10m`, ctx 32768.

Разновидности памяти на approve: chunks (DocumentChunk, ~3/док) + KnowledgeNode/Edge (граф) + Qdrant вектор (через embed_document). `MemoryEmbeddingRecord` пишется ТОЛЬКО memory-API (memory.py), не пайплайном. `MemoryFact` (episodic/pinned) — только чат/agent. Мои правки память не регрессировали.

Live-подтверждено: 3 счёта авто-утверждены (sig_conf 0.97–0.98 ≥ 0.95), строго последовательно (логи gpu: received только после succeeded).

**Скиллы агента (capability_router.py + aiagent/skills/capabilities.yml — смонтирован, live):** добавлены actions: documents.queue (GET /api/documents/workspace), documents.processing_status (GET .../management), documents.reprocess (POST .../classify); agent_control.ai_config_get (GET /api/ai/config), agent_control.ai_config_set (PATCH — gate_actions, требует подтверждения). Агент читает порог/очередь, меняет порог/auto_verify по инструкции. agent_loop.py энфорсит gate_actions из capabilities.yml.

**Frontend:** settings/page.tsx вкладка "data" — карточка порога+тумблер (handleSaveAutoApprove→PATCH /api/ai/config); documents/[id]/review — баннер low_confidence_significant с переходом к полю; documents/page.tsx QueuePanel — заголовок «последовательно: что идёт/сколько ждёт» + бейджи ●идёт/ожидает. favicon.ico добавлен в frontend/app/ (был 404).

**SSO 502 fix:** authentik-db был Exited 2 дня, в prod-overlay не имел restart-policy. Поднял + `docker update --restart unless-stopped` + добавил в docker-compose.prod.yml. authorize→302.

**Bulk 152 файла (quality harness, qwen3.5:9b):** micro 0.951, OCR-сканы 0.971, text-layer 0.950, perfect 87/150, no_text=2 (PDF-сканы «ПАЗ Ильич» — пустой OCR в single-image override-пути харнесса; прод-пайплайн OCR постранично через _ocr_pdf_content — отдельно проверить). **Прогон полного сьюта** (правильный способ): внутри backend-контейнера `docker exec -e APP_ENV=development -e AUTH_ENABLED=false infra-backend-1 sh -c 'pip install -q pytest pytest-asyncio pytest-timeout; cd /app && pytest tests -m "not live" --timeout=90 --timeout-method=signal --ignore=tests/test_sequential_pipeline_live.py'`. ВАЖНО: пересоздавать `aiworkspace_test` (DROP/CREATE через psql) перед прогоном — иначе asyncpg InvalidCachedStatementError от прежних concurrent drop/create. APP_ENV=production+AUTH_ENABLED=true (прод-дефолт контейнера) даёт 401/403 → нужен dev+auth off. Итог: **960 passed, 0 failed, 0 errors, 69 skipped** за ~2 мин.

**Закрытые хвосты (2026-06-06):**
1. Bulk no_text=2: баг ХАРНЕССА — в `_MODEL_OVERRIDE`-пути PDF-байты шли в `_preprocess_ocr_page` (ожидает изображение). Прод-путь `_ocr_pdf_content` (постранично fitz→PNG) работает (2423/2235 симв). Фикс харнесса: рендер страниц.
2. Хардненинг `_ollama_vision_ocr`: ретрай и на транзиентную HTTP-ошибку (400/503 при загрузке модели), не только на пустой ответ.
3. Моки `test_builtin_agent_config`/`test_orchestrator`: добавлены kwargs `on_thinking`/`headers`+`**kwargs`.
4. `test_e2e_drawing_to_tp`: skip при отсутствии `docker` CLI (использует docker exec psql).
5. `test_real_invoice_pipeline` vLLM/llamacpp/GPU-budget: skip при недоступном сервере (фикстуры пингуют /v1/models).
6. `test_agent_role_websocket` (все 5 кейсов, pre-existing) — **мигрирован**, не skip. Старый eval моделировал registry/dotted-skill + старый WS-протокол (несовместим с 15-capability dispatcher). Заменён на `tests/ai/test_agent_role_dispatch.py`: драйвит реальный `agent_loop.AgentSession` в прод-режиме capabilities, скриптует `_call_provider_streaming` (последовательность capability+action), записывает фактические `_execute_skill`-диспетчи и `_request_approval`-gate'ы. Проверяет: доступность (capability.action ∈ `capability_router._DISPATCH`), порядок диспетчеризации, корректность gate'ов (из capabilities.yml gate_actions), text+done. `agent_role_cases.json` дополнен полем `expected_dispatch` (capability+action). Старый WS-файл удалён. 5 passed за ~7с. Маппинг ролей: technologist→tech.process_plan_* (gate process_plan_approve), designer→documents.get/memory.search/tech.ntd_*/search.similar/email.draft, norm_setter→tech.learning_* (gate learning_rule_activate), warehouse→tech.bom_*/warehouse.* (gate confirm_receipt), buyer→procurement.send_rfq(gate)/suppliers.*/payments.create_schedule. **Раунд 2 (2026-06-06, та же сессия):**
- **Живая проверка агента** (реальный `AgentSession`, qwen3.5:9b, без моков): типовые запросы → правильные capability+action; новые скиллы `ai_config_get`/`documents.queue` LLM находит и вызывает верно; «сколько счетов» → 1 шаг 8с. Прод-БД может быть пустой — ответы «0 счетов» тогда корректны.
- **Баг агента (чужой, исправлен):** `_run` исчерпывал `max_steps` в режиме tool-calling → `finally` слал только `done` без текста (пустой ответ, напр. «проверь аномалии» 9 шагов). Добавлен `for...else` + `_force_final_answer()` (tool-less финальный вызов LLM или явный fallback). Тест `tests/ai/test_agent_max_steps.py`.
- **conftest тест-режим (эргономика):** `os.environ["APP_ENV"]="test"; ["AUTH_ENABLED"]="false"` форсятся — иначе запуск тестов В ПРОД-КОНТЕЙНЕРЕ давал 401/403 + fail-closed guard. Теперь `make test` работает без ручных флагов. Makefile: `test` исключает live/llamacpp/vllm, добавлен `test-live`.
- **#14 пробел памяти — ИСПРАВЛЕНО:** (1) `embed_document` (embedding.py) теперь индексирует чанки документа в Qdrant (`point_id=f"chunk:{id}"`, `content_type="document_chunk"`) — было только doc-level вектор; (2) `search_similar` (qdrant_store.py) получил параметр `content_types`, а `_search_vector_memory` (memory.py) фильтрует на `["document_chunk","evidence_span"]` — иначе doc-вектора вытесняли чанки из top-k. Верифицировано: memory.search vector=3/chunk=3 (было 0).
- Полный сьют (в контейнере, conftest форсит тест-режим, пересоздавать aiworkspace_test): 965 passed, 0 failed.

Связано: [[project_invoice_extraction_quality]], [[project_downstream_agent_tests]], [[project_document_pipeline_refactor]], [[project_sequential_pipeline_confidence]].
