---
name: project_web_search_selfhosted_2026_07_24
description: Self-hosted web-поиск + просмотр страниц «как человек» для агента (SearXNG + Playwright stealth)
metadata: 
  node_type: memory
  type: project
  originSessionId: c357c0cf-ded0-40d1-9ab1-5d95ca3559ca
  modified: 2026-07-24T05:55:22.642Z
---

Полноценный self-hosted web-поиск для Светы (2026-07-24). До этого `/api/web-search/query` умел только платные API (tavily/serper/brave) по ключу.

**Две части:**
- **Поиск** — self-hosted SearXNG (метапоиск Google/Bing/DuckDuckGo/Yandex, JSON, без ключей). Дефолт `WEB_SEARCH_PROVIDER=searxng`. Платные адаптеры остались как fallback.
- **Просмотр страниц как человек** — sidecar `web-browser` (Playwright/Chromium + patchright stealth: скрыт `navigator.webdriver`, реальный UA/locale ru-RU/timezone, человекоподобные задержки). Рендерит JS, проходит базовую анти-бот защиту. Возвращает читаемый текст (trafilatura) + опц. скриншот base64.

**Файлы:**
- `backend/app/ai/web_search_config.py` — Redis-хранилище настроек (`web_search_config`), ключи шифрованы (secret_box/Fernet), env-fallback. Маска секрета с sentinel-защитой от перезаписи.
- `backend/app/api/web_search.py` — провайдер searxng + fallback-логика; `/query`, `/fetch` (прокси в web-browser), `/settings` GET/PATCH, `/settings/test`.
- `infra/web-browser/` (Dockerfile на `mcr.microsoft.com/playwright/python`, server.py, requirements) + `infra/searxng/settings.yml`.
- `infra/docker-compose.yml` — сервисы `searxng` (8080) и `web-browser` (8093) на сети `app`, env в x-backend-env.
- Агент: `_DISPATCH["search"]["browse"]` → `/api/web-search/fetch`; описано в `aiagent/skills/capabilities.yml` (поток web→browse).
- Frontend: `/settings/web-search` (вкладка в `settings/layout.tsx`).
- Тесты: `backend/tests/api/test_web_search_searxng.py` (5 passed).

**Задеплоено живьём (2026-07-24):** все 5 контейнеров healthy (searxng/web-browser/backend/frontend/celery пересобраны и подняты). Сервисы `searxng`/`web-browser` НЕ profile-gated + `restart: unless-stopped` → install.sh/update.sh (`up -d --build`) их поднимают автоматом, переживают перезапуск. Отдельной правки скриптов не потребовалось.

**Живая проверка обхода защиты:** SearXNG 49 результатов keyless; реальный сайт поставщика 200+скриншот (полный JS-рендер); **Cloudflare пройден на nowsecure.ml/nl (200 vs 403 у голого запроса)**; жёсткий Cloudflare → `bot_challenge_detected`, не пусто.

**ГОЧА-1:** прод-образ backend НЕ монтирует исходники (код в image). Для юнит-теста без пересборки: `docker cp` файлов в `infra-backend-1` + `pip install pytest pytest-asyncio` (эфемерно).
**ГОЧА-2 (тест пути агента):** capability-эндпоинт под AUTH+CSRF. Агент ходит с `X-Internal-Agent:1` + `X-API-Key: settings.agent_service_key`. Тест `search/web`+`search/browse` изнутри: `urllib` на `localhost:8000/api/agent/cap/search` с этими заголовками — работает end-to-end (searxng→browse).

