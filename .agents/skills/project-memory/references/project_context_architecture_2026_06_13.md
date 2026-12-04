---
name: context-architecture-thin-fat
description: "Thin context + fat storage архитектура агента: TurnVault, eager prune, memory cap, descriptions cap"
metadata: 
  node_type: memory
  type: project
  originSessionId: 94ab274e-0310-4dbb-809c-085fb4c968ac
---

Реализована правильная архитектура управления контекстом (2026-06-13).

**Why:** Без этого при тысячах документов tool results (invoice.list, doc.list) будут дампить десятки тысяч токенов в историю диалога при каждом вызове.

**How to apply:** Понять при новых изменениях агента, что данные живут в Postgres/Qdrant, а контекст — только интенты + ссылки.

## Компоненты:

### TurnVault (`backend/app/ai/turn_vault.py`)
- Результаты > 6000 символов → Redis (TTL 900с)
- История получает compact envelope: 3 preview items + total + vault_ref + note
- Агент пагинирует через `vault` capability (action=get_page)
- Endpoint: `POST /api/agent/cap/vault` (в capability_router.py)
- Capability: добавлена в конец capabilities.yml как `vault`

### Константы agent_loop.py:
- `_MAX_TOOL_RESULT_CHARS`: 10000 → 5000
- `_TOOL_RESULT_SAMPLE_ITEMS`: 15 → 8
- Capability description cap: 1500 → 400 символов

### Eager tool result prune (`_trim_history`):
- `_prune_old_tool_results(keep_last=6)` вызывается после каждого хода (не только при сжатии)
- Заменяет старые tool results заглушкой `[Old tool output cleared...]`
- Бесплатно: никаких LLM вызовов

### Memory context cap (`_load_memory_context`):
- Hits: 20 → 8
- Summary per hit: 1200 → 300 символов
- Total limit: 8000 → 2400 символов

## Оценка экономии на ход:
- Tool results: было 3–5 × 10к = 30–50к символов → теперь 3–5 × 1к (vault envelope) = 3–5к
- Memory context: было 8к → теперь 2.4к
- Capability descriptions: было ~100к токенов в tools JSON → теперь ~40к
- Итого: ~60–70% сокращение input context per LLM call

## Конфиг агента (скорость):
- ВСЕ роли (orchestrator/worker/auditor) = APEX:Compact (35B, 18GB VRAM)
- fast_model: None
- max_history_messages: 12
- max_worker_steps: 5
- max_audit_retries: 0

## КРИТИЧНЫЙ УРОК (2026-06-14): одна модель на одну GPU
GPU = 24GB VRAM. Назначение РАЗНЫХ моделей для ролей (orch=qwen3.5:9b 6.6GB +
worker=APEX 18GB = 24.6GB) НЕ помещается вместе → Ollama выгружает/грузит
модели с диска на КАЖДОМ ходе (orch→worker→auditor = 2-3 перезагрузки по ~18GB)
→ ttft 18-27s, ход 50-116s. Это ХУЖЕ единой модели.
APEX 35B (MoE A3B) = 113 tok/s, qwen3.5:9b = 63 tok/s — APEX и быстрее, и умнее.
ВЫВОД: на одной 24GB GPU держать ОДНУ модель для всех ролей. Разные модели
для ролей оправданы только если ВСЕ помещаются в VRAM одновременно.
Результат возврата на единую APEX: "таблица счетов" 116→25s + стала верной;
"Хоффманн" перестал транслитерироваться в supplier_id.

## ВТОРАЯ причина медленности: pinned-модель ≠ агентская
Pinned (резидентная keep_alive=-1) модель резолвится через task_routing
ORCHESTRATOR_PLANNING (assignment_groups в Redis), НЕ через BuiltinAgentConfig!
Была ministral_3_8b_ollama → грузилась зря, а APEX (которую реально использует
агент) была ephemeral (keep_alive=60s) → выгружалась через 60s простоя →
перезагрузка 18GB на каждом ходе после паузы.
ФИКС: PUT /api/local-models/routing/orchestrator_planning models[0]=
qwen3_6_35b_apex_ollama → pinned=APEX, keep_alive=-1, warm при старте.
Результат: аналитика товаров 48.7→25.2s (нет перезагрузки между ходами).
ВАЖНО: при смене модели агента в BuiltinAgentConfig — синхронно менять
ORCHESTRATOR_PLANNING routing, иначе pinned рассинхронится с реальной моделью.

