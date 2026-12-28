# GEMINI.md — AI Manufacturing Workspace (AI Docs)

> Дополнение к [`AGENTS.md`](./AGENTS.md) с актуальными архитектурными инвариантами из [`CLAUDE.md`](./CLAUDE.md) и рабочими правилами, перенесёнными из памяти Claude.
> Подробные исторические и технические заметки доступны через скилл `project-memory` (`.agents/skills/project-memory/references/`).

## 1. О проекте и стек

Единое рабочее пространство ИИ-документооборота для промышленного предприятия. AI-сотрудник **«Света»** обрабатывает счета, письма, чертежи, техпроцессы (ГОСТ ЕСТД), каталоги поставщиков и таблицы.

- **Agent**: встроенный Python-агент в `backend/app/ai/` (`orchestrator.py` + `AgentSession`); `aiagent/` — только данные (конфиги, промпты, процедуры, реестры skills, сценарии).
- **Backend**: FastAPI + SQLAlchemy + Alembic + Celery + Redis.
- **Frontend**: Next.js (PWA, keyboard-first UX, `next-intl` RU по умолчанию), Vitest, Playwright.
- **Хранилища**: PostgreSQL (+ RLS), Qdrant (векторы), MinIO (файлы).
- **AI**: Ollama (локальный OCR/эмбеддинги), Strata / Project Maya / Seppia (bare-metal CUDA движки на GPU+ОЗУ), vLLM/llama.cpp, опционально Claude API; ComfyUI + LoRA для студии чертежей.
- **Auth & Infra**: Authentik (SSO), Docker Compose, Traefik, Prometheus.
- **Языки**: общение и документация — на **русском**; код, идентификаторы и комментарии в коде — на **английском**.
- **i18n**: `next-intl` подключён, но переводы используются лишь в части разделов. В уже переведённых разделах (`app/email`, `components/studio`, `components/cad`) новые строки добавлять через `useTranslations`; в остальных — писать по-русски прямо в коде.

## 2. Экономия квот, оркестрация моделей и правила деплоя/тестов

### Экономия лимитов и делегирование подагентам (прямое указание владельца)
- **Явный выбор модели подагентов (`invoke_subagent`)**: пользователь явно предписывает НЕ оставлять `Model: "inherit"`, когда главный агент работает на тяжёлой модели (Carbon / `pro`). Распределять роли так:
  - `Model: "flash_lite"` (`research`) — быстрый read-only поиск файлов, символов и диапазонов строк (не более 2 подагентов одновременно; без написания кода и ревью).
  - `Model: "flash"` (Neon) — основной пишущий исполнитель (`1` активный пишущий подагент одновременно, `EnableSubagentTools=false`) для реализации чётко очерченных задач, правок UI/API, миграций и целевых тестов. Подробный шаблон оркестрации — в скилле `quota-smart-delivery`.
  - **Запрещён параллельный веер тяжёлых подагентов** (`inherit` / `pro`), чтобы не выбивать индивидуальную квоту модели (HTTP 429). Главный агент сам проектирует рамки задачи, проверяет `git diff` и инварианты, пересобирает контейнеры и принимает работу.
- **Гигиена контекста на крупных файлах**: в репозитории есть модули по 3 000–6 500 строк (`spec_fragments.py`, `cad_trace.py`, `agent_loop.py`, `db/models.py`, `providers_api.py`, `settings/page.tsx`, `documents/page.tsx`). Всегда сначала находить точные строки через `grep -n` / поиск символов и читать узкими срезами `StartLine..EndLine` (по 80–200 строк), никогда не выгружая гигантские файлы целиком без необходимости.
- **Короткие пакеты и `/compact`**: брать в работу по одному связному пакету (3–5 пунктов из плана/аудита). При разрастании диалога рекомендовать `/compact` или новый чат с опорой на сохранённые артефакты в `docs/`.

### Production-режим и пересборка образов
- **Только prod-оверлей** (dev не используется, данные живут в prod-БД на `ptsai.ru`):
  ```bash
  docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml --env-file infra/.env up -d
  ```
- **Всегда пересобирать и перезапускать затронутые образы самостоятельно**, не спрашивая разрешения. Код живёт внутри образов (bind-mount только `aiagent/`, `docs/`, `data/`).
- **У каждого Celery-сервиса свой образ**: `build backend` НЕ обновляет `celery-worker`, `celery-worker-agent`, `celery-beat`, `celery-worker-gpu`, `celery-worker-lora` (ход чата исполняется в `celery-worker-agent`). Собирать все затронутые сервисы и перед живой проверкой сверять код внутри контейнера (`docker exec ... python -c`).
- Если есть миграции — применять `alembic upgrade head`. После изменений и рестарта проверять `curl -k https://localhost/health`.

