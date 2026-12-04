---
name: project-agent-refactor-2026-06
description: "Большой рефакторинг агентской системы (2026-06-11) — план в 7 фаз, ключевые решения пользователя"
metadata: 
  node_type: memory
  type: project
  originSessionId: 942c3b12-adbf-46eb-981f-217db10d589a
---

Рефакторинг агентской системы начат 2026-06-11. Утверждённый план: /root/.claude/plans/greedy-percolating-waffle.md.

Решения пользователя: облако (Claude API) для planner/auditor — настраиваемо, дефолт локально; self-learning = декларативные рецепты (основной путь) + Python-кодоген только под человеческим approve и реальной изоляцией; hermes-agent/ и claw-code/ удалить из репо; секретарь объединяется с оркестратором в одного front-агента.

ВСЕ 7 ФАЗ РЕАЛИЗОВАНЫ 2026-06-11/12 (код+тесты): 0 чистка+безопасность (auto-approve кода OFF, freeze _registry.yml, hermes-agent/claw-code удалены в /tmp) → 1 типизированный аудит (backend/app/ai/audit.py, AuditCode) + aux_quality_budget → 2 aiagent/config/routes.yml + route_table.py (canvas_skill_map.json удалён, fast_intent_router=обёртка) → 3 Секретарь=оркестратор (direct flow-status path, 0 LLM) + role scoping в gateway.yml (роли-объекты prompt+capabilities) → 4 RecipeSkill (модель+миграция 20260611_0001, recipes.py, /api/agent/recipes, /settings/recipes UI) → 5 skill-runner контейнер (infra/skill-runner, dynamic_skill_runner=HTTP-прокси, capabilities.generated.yml) → 6 auditor_allow_cloud (protected) + agent.cron_dispatch beat-задача (tasks/agent_cron.py).

Отложено: seed-рецепты (только из реальных успешных прогонов на живом стеке), scoped service-token для skill-runner (сейчас runner без кредов вовсе), AgentTeam-исполнитель (stored-only осознанно). Прод-деплой требует: alembic upgrade head, build skill-runner, rebuild backend/celery.

**Why:** до 5 LLM-вызовов/ход на слабых локальных моделях, control flow через русские подстроки, RCE через in-process исполнение сгенерированного кода.

**How to apply:** при работе с orchestrator.py/agent_loop.py сверяться с планом и статусом фаз в task-листе; не ломать контракт ~20 WS-событий в frontend/lib/agent-ws.ts (только аддитивные изменения).
