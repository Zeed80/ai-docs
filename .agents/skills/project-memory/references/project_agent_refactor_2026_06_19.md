---
name: project_agent_refactor_2026_06_19
description: "Рефакторинг агента Светы (роутинг/инструменты/стол) — план goofy-strolling-rocket, статус фаз"
metadata: 
  node_type: memory
  type: project
  originSessionId: 8940ec80-9e7a-45d2-b192-9a896b30c0cd
---

Большой рефакторинг агентской системы «Света» (план: `/root/.claude/plans/goofy-strolling-rocket.md`). Три корневых дефекта: keyword-substring роутинг подменяет намерение; тройной рассинхрон каталога инструментов (_registry.yml/capabilities.yml/_DISPATCH); вывод на Рабочий стол по умолчанию уходит в чат.

Решения пользователя (2026-06-19): (1) полностью убрать keyword-эвристики → LLM-first роутер `TurnDecision`; (2) Рабочий стол — дефолт для структурных/аналитических ответов; (3) поэтапно с верификацией; продолжать всё по порядку 3→4→5.

**Статус фаз:**
- Фаза 2 (блокер) ✅ — tool_call_id в истории + Anthropic-матчинг по id; try/except на парсинг аргументов (код `bad_arguments`); структурные коды ошибок диспетчера (capability_router.py) вместо строк; аудит ловит `error_code`. Тесты: test_tool_call_linking.py.
- Фаза 1 ✅ — `_DISPATCH` = единственный источник правды; `capability_action_map()` инжектит enum для `action` в схему инструмента (agent_loop._load_capabilities); описания не режутся (1200 vs 400); `validate_capability_catalog()` + test_capability_catalog_consistency.py; role-промпты переведены на форму capability(action=…). Отложено в Фазу 3: планировщик всё ещё читает _registry.yml.
- Фаза 3 ✅ (ядро) — turn_router.py (TurnDecision + route_turn + two-tier fallback fast→orchestrator→safe_default + validate/coerce); конфиг `use_turn_router=True` (default), `turn_router_min_confidence=0.55`; on_user_message: router-путь первый, legacy keyword-каскад за флагом для отката; `_decide_turn`/`_dispatch_decision`/`_decision_to_plan`; `_run_planned_turn` вынесен из on_user_message; рецепты: поля intent/output_channel (миграция 20260619_0002) + channel-drift guard + intent-based recipe gate (`_try_recipe_for_turn`) + UI поля worker_confirmations/confirmed_replays. **Живой тест gemma4:e2b 7/7 на ловушках подстрок** (расчёт≠счет, «и отправь поставщику»≠table_edit). Тесты: test_turn_router.py, test_router_dispatch.py.
  Отложено (не критично): grounding→RAG-гейт (поле есть, логируется, но воркер сам выбирает tools кроме spec-table исключения); слоты рецептов из TurnDecision-entities (regex extract_supplier_name пока работает); routes.yml keyword-списки НЕ удалены (нужны legacy-пути за флагом).
- Фаза 4 ✅ (ядро) — аудит качества для ВСЕХ ходов (раньше текстовый ход не имел блокирующих проверок): `EMPTY_ANSWER` (blocking+retryable), `UNGROUNDED_ANSWER` (advisory: фактический intent без tool-вызова), `TOOL_ERROR` (advisory, активирован); семантический аудит запускается для необоснованных фактических ответов независимо от tier; усилен `_looks_like_chat_table` (markdown-сепаратор `---|---`, согласованное число ячеек, tab-ряды). UNKNOWN_SKILL по error_code (из Фазы 2). Тесты: test_audit_quality.py. Отложено (риск over-blocking): broad tool-arg sanity (P11/P12), retry→replanning (P6, max_retries=1 ограничивает вред), final_channel (телеметрия).
- Фаза 5 ✅ (backend) — канал из TurnDecision.output_channel (через _decision_to_plan, canvas=agent:spec-table); `AgentSession.set_workspace_expected()` + флаг прокинут из _run_planned_turn; `_deliver_final_content` авто-публикует структурный результат по флагу (не по keyword, порог 200) — markdown-таблица любой длины публикуется всегда; верификация публикации устойчивее (новый блок = опубликован, без зависимости от updated_at-коллизии); хранилище едино — `/api/canvas/publish`→upsert_workspace_block→`workspace:blocks` (P6 «чёрной дыры» НЕТ). Тесты: test_desktop_output.py. Остаток (UX, не корректность): фронт-индикатор «готовится таблица», когда blocks==0.

**Все 5 фаз + отложенное ✅. Стек пересобран и перезапущен с prod-оверлеем, миграция применена (alembic head 20260619_0002).**