### Очистка Docker после успешной пересборки
После подтверждения, что стек поднялся и healthy, всегда выполнять:
```bash
docker image prune -f
docker builder prune -f --filter until=168h
```
**ЗАПРЕЩЕНО:**
- `docker image prune -a` (снесёт образы штатно остановленных сервисов вроде `vllm`/`llama.cpp`).
- `docker volume prune` (прод-данные Postgres/MinIO/Qdrant).
- Удалять остановленные контейнеры стека (`llama-server`/`vllm-server` запускаются бэкендом через `POST /containers/{id}/start` по существующему контейнеру).

### Изоляция БД и тестов с хоста
- **На `localhost:5432` висит чужой Postgres** (`china_key_learning`) — не использовать! Наш `infra-postgres-1` порты на хост не публикует (доступ по IP в docker-сети).
- Синхронные пути (`app.db.sync_session` / Celery) читают `POSTGRES_*`, а не `TEST_DATABASE_URL`. При запуске тестов с хоста **обязательно задавать ОБА набора переменных и оба — на тестовую базу `aiworkspace_test`** (никогда не `aiworkspace`, иначе фикстуры попадут в прод!).
- Тесты должны полностью изолировать общие хранилища (Redis, MinIO, Qdrant). Не оставлять мутаций в `sys.modules` между тестами («зависит от порядка» обычно означает утечку `sys.modules` или общую БД).

## 3. Архитектурные инварианты

### Агент «Света» и Durable Runtime
- **Один сотрудник вместо отдела**: до модели — только fast-path без LLM (`aiagent/config/routes.yml`, правка открытой таблицы/листа, повтор рецептов `RecipeSkill`), далее единый `AgentSession` со всеми инструментами и процедурами `aiagent/procedures/*.md` (`procedures.read`). Маршрутизатора `turn_router` и ролей больше нет. Ключевые слова маршрутизации не хардкодить в код — только `routes.yml`.
- **Инструменты и approval gates**: 23 capability, 347 действий (генерируются из Pydantic-схем через `infra/scripts/generate-skill-registry.py`), 43 `gate_actions` в `aiagent/skills/capabilities.yml` (enforcement на HTTP-границе `capability_router` → `423 approval_required`). Проверять целостность реестра: `validate_capability_catalog()` и `validate_gateway_grants()` в `backend/app/api/capability_router.py` должны возвращать пустые списки.
- **Durable Runtime (`WorkOrder → WorkPlan → WorkStep → WorkStepAttempt`)**: основной чат идёт через HTTP `/api/agent/chat-runs` с чекпоинтами, журналом действий, квитанциями получателей (`work_effect_receipts`, жетон `X-Work-Effect-Fence`) и общим бюджетом. Транспорт повторяет только явно проверенное чтение; сетевой сбой / 5xx для остальных операций → `outcome_unknown` без авто-повтора до сверки владельцем.
- **Контракт `ToolResult v1`**: всегда сначала разворачивать конверт результата; ошибка/сбой = `unknown`, а не `0` (чтение `total`/`items` с верхнего уровня молча даёт `0`).
- **Скрипты и снятые поверхности (E26–E30, E48)**: генерация скиллов (`skill-runner`, builder, evolver) удалена (410). Код агента исполняется только шагом `script` в одноразовом контейнере под gVisor (`agent-script-supervisor`, без сети, RO-корень, флаг `SCRIPT_RUNS_ENABLED`).
- **Spec-таблицы**: «таблица = спецификация, данные = SQL» (`backend/app/domain/table_spec.py`); правки идут детерминированными патчами без LLM.
- **SQL и Postgres RLS**: по умолчанию агенту доступны 7 таблиц и только локальные модели; при включённом `sql_full_access` — все несекретные таблицы под ролью `agent_sql_reader_full`. В обоих режимах действует Postgres RLS (`app/ai/sql_row_security.py`, актор пишется в `agent_sql_actors`, а не `set_config`).
- **Браузер (`computer_use`)**: работает только по короткоживущему `ComputerUseGrant` с allowlist; для MFA/CAPTCHA используется передача сессии владельцу (`desktop_handoff` → `/work-orders/browser`).

