---
name: project-branch-merge-f9b1e7dd-gutting-2026-09-23
description: Слияние всех веток в main 2026-09-23; коммит f9b1e7dd вырезал работающий код под видом ужесточения — 27 регрессий
metadata: 
  node_type: memory
  type: project
  originSessionId: bb1b8056-a4a7-404a-bbb6-5816d83111a9
  modified: 2026-09-23T09:08:05.894Z
---

2026-09-23 все ветки слиты в `main`, репозиторий Zeed80/ai-docs остался с одной веткой.
Три `feature/*` (email-subsystem-remediation, fan-control, fan-presets-per-domain) были
предками `origin/main` — удалены. `fix/audit-p0-p1-capability-grants` (346 коммитов)
слита fast-forward коммитом `08200fbf` после починки 27 регрессий.

**Главное наблюдение:** коммит `f9b1e7dd` «Harden agent execution and add scoped
delegations» под видом добавления делегирования **заменил работающие реализации
заглушками** и удалил вызовы. Сообщение коммита об этом не говорило. Нашлось только
сравнением набора падений с `main`, не чтением диффа (1331 файл).

Что было выпотрошено: `recipes.record_candidate/record_candidate_with_id/find_recipe`
(→ `return False/None`), `skill_evolver.evolve_skill`, 219 строк быстрых путей
`orchestrator.on_user_message`, `auth.acting.get_effective_user` (потерян `via_agent`,
на который смотрит `email_access`).

**Приём поиска заглушек** (сработал, стоит повторять): AST-обход `backend/app` с
поиском функций, тело которых — единственный `return` константы `False/None/[]/{}`.

**Не всякое падение — регрессия.** Три случая оказались устаревшими тестами, где
ветка ужесточила поведение верно: на `main` недоступный downstream давал
`200 {"error": "All connection attempts failed"}` (молчаливый успех), ветка сделала
честный 502; approval привязан к точным аргументам вызова; `_decide_turn` больше не
падает в эвристический запас («never falls back to keyword heuristics»).

См. [[feedback-compare-branch-failures-against-main-baseline]],
[[feedback_silent_losses_are_the_expensive_bugs]],
[[project_foreign_postgres_on_5432]].

**Ещё одна потеря, найдена 2026-10-16:** f9b1e7dd убрал вызов `_reconcile_spec_table`
(эвристика «сгруппируй по X» после spec_table). AST-обход не нашёл её: метод остался
определён, пропал только вызов. Эвристику не вернули (владелец предлагал от неё отказаться): модели
описаны `group_by`/`agg` в capabilities.yml, метод удалён (`dbef9e71`). Мёртвые методы
искать по «определён, но ни разу не вызван», а не только по заглушкам.