**Апгрейд «deep research» (2026-07-24, та же сессия):** агент раньше останавливался на первом результате, не читал PDF, не выводил на рабочий стол. Добавлено:
- **Чтение PDF-каталогов** в sidecar (pymupdf/fitz). ГОЧА: Chromium на прямой `.pdf`-ссылке даёт `net::ERR_ABORTED` (трактует как download) → PDF по URL-хинту качается ДО `page.goto` через `context.request.get(headers={UA+full browser headers})`; серверный PDF (non-.pdf URL, content-type pdf) — из навигационного `response.body()`. Проверено на реальных прайсах (tk-gazmet/citymet/mpt-nn) — цены/артикулы/ИНН извлекаются.
- **`search/action=research`** (`/api/web-search/research`, `execute_web_research`): вложенный поиск по нескольким `queries` → пул+dedupe URL → параллельное чтение N источников (HTML+PDF) через `asyncio.gather` → сборка. `publish=true` кладёт markdown-отчёт на рабочий стол (workspace-блок `type:markdown`+`content`, рендерит `CanvasMarkdown` в agent-workspace-blocks.tsx) через `upsert_workspace_block`+`chat_bus`. Живьём: 2 формулировки → 4 источника (2 web+2 PDF) → блок `web-research-XXXX` на рабочем столе.
- Описано в capabilities.yml (queries/max_sources/publish/urls). Тесты: 8 passed.

**OCR скан-PDF (2026-07-24, та же сессия):** скан-PDF без текст-слоя теперь распознаётся. Sidecar на `pdf_no_text` растрирует страницы (`_render_pdf_images`, fitz 200 DPI → base64 PNG, поле `page_images_b64`, `pdf_ocr_pages` пажет-кап). Backend `fetch_page`: если text пусто и картинки есть — `_ocr_pdf_pages` гонит их через `chat_with_images(model=settings.ollama_model_ocr=gemma4:e4b)`, diag `ocr_applied:N`. WebFetchRequest: `ocr=True`, `ocr_max_pages=5`. ГОЧА: `OllamaResponse` поле — `.text`, НЕ `.content` (первый прогон дал `ocr_empty`). Живьём: сгенерённый кириллический скан-PDF (PIL DejaVuSans→PNG→image-only PDF, 0 текст-слоя, отдан `python -m http.server` в сети app) → `ocr_applied:1`, весь текст (цены/артикулы/ИНН) дословно за 5.5с. Тесты 9 passed.

**Фикс лени агента (2026-07-24, та же сессия):** на «найди в интернете …» агент уходил в `memory.search` (внутренний RAG), выдумывал производителя и предлагал пользователю самому лезть в каталог. Причины и фиксы:
- Не было web-route → degraded-планнер дефолтил в `data_analyst`+`memory.search`. Добавлен `intent: web_research` в routes.yml (keywords: «в интернете», «режимы резания», «каталог производ», «datasheet», «рекомендации по пластин» …; role data_analyst; skills `[search.research, search.browse]`).
- `base.md` активно направлял в старый пассивный флоу `memory.source_discover/propose` (создать proposal для человека). Переписан раздел на прямой web-research: сам research→browse первоисточника (сайт/каталог ПРОИЗВОДИТЕЛЯ, не первая ссылка/память), публикация отчёта на рабочий стол, ЗАПРЕТ фраз «зайдите в каталог сами / могу попробовать».
- «Минимум шагов» («ответь по первому результату», «максимум ОДНА попытка») резал research — добавлено исключение для web-поиска (многошаговый по природе).
- Таймауты: capability `_proxy` и worker `_execute_skill` были 30с → research (минуты) таймаутил и гонялся 3× (retry storm, 376с). Оба подняты до 300с для `/web-search/` и `search` action∈{research,browse,web}.
- ГОЧА деплоя: `/aiagent` — BIND-MOUNT с хоста (routes.yml/base.md/capabilities.yml live без пересборки, кэш по mtime); а agent_loop.py/capability_router.py в образе → нужна пересборка backend.
- Проверено `run_headless_agent_turn(...)` на реальном примере: агент вызвал search.research, открыл PDF-каталог пластин, выложил на рабочий стол таблицу режимов резания + markdown-отчёт (273с, без retry). Больше не перекладывает на пользователя. Точный producer/grade всё ещё иногда осторожничает — ограничение синтеза модели, но привязано к источникам.

**Честное ограничение:** enterprise-Cloudflare/CAPTCHA stealth не гарантированно проходит — degraded с diagnostics. OCR стоит времени (~5-8с/страница gemma4:e4b), поэтому `ocr_max_pages` кап; `ocr=False` отключает. Deep research идёт минутами (много источников+OCR) — это норма, таймауты 300с.

Связано: [[project_local_model_mgmt_verify_2026_07_23]], [[feedback_browser_verify_iframe_csp]].
