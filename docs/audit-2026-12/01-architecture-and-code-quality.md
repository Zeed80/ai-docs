# 01. Аудит архитектуры, качества кода, контрактов и «молчаливых потерь»

**Дата аудита:** 2026-12-03  
**Охват:** `backend/app/` (618 файлов, **292 385 строк Python**), `frontend/` (299 файлов, **108 588 строк TS/TSX**), `aiagent/`, корневые конфигурации и проектная документация.  
**Индекс зрелости контура:** **6.5 / 10** *(сильное доменное ядро и контрактный реестр навыков, но критический рост монолитных файлов до 6 500 строк, 304 немых `except: pass`, 33 цикла импортов и реальный `NameError` в продуктивном роутере).*

---

## 1. Сильные архитектурные решения (что сделано правильно)

1. **Единый типизированный реестр возможностей агента (`Pydantic → YAML`):** живой вызов `validate_capability_catalog()` и `validate_gateway_grants()` внутри рабочего контейнера `infra-backend-1` вернул `[]` (ноль расхождений между 23 capability / 347 действиями / 43 `gate_actions` и FastAPI-роутами).
2. **Контрактные тесты границ и снятых поверхностей:** изолированный прогон `test_tool_result_contract.py`, `test_confidential_task_coverage.py`, `test_agent_execution_boundary.py` и `test_e48_retired_surfaces.py` прошёл **123/123 passed**.
3. **Архитектура «один сотрудник + декларативные маршруты»:** ключевые слова быстрых путей вынесены в `aiagent/config/routes.yml`, а предметные инструкции — в `aiagent/procedures/*.md` (`procedures.read`), что позволяет кэшировать системный префикс.
4. **Дисциплина полярности рассуждения в новых модулях:** поля `*_disable_thinking` локализованы в [agent_config.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_config.py#L407-L420) с доступом через аксессоры `thinking_enabled_for()`, хотя в двух местах легаси-цикла остались прямые чтения (см. `ARCH-06`).

---

## 2. Критические и высокоприоритетные дефекты кода

### `[P1] ARCH-01` — Гарантированный `NameError` в продуктивном эндпоинте веб-импорта документов
- **Место:** [documents.py](file:///home/project/document-invoices-ai_codex/backend/app/api/documents.py#L717)
- **Доказательство (`ruff F821`):**
  ```python
  safe_name = re.sub(r"[^\wА-Яа-яЁё.-]+", "_", base_title)[:80].strip("_") or host
  ```
  Модуль `re` не импортирован ни на верхнем уровне `documents.py`, ни внутри функции веб-импорта (строки 700–706 импортируют только `io`, `urlparse`, `UploadFile`, `fetch_page`). Любой вызов импорта веб-страницы в документ завершается `HTTP 500 NameError: name 're' is not defined`.
- **Почему пропустили:** устаревший `.github/workflows/ci.yml` не блокировал слияния, а pre-commit хук `ruff` не был установлен автоматически в локальное окружение.
- **Решение (`Quick Win`):** добавить `import re` в заголовок `backend/app/api/documents.py` и покрыть `web_import` интеграционным тестом.

### `[P1] ARCH-02` — Сверхкрупные «божественные модули» (God Files) в Backend и Frontend
- **Доказательство (топ-10 файлов по числу строк кода):**
  | Файл | Строк (LOC) | Смешанные зоны ответственности |
  |---|---:|---|
  | [spec_fragments.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/cad_recognize/spec_fragments.py) | **6 538** | VLM-чтение, геометрия контуров, эвристики отверстий/фасок, резолв коллизий |
  | [cad_trace.py](file:///home/project/document-invoices-ai_codex/backend/app/tasks/cad_trace.py) | **6 275** | Оркестрация Celery, рендеринг, трассировка, сборка DXF/STEP, метрики |
  | [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py) | **6 009** | Стриминг всех провайдеров, бюджет, чекпоинты, MCP, сжатие контекста, аудит |
  | [models.py](file:///home/project/document-invoices-ai_codex/backend/app/db/models.py) | **5 018** | Сотни ORM-таблиц всех доменов в одном файле |
  | [image_generation.py](file:///home/project/document-invoices-ai_codex/backend/app/api/image_generation.py) | **4 633** | HTTP API, генерация пайплайнов ComfyUI, файловые операции, очереди |
  | [spec_vectorize.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/cad_recognize/spec_vectorize.py) | **4 494** | Векторизация, классификация линий, пост-обработка |
  | [providers_api.py](file:///home/project/document-invoices-ai_codex/backend/app/api/providers_api.py) | **4 316** | CRUD узлов, OAuth, тарифы, слоты, smoke-пробы, ревизии, политика SQL |
  | [settings/page.tsx](file:///home/project/document-invoices-ai_codex/frontend/app/settings/page.tsx) | **3 955** | Десятки форм настроек в одной клиентской странице |
  | [email.py](file:///home/project/document-invoices-ai_codex/backend/app/api/email.py) | **3 460** | Почтовые ящики, треды, поиск, вложения, AI-триаж, отправка |
  | [documents/page.tsx](file:///home/project/document-invoices-ai_codex/frontend/app/documents/page.tsx) | **2 995** | Таблица, фильтры, превью, загрузка, массовые операции |
- **Риск:** файлы по 4 000–6 500 строк невозможно безопасно ревьюить, они провоцируют конфликты слияния (исторический инцидент `f9b1e7dd`, вырезавший 219 строк оркестратора) и выходят за рабочий контекст моделей при делегировании разработки (`gpt-5.6-terra`).
- **Решение (`M–L`):** модульная декомпозиция по поддоменам (например, выделить `app/ai/streaming/{ollama,openai,anthropic,strata}.py` из `agent_loop.py`; разбить `db/models.py` на пакет `db/models/{documents,invoices,email,cad,engineering,warehouse}.py` с реэкспортом в `__init__.py`).

### `[P1] ARCH-03` — 304 конструкции `except ...: pass`, маскирующие сбои и создающие «молчаливые потери»
- **Доказательство:** статический AST-обход `backend/app/` зафиксировал **304 блока `except ...: pass`** (и ещё **64 пустых `.catch(() => {})`** во фронтенде).
- **Риск:** прямое нарушение главного архитектурного правила проекта («ошибка/сбой = `unknown`, а не молчаливый `0`/пустота»). Проглатывание исключений превращает сбои парсинга, недоступность сайдкаров или ошибки сериализации в пустые ответы без `structlog`-следа и метрики деградации (`log_degraded`).
- **Решение (`S–M`):** включить правило `ruff` `S110` (`try-except-pass`) и `BLE001`; заменить немые `pass` на типизированный `log_degraded(component, exc)` или явный возврат `outcome="unknown"`.

### `[P2] ARCH-04` — Размытие границ слоёв и 33 прямых цикла импортов
- **Доказательство (граф импортов из AST-сканера):**
  - Слой `domain` импортирует верхнеуровневые слои `api`, `main` и `tasks` (`domain -> ['ai', 'api', 'main', 'tasks', ...]`).
  - Слой `ai` напрямую импортирует `api` (`['app.ai.agent_loop', 'app.api.capability_router']`, `['app.ai.gateway_config', 'app.api.ai_settings']`).
  - Обнаружено **33 прямых двухмодульных цикла** (`app.ai.model_lifecycle ↔ app.ai.task_routing`, `app.ai.cad_views.pipeline ↔ extrude_body / prismatic / reprojection` и др.), которые держатся только на отложенных `import` внутри функций.
- **Решение (`M`):** ввести проверку архитектурных контрактов (`import-linter`), запретив импорты `domain → api/main` и выделив общие DTO/контракты в `app/core/contracts/`.

### `[P2] ARCH-05` — Два конфликтующих `pyproject.toml` и устаревшее описание репозитория
- **Места:** корневой [pyproject.toml](file:///home/project/document-invoices-ai_codex/pyproject.toml#L1-L31) против боевого [backend/pyproject.toml](file:///home/project/document-invoices-ai_codex/backend/pyproject.toml#L1-L65); [AGENTS.md](file:///home/project/document-invoices-ai_codex/AGENTS.md#L4) (`This repository is currently a planning workspace`).
- **Детали:**
  - Корневой `pyproject.toml` описывает `ai-manufacturing-workspace` с `PyJWT[crypto]>=2.8` и 10 пакетами, тогда как Docker собирает `backend/pyproject.toml` (`ai-workspace-backend`) с `python-jose[cryptography]>=3.3` и `passlib[bcrypt]>=1.7`.
  - В OpenAPI-схеме присутствует дублирующийся `operationId` (`Duplicate Operation ID proxy_api_comfyui_proxy__path__options` в [comfyui_proxy.py](file:///home/project/document-invoices-ai_codex/backend/app/api/comfyui_proxy.py)).
  - Документация в `AGENTS.md`, `PLAN.md`, `DEVPLAN.md` местами всё ещё называет проект «planning workspace», а `CLAUDE.md` утверждает, что `agent-script-supervisor` — единственный контейнер с `docker.sock` (фактически их 7, см. отчёт `02` и `07`).
- **Решение (`Quick Win`):** оставить в корневом `pyproject.toml` только настройки инструментов репозитория (`[tool.pytest]`, `[tool.ruff]`) без дублирующего `[project].dependencies`, исправить `operation_id` в `comfyui_proxy.py` и синхронизировать `AGENTS.md`/`CLAUDE.md`.

### `[P2] ARCH-06` — Прямая передача `worker_disable_thinking` в обход единого аксессора и потеря флагов в облачном стриминге
- **Места:** [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L337), [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L2316-L2323), [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L3586).
- **Детали:** `_call_for_compression` и `_call_provider_streaming` прокидывают сырое отрицание `disable_thinking_override=config.worker_disable_thinking`, причём ветка `elif p == "anthropic":` вообще **отбрасывает** параметры `model_override`, `disable_thinking_override`, `thinking_level_override` и `on_thinking` (подробный разбор в отчёте `03`).

### `[P2] ARCH-07` — Замусоренность корня рабочего дерева крупными артефактами
- **Доказательство (корень репозитория):**
  - `sveta-debug.apk` (**43,8 МБ**), `test.db` (**1,8 МБ**), `cleanup_test_files/` (**73 МБ**), `test-results/` (**35 МБ**), `dorabotka_eskd.txt`, `eval_results_20260524_*.json`, а также рабочие каталоги датасетов `datasets/` (**16 ГБ**) и `cad-dataset-out/` (**39 ГБ**) прямо внутри дерева проекта.
- **Риск:** раздувание контекста сборщиков/индексаторов, риск случайного включения мусора в образы или бэкапы исходников.
- **Решение (`Quick Win`):** вынести тяжёлые датасеты и APK во внешние примонтированные каталоги `/srv/aiw-datasets` / `/srv/aiw-releases`, удалить временные `test.db`, `cleanup_test_files/`, `eval_results_*.json` и ужесточить `.dockerignore` / `.gitignore`.