### Dual AI, модели и провайдеры
- **Dual AI (не «жёстко закрыто»)**: `CONFIDENTIAL_TASKS` и `CLOUD_OPT_IN_TASKS` локальны по умолчанию (полноту проверяет `test_confidential_task_coverage.py`). Именованное исключение `TaskRouting.cloud_override` (записывается оператором с предупреждением и логированием) сильнее флага `confidential=True` в месте вызова.
- **Без автоматического fallback-хвоста**: роутер использует только выбранную оператором модель (`models[0]` или явный `preferred_model`), чтобы не было молчаливой подмены.
- **Источник правды назначений**: `task_routing` (Redis + Postgres), не `ai_config.json`.
- **Рассуждение (thinking)**: поля `agent_config.*_disable_thinking` хранят отрицание — работать с ними только через `thinking_enabled_for()` / `with_thinking_enabled_for()`.
- **Ollama JSON-схемы**: поля со значениями по умолчанию Ollama считает необязательными — для структурного вывода, где поля критичны, использовать строгую схему без optional-умолчаний.
- **Strata / Project Maya / Seppia ↔ GPU-Ollama**: делят GPU RTX 3090 (и LAN-порт 8090) через взаимоисключающее переключение (`/api/local-models/strata/switch`, `gpu_runtime.check_call`) и выгрузку по простою (`gpu_lock.unload_llm_servers()`). Разделяют том `strata_data` (`/data/Strata-data/models/`), чтобы не скачивать совместимые GGUF-веса повторно.
- **Поиск по картинке в каталогах**: только сайдкар `infra/vl-embedding` (Qdrant `tool_catalog_visual`). Ollama `/api/embed` молча игнорирует `images`; при недоступности сайдкара подмена текстовым поиском запрещена.

## 4. Рабочие правила (из опыта и замечаний пользователя)

1. **Найденные дефекты исправлять сразу**, не спрашивая «исправить?». Если фикс слишком дорогой (отдельный срез/миграция) — вписать в соответствующий план с причиной и местом, и сообщить в отчёте.
2. **Правила для модели можно, эвристики в коде — нет**: модельные провалы закрывать промптом/процедурой/описанием инструмента, не наращивать хрупкие эвристики и ключевые слова в коде.
3. **Молчаливые потери — самый дорогой класс багов**: отброшенный параметр, скрытая capability, задвоенная запись, несовпавшая размерность. Закрывать контрактными тестами на всё семейство.
4. **При регрессии прогона** первым делом проверять `setup_digest` и `system_prompt` живого боя (E52 переносит настройки из прода).
5. **Проверять на корпусе, не на одном образце** (например, реальные счета в `example-invoices/`). При правке генерации/рендера листа оцифровки — перепроверять на свежем корпусе; регресс `technical-vectorizer` — сначала выгрузить модель Ollama (GPU contention).
6. **Падения в ветке сверять с базовой линией `main`** как разность множеств, а не по общему числу failed.
7. **Граф EMG**: любую правку проверять сборкой целого графа (`make emg-regression`), а не только юнит-тестами отдельных узлов.
8. **Фронтенд и мобильная раскладка**: для CSP/iframe и мобильной вёрстки (320/412 px, Android Capacitor WebView) обязательны Playwright-проверки.
9. **Git**: **всегда делать `git commit` после проверенных и развёрнутых изменений** (если владелец явно не попросил не коммитить). `git stash pop` применять только к своему stash и только после успешного шага; для сравнения старого кода использовать `git show HEAD:<path>`. Не делать `git push` без явного запроса.

## 5. Ключевые команды и документы

- Основные проверки перечислены в [`AGENTS.md`](./AGENTS.md) и `Makefile` (`make test`, `make test-frontend`, `make e2e`, `make emg-regression`, `make employee-live-eval`, `make prod-build`).
- Документы-источники правды: [`CLAUDE.md`](./CLAUDE.md), [`AGENTS.md`](./AGENTS.md), [`docs/audit-2026-12/00-executive-summary-and-roadmap.md`](./docs/audit-2026-12/00-executive-summary-and-roadmap.md), [`CAD_DIGITIZATION_AUDIT.md`](./CAD_DIGITIZATION_AUDIT.md), [`ENGINEERING_MODEL_GRAPH_SPEC.md`](./ENGINEERING_MODEL_GRAPH_SPEC.md).
- Актуальные вехи на декабрь 2026: проведён полный сквозной аудит всего проекта (`docs/audit-2026-12/00..08-*.md`) с трёхконтурным техрадаром и планом исправлений (Этапы 1–3); план веб-поиска/браузера «как сотрудник» (W0–W7) завершён (`af187907`), архитектура «один сотрудник» и процедуры внедрены. В декабре 2026 полностью реализован план агентной оцифровки 3D и 2D (`docs/audit-2026-12/11-cad-digitization-agentic-plan.md`, `P0–P9`): добавлены 3D-агент `cad_agent` (31 инструмент восприятия/построения/проверки, сессионный FreeCAD в `cad-freecad-runner` под gVisor, 18 методик `aiagent/cad_methods/`, детерминированный арбитр, узлы `brep_step` в EMG, `verify.sheet_compare`) и 2D-агент `cad_agent_2d` (15 инструментов, ассоциативные размеры `DimensionEntity.refs`, 2D-арбитр); по итогам аудита R0–R5 (2026-12-28) и решения владельца маршрут 3D `auto` (и 3D по умолчанию в UI) переведён на `cad_agent`, 2D по умолчанию остаётся `flat_svg` (с явным `cad_agent_2d`), замороженный маршрут `spec` и UI-опция `views` выведены. Подробности — в скиллах `project-memory` и `quota-smart-delivery`.