Отложенное доделано (2026-06-19): grounding→RAG-гейт (`self._turn_grounding`, structured→исключить RAG-tools); слоты рецептов из `TurnDecision.entities` (resolve_slots extra_entities, fallback regex); broad tool-arg sanity (advisory TOOL_OFF_PLAN по capability); фронт-индикатор «Света готовит вывод…» (agent-workspace-blocks.tsx + workspace-pending event из sveta-panel при publish_started).

**КРИТИЧНЫЙ улов на живом стеке**: боевая модель `fredrezones55/Qwopus3.6:27b` эмитит невалидный `role` (null/"email") → строгая Literal-схема отвергала весь TurnDecision → safe_default. Фикс: `@model_validator(mode="before")` в TurnDecision санитизирует enum-поля к дефолтам + нормализует recommended (dict/str/RecommendedTool)/entities. После фикса интегрированный route_turn через ai_router 5/5 верно.

**Конфиг-рекомендация**: в этом окружении `fast_model=Qwopus3.6:27b` (27B!) — роутер задуман дешёвым на лёгкой модели; стоит выставить `fast_model=gemma4:e2b` (доступна) чтобы роутинг был быстрым. golden-set на gemma4:e2b ≥80% (27 кейсов), на 27B — таймаут (медленно, не ошибка).

**БАГ «выводит все позиции вместо фрез» (2026-06-19, исправлен)**: Qwopus3.6:27b возвращает решение роутера в YAML-bullets (`- intent: analytical_table`), а не JSON → ai_router JSON-парс падает → `model_validate({})` → дефолтный TurnDecision (specialist/chat/conf=0.0) → план без workspace/canvas → воркер строит spec_table БЕЗ фильтра → все 386 позиций. Фикс: `lenient_parse_decision()` в turn_router (JSON / fenced / YAML-bullets) + `_looks_defaulted()` — route_turn переразбирает `response.text` когда data дефолтный (source=`model_lenient`). После фикса: маршрут analytical_table/workspace/agent:spec-table → spec-table-директива в хинте → воркер строит фильтр `description contains "фреза"` + sort по supplier → 49 строк. Тесты: test_lenient_parse_* в test_turn_router.py. Минор (не баг): воркер иногда пробует op=`like "%x%"` (0 строк) затем self-correct на `contains`; result.filters пуст для spec (аудит не интроспектит spec-фильтры).

**Тесты (новые)**: test_turn_router, test_router_dispatch, test_audit_quality, test_desktop_output, test_tool_call_linking, test_capability_catalog_consistency, test_agent_routing_golden (live, skip без Ollama). Регресс 133 passed.

**Нюанс деплоя**: compose собирает ОТДЕЛЬНЫЙ образ на каждый сервис (infra-backend/infra-celery-worker/-gpu/-beat) при общем Dockerfile — после правок backend-кода надо пересобирать ВСЕ четыре, иначе celery-воркеры (headless/cron-ходы) останутся на старом коде.

Откат: `use_turn_router=False`. Незавершённое (некритично): удаление keyword-списков routes.yml (нужны legacy за флагом).

**Настройки моделей агента — нельзя было выбрать лёгкую модель (2026-06-19, исправлено):**
- `gemma4:e2b` была `status=disabled` в `model_registry.yaml` + `supports_structured_output: false` (неверно — на практике отдаёт чистый JSON). Исправлено: `status=production`, `supports_structured_output: true`.
- UI настроек (`frontend/app/settings/models/page.tsx`, `AssignmentTab`) ФИЛЬТРОВАЛ модели по требуемой модальности слота (`optsFor`: `c.modalities.includes(mod)`) → модели без нужной capability скрывались. По требованию пользователя: теперь показываются ВСЕ загруженные модели (фильтр убран, `local_only` остаётся для конфиденц-слотов), неподходящие помечаются ⚠ + предупреждение под селектом (`ProviderModelSelect` проп `requiredModality`). `/live-models` уже отдавал все загруженные.
- **Не было слота для `fast_model`** в UI: 7 слотов без fast/router. Хуже: слот `agent_orchestrator` при назначении перезаписывал `orchestrator+worker+fast` одной моделью → fast всегда = тяжёлая модель. Исправлено: добавлен слот `agent_fast` («Быстрая (роутер/простые ходы)», providers_api `_SLOTS`/`_slot_current_model`/`set_slot`); убрана перезапись fast из orchestrator-слота.
- `_registry_model_name` (orchestrator.py) матчил только по КЛЮЧУ реестра, а конфиг хранит provider_model («gemma4:e2b» vs ключ «gemma4_e2b_ollama») → preferred_model всегда None → роутер шёл на task-default. Исправлено: резолв и по provider_model→key. Теперь fast_model=gemma4:e2b реально используется роутером (6с, чистый JSON, conf 0.95 на «фрезах»).
- Рекомендация выполнена: fast_model назначен на gemma4:e2b (orchestrator=qwen3.5:9b не тронут).

