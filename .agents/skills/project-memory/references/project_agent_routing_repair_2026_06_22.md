---
name: project_agent_routing_repair_2026_06_22
description: Ремонт LLM-роутинга агента — таблицы счетов + деградация при Qwopus (2026-06-22)
metadata: 
  node_type: memory
  type: project
  originSessionId: 4c8015dd-19d7-44eb-89a7-04e4c17df186
---

Жалоба: «с таблицами плохо, агент отупел». Корни (не последний коммит — он лишь рейминг AI-DOCS→Света):

1. **Qwopus3.6:27b плохо держит strict JSON-schema** (ключ `qwen3_6_27b_qwopus_ollama`, provider_model `fredrezones55/Qwopus3.6:27b`). Это reasoning-модель; на роутере `TurnDecision` отдаёт YAML/`<think>` вместо JSON → парс падает → ход уходит в `safe_default → chat`, таблица теряется. Фикс: `turn_router.lenient_parse_decision` теперь вырезает `<think>` и использует жадный `structured_output.extract_json_from_text` вместо нежадного `\{.*?\}` (тот рвал вложенные `recommended`/`entities`).

2. **`router.py:run` — `preferred_model` перекрывал task_routing БЕЗ отката.** Турн-роутер всегда шлёт `preferred_model=BuiltinAgentConfig.fast_model/orchestrator_model` (это ОТДЕЛЬНАЯ настройка от GUI `/settings/models`→task_routing). Если эта модель мертва/не резолвится — падал весь ход. Фикс: `candidates = [preferred, *routing.models]` (dedup) + per-candidate `try/except KeyError/ValueError → continue` (confidentiality-политика всё ещё жёсткий стоп). Теперь task_routing = safety-net.

3. **`_decision_to_plan` жёстко слал любой workspace-ход в `agent:spec-table`** → спец-таблицы счетов (`invoice-items-grouped`, `invoice-items-by-supplier`, `invoices`) были недостижимы в LLM-first пути = «нет табличного режима для счетов». Фикс: новый `_resolve_workspace_canvas(content)` (переиспользует `_match_intent_route`/`_is_supplier_grouping_request`/`_extract_supplier_name`/`_fallback_canvas_id`), fallback на spec-table. Это выбор canvas-шаблона, НЕ keyword-intent-роутинг.

4. **Деградация сломалась:** `_decide_turn` при отказе LLM возвращал `safe_default` (chat-специалист) вместо эвристического планировщика. Тесты (`test_orchestrator_loads_role_context_and_flags_degraded`, `test_semantic_audit…` docstring) ЯВНО ждут `plan_source="heuristic"/degraded=True`. Восстановил: `self._route_unavailable` (decision is None) → `_run_heuristic_degraded` → `_plan_turn`. Эвристика бежит ТОЛЬКО при отказе LLM, не в hot-path (пользователь ругал её именно как основной путь — [[project_agent_refactor_2026_06_19]]).

Тесты орхестратора были СЛОМАНЫ на main (9 fail) ещё до правок — устаревший `FakeExecutor` (нет `set_workspace_expected`/`request_confirmation`) + старый keyword-контракт. Все 111 агентских тестов зелёные. Не коммичено.

Связь: [[project_spec_tables]], [[project_context_architecture_2026_06_13]], [[project_model_apex_2026_06]].
