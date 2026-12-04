# 07. Аудит инфраструктуры, Docker, CI/CD, наблюдаемости и тестового контура

**Дата аудита:** 2026-12-03  
**Охват:** 26 активных контейнеров живого стека `infra-*`, 6 файлов `docker-compose*.yml`, 14 `Dockerfile`, `.github/workflows/{ci,android}.yml`, `.pre-commit-config.yaml`, `Makefile`, `maintenance.py`, мониторинг и тестовая база (**629 `pytest`**, **16 `vitest`**, **48 `Playwright`**).  
**Индекс зрелости контура:** **6.1 / 10** *(богатейший набор специализированных регрессионных гейтов в `Makefile` и атомарный потоковый бэкап томов в `maintenance.py`, но критически устаревший GitHub Actions CI, плавающие `:latest` образы хранилищ в продакшене, дублирование 6 тяжёлых образов Celery и контейнеры под `root`).*

---

## 1. Docker, Compose и эксплуатация живого стека

### `[P1] INF-01` — Плавающие теги `:latest` на критических хранилищах данных в production
- **Место:** [docker-compose.yml](file:///home/project/document-invoices-ai_codex/infra/docker-compose.yml#L198-L434) (наследуется `docker-compose.prod.yml`)
- **Доказательство (7 непиннингованных образов):**
  - `minio/minio:latest` (`#L198`) и `minio/mc:latest` (`#L215`) — особенно опасно с учётом резких ломающих изменений в upstream-релизах MinIO 2025–2026 гг.;
  - `qdrant/qdrant:latest` (`#L234`) — несовпадение минорной версии сервера Qdrant и `qdrant-client` способно сломать формат снапшотов при `docker compose pull`;
  - `ollama/ollama:latest` (`#L249`, `#L283`);
  - `searxng/searxng:latest` (`#L434`);
  - `${COMFYUI_IMAGE:-yanwk/comfyui-boot:latest}` (`#L312`).
- **Решение (`Quick Win`):** зафиксировать точные проверенные версии и digest-и всех инфраструктурных образов (аналогично тому, как уже аккуратно закреплены `postgres:16-alpine`, `redis:7-alpine`, `traefik:v3.2`, `authentik:2026.5` и `ntfy:v2.11.0`).

### `[P1] INF-02` — Критическое расхождение `.github/workflows/ci.yml` с реальной архитектурой проекта
- **Место:** [ci.yml](file:///home/project/document-invoices-ai_codex/.github/workflows/ci.yml#L25-L83) (файл не обновлялся с апреля 2026 г.)
- **Доказательство (6 поломок CI):**
  1. Устанавливает `pip install -e ".[dev]"` **без `--constraint constraints.txt`** — как зафиксировано в комментарии `backend/Dockerfile:47`, без `constraints.txt` подтягивается `SQLAlchemy 2.1`, падающая на отсутствии `psycopg` v3!
  2. Передаёт `POSTGRES_HOST: localhost` и `REDIS_URL: redis://localhost:6379/0`, но в job `backend` **вообще не объявлен блок `services: postgres / redis`**.
  3. `mypy` запущен с `continue-on-error: true` — ошибки типов игнорируются.
  4. Job `frontend` использует **Node `20`** (в то время как `frontend/Dockerfile` собирается на **Node `22-alpine`**) и запускает устаревший `npx next lint` вместо `npm run lint`, **не запуская `npm test` (`vitest`) вовсе**!
  5. В CI полностью отсутствуют быстрые контрактные гейты проекта: `validate_capability_catalog()`, `validate_gateway_grants()`, `make emg-schema-check`, `make emg-validate` и smoke-набор `PLAYWRIGHT_MOCK_API=1`.
- **Решение (`S`):** полностью переписать `.github/workflows/ci.yml` под текущий стек (Python + `constraints.txt` / `uv`, сервис-контейнер Postgres 16 или `testcontainers`, Node 22, `vitest`, `Playwright mock e2e`, `emg-schema-check` и валидация реестра навыков).

### `[P2] INF-03` — Половина контейнеров работает от `root`, а 6 воркеров Celery требуют раздельной пересборки одного и того же кода
- **Доказательства:**
  - Из 14 `Dockerfile` директива непривилегированного `USER` отсутствует (и нет сброса прав через `gosu`) в `infra/agent-script-supervisor/Dockerfile` (при том, что в него проброшен RW `docker.sock`!), `infra/gpu-temp-helper/Dockerfile` (`privileged: true`), `infra/lora-trainer/Dockerfile` и `infra/apk-builder/Dockerfile`.
  - Шесть сервисов (`backend`, `celery-worker`, `celery-worker-agent`, `celery-beat`, `celery-worker-gpu`, `celery-worker-lora`) собирают собственные теги образов из одной директории `./backend`, из-за чего `docker compose build backend` оставляет воркеры со старым кодом (постоянный источник эксплуатационных ошибок, отмеченный в `GEMINI.md`).
- **Решение (`S`):** задать единый `image: ai-workspace/backend:${TAG:-local}` с `build: ./backend` один раз (через YAML-anchor `x-backend-image`) и переиспользовать его во всех `celery-*` контейнерах, отличающихся только `command:`. Это ускорит `make prod-build` кратно и навсегда исключит рассинхрон кода между API и Celery!

### `[P2] INF-04` — Сильные бэкапы `maintenance.py`, но отсутствие регламента автоматической проверки восстановления (`Restore Drill`) и дисковых лимитов
- **Плюс:** ревизия [maintenance.py](file:///home/project/document-invoices-ai_codex/backend/app/api/maintenance.py#L1-L160) подтвердила грамотную инженерную реализацию: дамп PostgreSQL + потоковая архивация томов MinIO, Qdrant и Redis через зафиксированный `alpine:3.20` в отдельном потоке без заморозки event loop и с защитой от path traversal (`_safe_archive_name`).
- **Минус:** в рабочем дереве хоста лежат `cad-dataset-out/` (**39 ГБ**), `datasets/` (**16 ГБ**) и `backups/` (**4,8 ГБ**), а в `docker-compose.yml` не везде заданы лимиты ротации JSON-логов контейнеров (`max-size` / `max-file`) — при интенсивном стриминге логов воркеров диск NVMe может быть исчерпан.

---

## 2. Наблюдаемость (Observability) и качество тестового контура

1. **`[P2] OBS-01` — Разрыв сквозной трассировки между HTTP, Celery и LLM-провайдерами:** `CORS` и middleware прокидывают `X-Request-ID`, а `structlog` пишет структурные логи, но нет единого OpenTelemetry-контекста (`traceparent`), связывающего запрос фронтенда → `chat_runs` → задачу в `celery-worker-agent` → вызовы `Strata`/`Ollama`/облака → сайдкары `cad-kernel` и `web-browser`. Кроме того, серверный Sentry во фронтенде не инициализируется в Next.js 15 (`FE-03`).
2. **`[P2] TEST-01` — Сильный перекос тестовой пирамиды и хрупкость глобальных фикстур:**
   - Backend имеет внушительные **629 тестовых модулей**, но в `AGENTS.md` зафиксировано, что ряд профилей (`test_work_budget_work_orders.py`, `test_work_budget_verifier.py`, `test_work_budget_planner.py`) приходится запускать **отдельными процессами pytest**, так как старые тесты используют общие session-фикстуры и глобальные выборки по таблицам без `owner_key`-фильтрации.
   - На **108 588 строк фронтенда** приходится всего **16 работающих файлов `vitest`** — подавляющая часть сложных UI-экранов (`email`, `documents`, `invoices`, `warehouse`, `procurement`, `technology`) не покрыта ни модульными тестами, ни проверкой устойчивости к ошибочным ответам API (`FE-01`).
