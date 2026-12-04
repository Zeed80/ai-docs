---
name: project_model_management_refactor
description: "Рефакторинг управления провайдерами/моделями — единый API, 2 группы назначения, решения по ai_config"
metadata: 
  node_type: memory
  type: project
  originSessionId: 2118ac63-668e-497a-b8d6-fde9f04f8274
---

Рефакторинг управления AI-провайдерами и моделями (2026-05-30), ветка main. Цель — убрать «кучу» в управлении.

**Backend консолидация:**
- `/api/llamacpp` роутер УБРАН. Файл переехал `app/api/llamacpp_api.py` → `app/ai/providers/llamacpp_manager.py` (как `vllm_manager.py`) — теперь это внутренний модуль без `APIRouter`, его функции импортирует `local_models_api.py`. Единый публичный API моделей = `/api/local-models`.
- Добавлены `/api/local-models/ollama/pull` (NDJSON stream) и `DELETE /ollama/models/{name}`.
- Новый слой `app/ai/assignment_groups.py` — упрощённое назначение в 2 группы поверх 14 AITask + agent_config: `set_document_group` (vision/text/embedding/rerank слоты → fan-out по задачам), `set_agent_group` (одна модель на все роли + builder). Эндпоинты `/api/local-models/assignment*`.
- ВАЖНО: `set_agent_group` синхронит ORCHESTRATOR_PLANNING+TOOL_CALLING в task_routing, иначе `model_lifecycle` pinned-warmup греет не ту модель.
- ВАЖНО (баг, пойман тестом): для CONFIDENTIAL_TASKS при смене primary надо фильтровать нелокальные ключи из fallback-хвоста — YAML drawing_analysis_vlm содержит cloud-модели в дефолтном chain, а `save_task_routing` их отвергает.

**Решения-отклонения от плана:**
- `agent-config` ОСТАВЛЕН в `/api/ai` (вместе со skills/capabilities), НЕ перенесён. Разделение: `/api/local-models` = модели/провайдеры/маршрутизация/назначение; `/api/ai` = конфиг гейтвея агента.
- `ai_config` НЕ удалён (его читают 6+ модулей: ollama_client, embeddings, memory, extraction, agent_loop, task_routing.migrate). Вместо удаления — `assignment_groups._mirror_ai_config` дозаписывает document-поля при `set_document_group`. Полное удаление ai_config + миграция потребителей на `model_resolver` = задокументированный follow-up (риск для core OCR/embedding).
- `migrate_from_ai_config` расширен: `_LEGACY_KEY_FIELD_TASKS` для embedding_model/reranker_model (они хранят каталожные ключи, без `_provider`-суффикса).

**Frontend:** вкладка «Модели» удалена из `settings/page.tsx` (дубль). Единая страница `/settings/models` (page.tsx) — вкладки: Назначение(NEW, 2 группы), Провайдеры(б.Обзор), Библиотека, Маршрутизация, Параметры, GPU. `loadGgufModels` репойнтнут на `/api/local-models/llamacpp/models`. Остались dead-code warnings (не ошибки) в settings/page.tsx от удаления — опц. чистка.

Тесты: `test_assignment_groups.py` (6) + 2 кейса миграции в `test_task_routing.py`. См. [[project_ml_hub_vllm]], [[project_llamacpp_integration]].
