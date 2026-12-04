---
name: project_agent_autonomy_roadmap
description: "Многофазный roadmap автономии агента «Света» — статус фаз, ветка, живой пилот"
metadata: 
  node_type: memory
  type: project
  originSessionId: 4a88fe81-5be9-4954-827d-5256915cc3da
  modified: 2026-08-20T17:56:25.828Z
---

Ветка `feature/agent-autonomy-phase0-memory-scope-feedback`. Трекер:
`AGENT_AUTONOMY_ROADMAP.md` в корне репо (живой, редактируется по ходу фаз;
исходный план — `/root/.claude/plans/keen-tinkering-music.md`).

Цель roadmap: агент должен уметь долго и самостоятельно работать над
открытыми (exploratory) задачами — искать поставщиков в вебе, структурировать
найденное в SQL+vector+graph, честно закрывать пробелы. Правило 0 всего
roadmap: любая находка по ходу — чинится тут же (не откладывается), каждая
фаза проверяется пересборкой+тестами на живом стеке.

**Статус фаз**:
- Ф0 (память: scope/tenancy MemoryFact + feedback-loop) — done.
- Ф1 (exploratory-режим WorkOrder: флаг без миграции, checkpoint, бюджеты,
  honest-coverage acceptance criteria) — done.
- Ф2 (веб-доступ через ComputerUseGrant, `computer_use.web_discover`,
  notify-before-scope) — done.
- Ф3 (extraction/normalization для каталогов поставщиков, `tool_catalog`
  capability, draft-first + AnomalyCard на конфликтах) — done.
- Ф4 (сквозной живой пилот) — done, commit `18be66d`. Живой пилот
  (WorkOrder `b32cf39c-...`) вскрыл 10+ реальных багов рантайма
  (FASTAPI_URL не задан для celery, `set_acting_user` никогда не вызывался,
  `work_order_id` не подставлялся автоматически, `reclaim_expired_leases`
  ронял order-статус только при `status=="running"`, ре-верификация шагов из
  superseded-планов портила статус активного, застрявший "ready" без
  восстановления, `success_predicate` bool/prose коерсится) — все
  исправлены и покрыты тестами. **ВАЖНО**: см.
  [[feedback_exploratory_agent_must_persist_not_concede]] — пользователь
  поправил рамку итога Ф4 (`blocked` — не «честный» успешный исход, а провал,
  который нужно чинить/дожимать, агент должен ХОТЕТЬ выполнить задачу).
- Ф5 (connector library / self-training по итогам) — done, commit `1fded6b`. Новая модель `SourceConnector` (сосед `RecipeSkill`, но «как добраться до источника», не «как выполнить задачу»), живая проводка: `computer_use.web_discover` учится на каждом реальном фетче (успех/провал → draft/active/retired connector), `generate_capability_plan` подмешивает connector_hints в промпт для exploratory-заказов. Найден и исправлен реальный баг межсоединений (record_connector_success делегировал в функцию с отдельной сессией — невидимость в HTTP-тестах с обёрнутой транзакцией; исправлено вынесением чистой логики без своего session-контекста). Осознанно НЕ реализовано: `confirm_draft_connector_from_worker` (нет аналогичной проблемы у connector'ов) и связь с `MemoryFact(kind="web_source")` (нет сценария) — оба задокументированы как открытые решения, не пропущены молча.
- Ф6 (idle-reflection «подсознание») — done, commit `4c87b64`. `backend/app/domain/idle_reflection.py` + celery-обёртка, beat-тик 20 мин, работает только пока `User.last_seen_at` (единственный реальный сигнал активности) старше порога. Две реальные задачи: консолидация дублей `proposed_fact` (остальные kind'ы MemoryFact уже дедуплицируются на записи — реальная находка) и прямая ревалидация просроченных connector'ов (не через WorkOrder-цикл). Тот же класс бага межсоединений, что в Ф5, найден и починен тем же способом (`_apply_connector_outcome` напрямую). Задача 3 плана (сверка MemoryFact↔SourceConnector) честно не сделана — нет такой связи в модели данных.
- Ф7 (тон/характер агента отдельно от protected settings) — done, commit `e57b87f`. `agent_tone` в `BuiltinAgentConfig`, НЕ в `PROTECTED_SETTINGS`, подключён как чистый аддитивный суффикс в `_effective_system()` — «идентичное решение с разным тоном» доказано структурно (тон читается в одном месте, никогда не параметр выбора инструментов/gate'ов). Живая проверка через реальный API подтвердила: agent_tone применяется сразу, system_prompt по-прежнему protected.
- **ROADMAP ЗАКРЫТ И СЛИТ В MAIN (2026-08-20)**: merge commit `fba3e96` (`--no-ff`), запушен в `origin/main`. Ветка `feature/agent-autonomy-phase0-memory-scope-feedback` НЕ удалена (не просили). все 7 фаз + Ф0.B (frontend feedback-кнопка) done. Финальная регрессия побайтово идентична самой первой базовой линии Фазы 3 (61 failed). Единственные осознанно открытые TODO (см. AGENT_AUTONOMY_ROADMAP.md, «Итоговый чек-лист»): повторный живой Ф4-пилот с фиксом персистентности, связь SourceConnector↔MemoryFact(web_source), второй живой connector-пилот Ф5, целевой live-прогон `tests -m live` только по agent/work_order/connector модулям (не весь `make test-live`), `make e2e` (фронтенд менялся минимально, верифицирован tsc+eslint+build). `run-agent-tests.py` не поддерживает auth/CSRF прод-режима — экологическое несоответствие инструмента, не регрессия кода.
- Стабильно наблюдается флейк `tests/ai/test_cad_release.py` на ПОЛНОМ прогоне регрессии (разные тесты файла падают в разных прогонах Ф5/Ф6, всегда чисты изолированно, 7/7) — не чинится в рамках roadmap, вне периметра; если всплывёт снова — не регрессия, известный флейк.

Каждая фаза стартует только по явной команде пользователя «Продолжай,
переходи к Фазе N» — не начинать следующую самостоятельно.

Живой стек: пересборка через
`docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml
--env-file infra/.env build/up -d <service>`, тесты — через ephemeral
`pip install pytest pytest-asyncio ... testcontainers[postgres]` в контейнере
backend, полная регрессия — `pytest tests -m "not live and not llamacpp and
not vllm" --ignore=tests/tools --ignore=tests/domain/test_aiagent_capability_contract.py`.
Базовая линия — 61 pre-existing failure, не относящихся к этой ветке
(сверяется diff'ом списка FAILED после каждой фазы).
