---
name: project-epic8-auth-trace
description: "Эпик 8A/B/C — Authentik SSO роль technologist, починка 11 тестов, agent trace система"
metadata: 
  node_type: memory
  type: project
  originSessionId: e231b3ed-aa73-4fdd-a7b0-c0cdf179e928
---

# Эпик 8: Auth + тесты + Agent Trace (2026-05-22)

Коммиты: `b329f1a` (8A), `10826e6` (8B), `7fc3e44` (8C)

## 8A — Authentik SSO: роль technologist

- `backend/app/auth/models.py`: UserRole.technologist + ROLE_PERMISSIONS (technology.*, drawing.*)
- `backend/app/auth/jwt.py`: _groups_to_roles() → "technologists": UserRole.technologist
- `frontend/lib/rbac.ts`: technologist role + permissions (зеркало backend)
- `.env.example`: секция Auth (Authentik SSO) с AUTH_ENABLED=false по умолчанию
- `infra/docker-compose.yml`: AUTHENTIK_BOOTSTRAP_* vars, blueprints volume
- `infra/authentik/blueprints/ai-workspace.yaml`: 6 групп, scope mapping, OAuth2 provider
- 25 новых тестов: test_auth_jwt.py (19) + test_auth_api.py (6)

## 8B — Починка 11 предсуществующих тестов

- `FakeExecutor` в test_orchestrator.py: добавлен `inject_orchestrator_hint`
- `sent[-1] == {"type": "done"}` → `sent[-1]["type"] == "done"` (done event имеет доп. поля)
- `SimpleNamespace` в test_builtin_agent_config.py: добавлен `skills_mode="skills"`
- test_model_registry.py: исправлен fallback_chain для RERANKING
- `backend/data/canvas_skill_map.json`: intent_routing, fallback_canvas_rules, supplier_grouping
- orchestrator._plan_turn: приоритет existing_table > supplier_grouping > fallback_canvas_id

## 8C — Agent Trace

- `backend/app/db/models.py`: ScenarioTrace ORM модель (scenario_traces таблица)
- `backend/app/ai/scenario_runner.py`: per-step timing, step_traces, _persist_trace fire-and-forget
- `backend/app/api/scenarios.py`: GET /api/scenarios/traces (filter+limit, newest-first)
- `backend/migrations/versions/20260522_0001_scenario_traces.py`: CREATE TABLE + 3 индекса
- 13 новых тестов в test_scenario_trace.py

**Why:** Observability — каждый запуск сценария записывается в БД для дебага и мониторинга.
**How to apply:** При дальнейшей работе со сценариями — трейсы уже в БД, можно строить дашборды.
