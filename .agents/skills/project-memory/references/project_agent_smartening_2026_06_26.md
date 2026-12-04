---
name: project_agent_smartening_2026_06_26
description: "План усиления агента (гейт→понимание→обучение); Фаза 1 (intent-match) готова, Фазы 2-3 НЕ начаты"
metadata: 
  node_type: memory
  type: project
  originSessionId: c3a8ff08-49ae-47e7-964f-1045b1302f59
---

Цель: агент делает что просят (не публикует на Рабочий стол не то), помнит, учится. Поведение **адаптивное по риску** (дёшево/обратимо — делает с допущениями; дорого/внешнее approval-gated — спрашивает до действия). Усиливаем существующее, не строим с нуля. План: `docs/agent-smartening-plan.md`.

**Фаза 1 — intent-match гейт (готова, коммит `48724d9`):**
- `AuditCode.INTENT_MISMATCH` (+RETRYABLE) в `backend/app/ai/audit.py`. В `orchestrator.py::_audit_turn`: для listing-интентов (analytical_table/invoice_list/table_edit, НЕ count) пустая опубликованная spec-таблица (`_last_published_table` total==0) → ход не passed → ретрай.
- `risk_class(plan)` → cheap vs gated (маркеры email.send/invoice.approve/anomaly.resolve/table.apply_diff).
- Семантический критик получает снимок таблицы (`_published_table_brief`).
- `_explain_intent_mismatch`: честное сообщение при неустранённой пустоте на cheap-ходе.
- Берём ПОСЛЕДНюю публикацию (само-исправление проходит). Тесты: `tests/ai/test_intent_match_gate.py` (10 сценариев). Live: фрезы→passed, несущ.→mismatch.

**Фаза 2 — понимание (готова, коммит `1a3721c`):** агрегаты по смыслу запроса (0 LLM). `ColumnSpec.agg` (sum/avg/min/max/count) + lenient-валидатор; `_execute_grouped` honors (avg=round2, count, min/max/sum); `PatchOp.set_agg`+apply_patch. `reconcile_ops`: `_detect_agg_intent` (средн/сравни цены→avg, минимальн/дешевл→min, максимальн/дорог→max, сколько→count) + `_primary_number_field`; контекстное голое «по X» (`_GROUP_BARE_RE` под агрегат/«сравни»), синонимы «в разрезе/по каждому» (`_GROUP_RE2`), `_resolve_noun` отсекает род.-мн. («поставщиков»→«поставщик»). Адаптивно: orchestrator `_reconcile_spec_table` шлёт «Уточнил по запросу: …» (допущения). Тесты: 6 в `test_spec_tables.py`. Live прод: avg/min/max/count различаются корректно. Остаток Фазы 2 (уточняющий вопрос при высокой неоднозначности+gated, привязка воркера к `spec_table_catalog`) — НЕ сделан.

**Фаза 3 — обучение (готова, коммит `a559d89`):** правки запоминаются и воспроизводятся. `app/ai/corrections.py`: `is_correction` (детект «нет/не так/а не/исправь…»), `correction_to_ops` (правка→PatchOps через reconcile_ops+parse_patch_command), `record_correction` (Redis key `agent:correction:<_hash_intent(prev_request,source)>`, TTL 90д), `learned_ops_for` (replay). Оркестратор: `self._last_spec_request/_source` (per session), в `_reconcile_spec_table` — replay learned ops (мерж к reconcile) + capture правки против предыдущего запроса; в fast-path patch — capture. Тесты: `tests/ai/test_corrections_learning.py`. Live прод: запрос→группировка по поставщику; правка «по дате» выучена; тот же запрос→replay→по дате (0 LLM), другой запрос не подхватывает. **Vector-keying правок (коммит `bda6505`):** правки индексируются в Qdrant `correction_triggers` (активный embedding-профиль), replay по схожести запроса → обобщение на ПОХОЖИЕ формулировки. Redis exact-hash — дешёвый префильтр/оффлайн-фоллбэк. `record_correction`/`learned_ops_for` → async (оркестратор awaits). `CORRECTION_REPLAY_SCORE=0.80` (замер qwen3-embedding: парафразы 0.82–0.91, несвязанное ~0.66; + фильтр по source). Live: правка с «…по поставщику» сработала для «…в разрезе поставщиков» (0.825). Остаток: промоушн в `recipes.py`, связка `orchestrator_memory` успех-skill с роутингом.

