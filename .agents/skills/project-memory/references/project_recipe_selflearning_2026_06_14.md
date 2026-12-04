---
name: recipe-selflearning-safe-activation
description: "Безопасное самообучение рецептов: пассивная активация, precision-gate, пост-проверка, explainable-replay"
metadata: 
  node_type: memory
  type: project
  originSessionId: 94ab274e-0310-4dbb-809c-085fb4c968ac
---

Доработка self-learning рецептов агента (2026-06-14). Закрыт дедлок активации
draft-рецептов + усилен контроль ложного срабатывания.

**Почему:** Было — 15 draft-рецептов, 0 active. Дедлок: draft→active в record_outcome
после N успешных replay, но replay только для active → draft никогда не
активировался сам. Плюс риск: рецепт срабатывал по косинусной близости и мог
сделать НЕ то, что просил пользователь (нет precision-контроля, нет пост-проверки).

## Компонент 1 — пассивная активация (без shadow двойного прогона)
`recipes.confirm_draft_from_worker(user_text, worker_steps)`:
- после worker-хода, если draft с похожим триггером (score≥REPLAY_SCORE) И worker
  воспроизвёл ТОЧНУЮ последовательность шагов (`steps_match`) → worker_confirmations++
- `_CONFIRM_ACTIVATE_AFTER=2` независимых подтверждений → draft становится active
- бесплатно: использует работу worker, которую он и так делает
- вызывается в `orchestrator._maybe_record_recipe` перед record_candidate
- новое поле `RecipeSkill.worker_confirmations`

## Компонент 2 — precision-gate срабатывания
`recipes.replay_gate_ok(recipe, score, margin, content)`:
- **зазор**: `find_recipe` теперь возвращает (recipe, score, **margin**); margin до
  второго кандидата < `_REPLAY_MARGIN=0.04` → неоднозначно → к worker
- **intent drift**: `_INTENT_MODIFIERS` (не/кроме/только/сравни/против/динамик/почему…)
  есть в запросе, но НЕ было в обучающем триггере → к worker («счета X» vs «счета КРОМЕ X»)
- resolve_slots уже гарантирует разрешимость сущностей

## Компонент 3 — детерминированная пост-проверка
В `_replay_recipe` после replay: если нет ни message-результата, ни изменения
workspace → рецепт сматчил не ту задачу → record_outcome(fail) + fallback к worker
(не показываем пустую «победу»). Без LLM (семантику покрывает explainable-gate).

## Компонент 4 — explainable-replay (поверх)
- новое поле `RecipeSkill.confirmed_replays`; порог `_TRUST_AFTER_CONFIRMED=2`
- пока confirmed_replays < порога → ПЕРЕД replay спросить пользователя
  (`AgentSession.request_confirmation` — лёгкий yes/no через approval-future, без DB-row)
- одобрено → replay + record_confirmed_replay (растёт доверие); после порога — молча
- отказ/таймаут → fallback к worker (не блокирует)

## Файлы
- `backend/app/ai/recipes.py` — все новые функции + константы
- `backend/app/ai/orchestrator.py` — gate в recipe-блоке, explainable+пост-проверка
  в `_replay_recipe`, confirm в `_maybe_record_recipe`
- `backend/app/ai/agent_loop.py` — `request_confirmation`
- `backend/app/db/models.py` — worker_confirmations, confirmed_replays (ALTER TABLE на проде)
- тесты: test_recipe_skills (6 новых: gate×3, steps_match, passive×2), test_recipe_replay
  обновлён под 3-tuple + поля доверия. 15 passed.

## Важно
- Рецепты пишутся только для МНОГОшаговых ходов (2-6 tool calls через worker).
  Частые табличные запросы идут проактивно (1 tool call, 0 LLM) — им обучение не нужно,
  они быстры с первого раза. См [[context-architecture-thin-fat]].
- Целевой выигрыш рецептов — затратные reasoning-ходы (worker 3-5 мин → replay секунды).
- Approval-gated действия в рецепты не попадают (проверка в record_candidate).