**Сложные вопросы «не понимаются» — capability gap группировки (2026-06-19, исправлено):**
- Запрос «выведи все фрезы и резцы … отсортируй по дате … объедини по поставщикам» давал плоский список. Корень НЕ модель: в `TableSpec` НЕ было `group_by`/агрегации → «объедини по поставщикам» невозможно выразить.
- Добавлено: `TableSpec.group_by: list[str]` (кластеризация — primary-сортировка по группе, все строки сохраняются), валидация, видимая колонка группы; алиас op `ilike/like→contains` (воркер тратил вызов на 0 строк); `PatchOp.set_group_by`; catalog отдаёт `_spec_format` с описанием group_by; директива воркера упоминает group_by + OR-фильтры.
- **Детерминированная сверка `reconcile_ops(spec, user_text)`** (table_spec.py) — извлекает «объедини/сгруппируй по X» (`_GROUP_RE`) и «сортируй по X» (`_SORT_INLINE_RE`) из исходного текста и доустанавливает group_by/sort, если воркер их упустил. Оркестратор зовёт `_reconcile_spec_table` после хода воркера (gated canvas=agent:spec-table). Структурная гарантия — не зависит от compliance модели. Тесты: test_reconcile_ops_*, test_group_by_*.
- **ВТОРОЙ корень**: `fast_model` сбросился на `qwen3.5:9b` → route_turn таймаутил 40с → safe_default → chat-план → canvas≠spec-table → reconcile не вызывался, воркер строил ungrouped chat-таблицу. Установил fast_model=gemma4:e2b напрямую (update_builtin_agent_config). После: router→analytical_table/workspace за ~26с, group_by/sort/filters все применены, 64 строки.
- Нюанс: `set_slot` теперь требует FastAPI `db` (через UI работает; прямой python-вызов падает — использовать update_builtin_agent_config). fast_model может сбрасываться — проверять.

**Durability назначения моделей (2026-06-20, по критике доработки пользователя):**
Доработка пользователя (model_runtime_store: durable каталог; draft→validate→apply с diff/warnings/errors; ревизии+rollback; слот agent_fast) была верной, но durability наполовину. Закрыл 9 проблем:
- **Fix 1 (корень «сброса fast_model»)**: task_routing + agent_config были Redis-only → сброс на FLUSHALL. Новые таблицы `task_routing_overrides`, `agent_config_store` (миграция 0004); `persist_task_routing`/`persist_agent_config`; `hydrate_runtime_cache` восстанавливает их в Redis на старте (main.py уже звал hydrate). **E2E подтверждён: assign fast=e2b → redis-cli -a $REDIS_PASSWORD FLUSHALL (DBSIZE=0) → restart backend → fast_model=gemma4:e2b восстановлен из PG, Redis регидрирован.**
- **Fix 2**: GET /live-models писал+commit в цикле, persist_catalog_entry select-then-insert (model_key UNIQUE) → IntegrityError при гонке. Введён `_upsert` на pg_insert.on_conflict_do_update; live-models собирает discovered в список → один bulk-upsert+commit best-effort после цикла.
- **Fix 3+9**: `_hydrated_registry` гидрировал на каждый read → убран, чтения через `_registry()`; гидрация только на старте + после commit.
- **Fix 4**: hydrate вынесен из тела persist_* → у caller ПОСЛЕ db.commit().
- **Fix 5**: `_loaded_index()` — один проход по узлам вместо per-slot HTTP fan-out в валидации.
- **Fix 6**: `_apply_draft_atomic` — restore из before-snapshot при ошибке слота (Redis вне DB-txn).
- **Fix 7**: `required_modality` в SlotOut (backend = единый источник); фронт удалил дубликат SLOT_MODALITY.
- **Fix 8**: rollback умеет unset (old_model=None → diff) + confirm_warnings симметрично apply.
Тесты: test_model_runtime_durability.py (roundtrip survives flush, idempotent upsert). 64 backend-теста зелёные. REDIS требует пароль ($REDIS_PASSWORD в infra/.env) — redis-cli без -a даёт NOAUTH.

Связано: [[project_agent_refactor_2026_06]] [[project_spec_tables]] [[project_recipe_selflearning_2026_06_14]]