## Латентность сложных запросов — ОПТИМИЗИРОВАНО (2026-06-14)
Профилировка показала: worker iter=0 = 12.8s (prefill 6.5k ток = 4s + gen) ×
несколько итераций; LLM-план 12s; find_recipe embedding 0.2-7s (Ollama
выгружает qwen3-embedding 4.7GB конкурируя с APEX за VRAM).
ФИКС — проактивное детерминированное выполнение workspace-таблиц:
- `_try_proactive_workspace_execution` (orchestrator): если эвристический план
  даёт canvas из `_PROACTIVE_SAFE_CANVASES` (invoices/suppliers/documents/
  invoice-pivot/invoice-items*), оркестратор выполняет skill напрямую HTTP
  (общий `_execute_workspace_spec`), минуя И LLM-план, И worker. 0 LLM.
- Размещён ПЕРЕД recipe-блоком → табличные запросы не платят embedding.
- spec-table (нужны колонки от LLM) исключён → идёт к worker.
- Гейт: `not has_high_complexity_signal(content)` (model_tier) — "сравни"/
  "проанализируй"/"построй план" идут к worker; "популярнее"/"больше всего"
  (stacked MEDIUM) остаются проактивными. НЕ использовать tier (суммирует
  medium → ложно блокирует аналитику).
- routes.yml: table_build сужен до явных "с колонками"/"платежи"/"остатки";
  "таблицу счетов" перенесён в invoice_list → canvas agent:invoices (safe).
- Убран `_FILTERED_COUNT_SIGNALS` из score_complexity (форсил SMALL→LLM;
  теперь filtered count идёт через status_counts fast-path, low tier).

Результат (с самого старта): таблица счетов 116→0.5s (233×), аналитика
54→0.5s (109×), поиск Хоффманн 27→0.4s (68×), filtered count 10→0.8s (13×),
count fast-path 1.1s. Reasoning ("сравни цены") → worker (корректно).
Тесты: 52 passed.

## Filtered count — ИСПРАВЛЕНО (2026-06-14)
Было: "Сколько счетов ожидают утверждения?" → "Всего счетов: 151" (total).
Фикс: `routes.yml` fast_paths.status_counts (декларативные правила
маркер→status) + `route_table.match_fast_intent` проверяет status_counts
ПЕРЕД entity_counts → FastIntent с filters={status, limit:1}, status в
search_term (cache-ключ per-status). invoice.list поддерживает status-фильтр
и возвращает отфильтрованный total. Маппинг: ожида/на утверждении/на
согласовании→needs_review, утверждён→approved, отклонён→rejected,
оплачен→paid, черновик→draft. Порядок правил различает «ждёт» от «завершено».
Результат: «ожидают утверждения»→0, «утверждённых»→151, «в системе»→151,
все через fast-path 0.8-0.9s (0 LLM). Тесты: test_fast_intent_router 36 passed.
ВАЖНО: в БД сейчас все 151 счёт = approved, needs_review = 0.

## Латентность reasoning «сравни цены товаров» (2026-06-14)
Жалоба: «сравни все пластины у поставщиков по цене» — 399s и на повтор.
Причины: worker уходил в RAG (memory 94s + накопление контекста 227s); рецепт не
писался (>6 шагов); model-планирование висело ~193s (VRAM: recipe-embedding
выгружал APEX → reload 18GB; wait_for(12s) не помогал, ждал reload).
Фиксы (399→54s, ответ корректный — 51 отфильтр. позиция вместо 389):
1. routes.yml: route price-comparison («по цене», «убывания стоимост», «у разных
   поставщик», «сравни цен/стоимост») → table_build → spec_table.
2. orchestrator: для canvas spec-table worker-hint жёстко запрещает memory/search/
   documents.
3. agent_loop: AgentSession.set_excluded_tools(names) — прячет capabilities от
   worker на ход (перекрывает core memory/search); оркестратор ставит
   {memory,search,documents} для spec-table. _tools_for_turn применяет во всех путях.
   FakeExecutor в тестах тоже требует этот метод.
4. orchestrator: SKIP model-планирования для matched-route (intent!=general) —
   canvas+skills уже из routes.yml; plan_source='heuristic_route'. Убрало 193s.
Обычные запросы не задеты (таблица/count/аналитика/поиск 0.9-1.2s).
ОСТАЁТСЯ: worker spec_table на 35B ~50s; глубокий reasoning локально не мгновенен.