**Привязка к каталогу (Фаза 2 добор, `bda6505`):** `table_spec.repair_spec_to_catalog` — near-miss источник/поля → каталожные ключи (`_resolve_source` по synonyms + морфологический `resolve_field`), неразрешимое отбрасывается с нотой. В `execute_spec` (validate перед SOURCES-доступом) и `publish_spec_table` (ноты «Привёл к каталогу: …»; полностью нераспознанная спека → ошибка). Live: «счета»→invoices, «поставщик/сумма» healed. Остаток Фазы 2 (clarify при высокой неоднозначности + gated) — НЕ сделан.

**Доборы (коммит `54b1e79`):**
- **Clarify (остаток Фазы 2):** `needs_clarification(content, plan)` — gated-действие с неясной целью (местоимение `_VAGUE_REFS`, или короткая команда без конкретного объекта `_has_concrete_target`: число/кавычки/ООО/имя собств.) → агент спрашивает до выполнения. Вшито в начало `_run_planned_turn` (вопрос→return). Cheap-ходы не трогаются.
- **Демоушн рецептов (Фаза 3):** `_penalise_recipe_on_correction` — рецепт, чей результат поправили, штрафуется (`recipes.record_outcome success=False`). `self._last_recipe_id` ставится при успешном replay (конец `_replay_recipe`), проверяется в начале хода.
- **Успех-skill→роутинг (Фаза 3):** `orchestrator_memory.rank_skills_by_success` переупорядочивает `recommended_skills` по success_rate (надёжный первым, <2 набл. — нейтрально, стабильно). Применяется в `_run_planned_turn`.
Тесты: `tests/ai/test_phase2_3_followups.py`. Live прод: «отправь ему письмо»/«утверди счёт»→спросил, «…ООО Ромашка счёт 145»→делает; good 1.0/bad 0.0→good первым.

**Все 3 фазы + доборы завершены.** Деплой: образы пересобраны, `infra/` prod-оверлей.

**Фикс из живого E2E-прогона (коммит `b11f538`):** `_reconcile_spec_table` был привязан к `plan.workspace.canvas_id == "agent:spec-table"`, но воркер публикует в agent:spec-table при ДРУГОМ плановом canvas (audit wrong_canvas) → reconcile (группировка/агрегаты/допущения) НЕ срабатывал на реальном пути; «сгруппируй по поставщику» терялось (52 detail-строки вместо групп). Теперь гейт: `or bool(self._trace.workspace_events)`. Настоящий ход агента подтвердил: group_by применился, 7 групп, «Уточнил по запросу: …». Драйв реального хода для тестов: `AgentOrchestrator(send).on_user_message(content, reasoning_mode=...)`.

**Разнообразный живой прогон 26 ходов агента (коммит `c8461e4`) — найдены+починены 2 correctness-бага:** (1) `repair` молча отбрасывал псевдо-фильтры воркера (amount_min/search_text/сумма_от) → «счета > 100000» показывали ВСЕ 152 → `_heal_filter`: числовые *_min/_от→gte, *_max/_до→lte, search→smart; неисправимый помечается ⚠ (live: 11 строк). (2) голое «фрезы по поставщику» без «сгруппируй» не группировало → `_GROUP_TAIL_RE` (end-anchored) + `_is_dimension` (категориальное/дата, не число/описание); «по поставщику ИНАТЕК»(фильтр)/«сортируй по сумме»/«по описанию» НЕ группируют. Остаток: LLM-недетерминизм воркера (разговорная формулировка→RAG; пропуск item-фильтра) — частично ловится intent-match гейтом, детерминированно не правится.

**Итог: всё на `main` (origin Zeed80/ai-docs), задеплоено, проверено живым прогоном на реальных данных** (152 счёта/390 позиций/39 контрагентов): reranker [1,0,0], агрегаты avg/min/count, каталог-грудинг, vector-обучение, clarify, ранжирование.

Предсуществующие падения тестов (НЕ мои, падают на base d40ec90): `test_agent_max_steps` (мок `fake_execute_skill` без kwarg `approval_granted`), `test_builtin_agent_config`, `test_agent_role_dispatch` — устаревшие моки/среда. См. [[project_reranker_broken_ollama_2026_06_26]], [[project_spec_tables]].
