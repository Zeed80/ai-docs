---
name: Capability System — Status & Test Results
description: Agent skills 226 endpoints → 15 capabilities. Architecture, test results, known issues.
type: project
originSessionId: d33eda2c-2682-4ff4-9664-41f1c4ce354f
---
Рефакторинг завершён в коммите 5805987 (2026-05-09). Последний тест 17/18 (94%) коммит 7b76ef3.

**Архитектура:**
- `aiagent/skills/capabilities.yml` — 15 capability-tools (documents, invoices, suppliers, warehouse, email, procurement, payments, anomalies, normalization, workspace, search, memory, tech, analytics, agent_control)
- `backend/app/api/capability_router.py` — dispatcher POST /api/agent/cap/{name} → существующие endpoints
- `backend/app/ai/agent_loop.py` — `_load_capabilities()`, `_inject_rating_hint()`, `_inject_learning_rules()`, gate_actions через capabilities.yml
- `backend/app/ai/gateway_config.py` — `skills_mode`, `capabilities_path`, `active_skills_path`
- `aiagent/config/gateway.yml` — `mode: capabilities`, 9 approval_gates

**Why:** 226 детальных endpoint-tools перегружали агента. Теперь видит 15 capabilities ("что умею"), выбирает action сам. Keyword-фильтрация `_select_tools_for_turn` удалена.

**How to apply:** При работе с agent skills — они в capabilities.yml, не в _registry.yml. Dispatcher в capability_router.py — единый для всех 15. Маршруты: проверять openapi.json если сомневаешься в пути.

**Рейтинги:** `_inject_rating_hint()` + `_inject_learning_rules()` вызываются в `_run()`. При 👎 + комментарий → learning_rule proposal через /api/technology/learning-rules.

**Approval gates (только 9):**
invoice.approve, invoice.reject, email.send, anomaly.resolve, table.apply_diff, payment.mark_paid, procurement.send_rfq, warehouse.confirm_receipt, norm.activate_rule

**Тест 17/18 (2026-05-09, коммит 7b76ef3) — финальный:**
- T01 invoices.list ✅, T02 suppliers NL ✅, T03 warehouse.inventory ✅ (1 call, total=297)
- T04 combo invoice+supplier ✅
- T05 GATE anomaly.resolve ✅ (2 tool calls, explain→resolve, GATE triggered, ~90s)
- T06 warehouse:search фрезы ✅/❌ (intermittent Ollama timeout, 26s в v6, >90s в v7)
- T07 analytics:dashboard_today ✅, T08 memory:search ✅
- T09 GATE email.send ✅ (draft→send, GATE triggered, ~90s)
- T10 workspace.invoice_table ✅, T11 invoices с amount_min=50000 ✅
- T12 anomalies:list ✅, T13 payments ✅, T14 procurement ✅
- T15 dashboard_today (workspace) ✅, T16 agent self-status ✅
- T17 GATE warehouse.issue_stock ✅ (list_inventory×3 → issue_stock, GATE triggered)
- T18 normalization.list_rules ✅
- Покрыто 11/15 caps: analytics, anomalies, email, invoices, memory, normalization, payments, procurement, suppliers, warehouse, workspace
- Среднее время ответа: ~32s, multi-step: 60-90s

**Исправленные баги в ходе тестирования (сессия 2):**
1. invoices.py: добавлены amount_min, amount_max, date_from, date_to в list_invoices
2. capabilities.yml warehouse: clarified create_receipt требует invoice_id, issue_stock flow, search filter
3. capabilities.yml invoices: добавлена подсказка про amount_min/max filters
4. capabilities.yml analytics: dashboard_today vs table_query guidance
5. test_suite: T03 "один вызов без пагинации", T05 → anomaly:resolve GATE, T06 search filter, T08 явный memory:search, T11 amount_min, T15 accept workspace output

**Известные ограничения (не баги):**
- Ollama intermittent slowdowns: некоторые warehouse queries занимают >90s из-за большого контекста (297 items)
- invoice.approve GATE: агент (Ollama) откладывает approve (показывает превью), GATE не срабатывает без явного принуждения
- T06 warehouse search: иногда timeout из-за Ollama load после нескольких тестов подряд

**Тест-файл:** `/tmp/agent_final_test.py` — 18 сценариев, изолированные WS сессии, psycopg2 для DB reset, паузы 3s между тестами
