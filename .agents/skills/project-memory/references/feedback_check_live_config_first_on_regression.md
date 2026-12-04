---
name: feedback-check-live-config-first-on-regression
description: Регрессия живого прогона — сначала сравнить перенесённую из боя настройку (setup_digest, system_prompt), потом бисектить код
metadata:
  type: feedback
---

При регрессии E52 между прогонами сначала сравнивать `model.setup_digest` в jsonl и живую настройку агента (`get_builtin_agent_config()`, особенно `system_prompt`, заменяющий весь base.md), и только потом пробы с откатом кода/промптов.

**Why:** 2026-10-21/23 два дня ушло на пробы p1/p2/h12 (память, base.md), а причиной было одобренное по ошибке защищённое предложение в бою — мир переносит настройку из боя, поэтому пробы повторяли тот же дефект. Отличающийся setup_digest был виден в первой же строке jsonl.

**How to apply:** см. [[project-memory-reranker-cpu-2026-10-20]]; журнал решений — `agent_config_proposals` + `audit_logs` (с 881b86af).
