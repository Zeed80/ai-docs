---
name: agent-fixes-2026-05
description: "Полный аудит и исправление агентской системы «Света» — P0/P1/P2 фиксы, май 2026"
metadata: 
  node_type: memory
  type: project
  originSessionId: 45faf447-e031-44b4-a691-6ff01f8759dc
---

Проведён полный аудит и исправление агента «Света». Все изменения в коммитах `2d769a6` и `aafcd00` (ветка main).

**Что исправлено:**

1. `orchestrator.py` — `_plan_turn()` теперь устанавливает `workspace_required=True` при совпадении intent-route с `workspace_required` флагом или при разрешении `canvas_id`; `_is_workspace_request()` расширен ключевыми словами; для tier >= MEDIUM вызывается `_plan_turn_with_model()`.

2. `domain/workspace.py` — Redis persistence вместо in-memory dict. Key: `workspace:blocks`, TTL 24h, fallback in-memory.

3. `middleware/csrf.py` — агент пропускается через CSRF по заголовку `X-Internal-Agent: 1`; в dev-режиме (`auth_enabled=False`) CSRF пропускается полностью.

4. `ai/agent_loop.py` — все internal HTTP calls (execute_skill, _log_action, canvas/publish, memory/search, approvals, direct workspace helpers) теперь передают `X-Internal-Agent: 1`. Без этого заголовка все skill-вызовы возвращали 403 CSRF Forbidden.

5. `api/agent_control_plane.py` — новый endpoint `GET /api/agent/diagnostics` (LLM ping, Redis, workspace block count, последние 5 ошибок).

6. `data/canvas_skill_map.json` — добавлен `workspace_required: true` для invoice/warehouse/general_table routes.

7. `frontend/agent-workspace-blocks.tsx` — 15-секундный polling как fallback к WS-событию.

**Why:** Агент не выводил ничего на рабочий стол из-за комбинации: (a) оркестратор не устанавливал workspace_required, (b) skill-вызовы блокировались CSRF на 403, (c) workspace blocks терялись при рестарте.

**E2E верификация:** WebSocket тест 'покажи список счетов' → workspace.updated → audit.passed → done ✅. Extraction pipeline работает (36с, conf=0.86, 24 поля).

**Текущее состояние DEVPLAN:**
- Эпик 0-1: реализованы
- Эпик 2: extraction pipeline работает, review UI существует (`/frontend/components/review/`), normalization API реализован. IMAP mailboxes не настроены — 'Mailbox not configured'.
- Эпик 3+: в очереди

**How to apply:** При любых изменениях agent_loop.py — проверять, что все internal HTTP calls имеют `X-Internal-Agent: 1`. При деплое Python изменений — `docker compose build backend && docker compose up -d backend` (не просто restart).
