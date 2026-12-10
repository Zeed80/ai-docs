# 00. Сводный отчёт полного аудита проекта и Дорожная карта трансформации (Декабрь 2026)

**Дата аудита:** 2026-12-03  
**Объект:** AI Manufacturing Workspace («Света») — весь стек от исходного кода, БД и безопасности до UI/UX 92 экранов, мобильной оболочки и технологической стратегии 2026–2027 гг.  
**Режим проведения:** 100% доказательный read-only аудит (статический AST-анализ **400 973 строк кода**, инспекция живой PostgreSQL на **204 таблицы** и Qdrant на **11 коллекций**, проверка контейнеров `infra-*`, живой и mock-обход `Playwright` + `axe-core` со съёмкой скриншотов на десктопных и мобильных разрешениях).

> [!IMPORTANT]
> **Статус реализации на 2026-12-08:** базовые пакеты Этапов 1–3 выполнены в серии коммитов `42a31e7d` (Stage 1: `pwdlib` + `PyJWT`, безопасность бэкенда и 51 индекс FK), `0e1ad545` (Stage 2: Prompt Caching облака, гибридный поиск Qdrant BM25+RRF, `docker-socket-proxy`), `4e123cff` (Stage 3: Python 3.12 + `uv`, `psycopg3`, PyTorch 2.6 CAD, Multi-GPU, Batch API, OpenTelemetry), `4a53ba2d` (Stage 1–3 Frontend: безопасный `CanvasMarkdown`, `error.tsx`/`global-error.tsx`/`not-found.tsx`, двухэтажная `<textarea>` чата «Светы», React Compiler, снятие `maximumScale: 1`, разбиение `/settings`) и `a235db66` (декомпозиция ORM и импортов).
>
> Дополнительно в Пакете 1 (2026-12-08) закрыты остаточные хвосты безопасности и фонового поллинга:
> - `SEC-01`: удалён `'unsafe-eval'` из production `Content-Security-Policy` в `frontend/next.config.ts`;
> - `SEC-04`: доменное разделение ключей `HKDF-SHA256` и прозрачная ротация `MultiFernet` в `backend/app/ai/secret_box.py` (`APP_PREVIOUS_SECRET_KEYS`);
> - `SEC-06`: в `SECRET_COLUMNS` (`backend/app/ai/data_access.py`) скрыты `agent_outbox.lease_token` и `computer_use_grants.secret_ids`;
> - `FE-02` / `DB-02`: внедрён visibility-aware поллинг (`frontend/lib/use-visible-interval.ts`) на ключевых экранах (`/work-orders`, `/`, `/settings/models`, блоки рабочего стола, здоровье почты).
>
> **Серверный Rust и гибридный контур (Пакеты R1–R3 выполнены и в проде 2026-12-09):** [`09-rust-and-hybrid-roadmap.md`](./09-rust-and-hybrid-roadmap.md) (`aidocs_fastcore` PyO3, обратимый потоковый PII-шлюз `PiiTurnVault`, статические `FROM scratch` сайдкары `docker-socket-proxy` `2.12 MB` и `agent-script-supervisor` `2.41 MB`, встроенная WASM-песочница `wasmi`).

---

## 1. Интегральная оценка здоровья проекта по 8 направлениям

| № | Направление аудита | Оценка | Детальный отчёт | Краткий вердикт |
|---|---|---:|---|---|
| 1 | **Архитектура, код и контракты** | **6.5 / 10** | [01-architecture-and-code-quality.md](./01-architecture-and-code-quality.md) | Образцовый контракт `Pydantic → capabilities.yml` (0 ошибок), но гигантские файлы до 6 538 строк, 304 немых `except: pass`, 33 цикла импортов и `NameError` в `documents.py:717`. |
| 2 | **Backend, PostgreSQL/RLS и безопасность** | **6.0 / 10** | [02-backend-db-and-security.md](./02-backend-db-and-security.md) | Отличный RLS, `EffectFence` и egress-прокси браузера, но **P0 XSS в `CanvasMarkdown`** при `CSP 'unsafe-inline'`, **живой краш `passlib+bcrypt 5.0`**, **51 FK без индекса** и 7 сервисов с `docker.sock`. |
| 3 | **Агент «Света», Облако, RAG и CAD/EMG** | **7.2 / 10** | [03-ai-agent-rag-and-cad.md](./03-ai-agent-rag-and-cad.md) | Мощнейший Durable Runtime и ядро OpenCascade (`52/52 passed`), но потери `thinking`/`model_override` и кэш-токенов в облачном `Anthropic`, пустой `tool_catalog_visual` и отсутствие sparse-поиска в Qdrant. |
| 4 | **Инженерия Frontend и перфоманс** | **5.4 / 10** | [04-frontend-code-and-performance.md](./04-frontend-code-and-performance.md) | Чистый TypeScript/ESLint, но **0 файлов `error.tsx`**, 93,5% клиентских страниц, **0 использований установленного `@tanstack/react-query`** (91 сырой `fetch`, 41 `setInterval`), сломанный SSR Sentry и уязвимый `xlsx`. |
| 5 | **UI/UX, эргономика и доступность** | **5.5 / 10** | [05-ui-ux-usability-and-a11y.md](./05-ui-ux-usability-and-a11y.md) | Сжатое до **~65 px однострочное `<input>`** чата «Светы» (`«Спросит»`), ложный текст про фолбэки и `«Всегда закрыто: .»` на `/settings/models`, перегруз меню (92 страницы, `Кейс` vs `Дела`) и ошибки WCAG 2.2 AA. |
| 6 | **Мобильная вёрстка, PWA и Android** | **6.6 / 10** | [06-mobile-pwa-and-field-ux.md](./06-mobile-pwa-and-field-ux.md) | Крепкая криптозащита обновлений APK, но запрет пинч-зума `maximumScale: 1`, проверка лишь 15 из 92 страниц в мобильном e2e, вылет `+200 px` на 4 маршрутах и `allowNavigation: ["*"]` в конфиге сборки. |
| 7 | **Инфраструктура, Docker, CI/CD и тесты** | **6.1 / 10** | [07-infra-devops-ci-and-observability.md](./07-infra-devops-ci-and-observability.md) | Грамотный потоковый бэкап томов и богатый `Makefile`, но сломанный `.github/workflows/ci.yml`, теги `:latest` на MinIO/Qdrant/Ollama в проде, 6 раздельных сборок Celery и перекос тестов (629 `pytest` vs 16 `vitest`). |
| 8 | **Технологический радар (2026–2027)** | **6.8 / 10** | [08-tech-radar-2026-upgrades.md](./08-tech-radar-2026-upgrades.md) | Современный каркас (React 19, Tailwind 4, Strata, gVisor), готовый к качественному скачку за счёт `uv`, `psycopg3`, OpenAPI codegen, Qdrant Hybrid Search, Multi-GPU `vLLM` и облачного Prompt Caching. |

**Средневзвешенный индекс проекта:** **6.3 / 10** — *система уже обладает уникальной для промышленного ПО глубиной доменного и агентского ядра, а устранение выявленных узких мест переведёт её из состояния «исследовательского комбайна с острыми углами» в надёжный, быстрый и удобный промышленный продукт.*

---

## 2. Топ-15 главных находок аудита (Единый приоритизированный реестр)

| ID | Приоритет | Контур | Суть дефекта / точки роста | Трудоёмкость |
|---|---|---|---|---|
| **SEC-01** | **P0** | Security / UI | **XSS в `CanvasMarkdown`** (сырой `dangerouslySetInnerHTML` без экранирования HTML и `javascript:` ссылок) + `CSP script-src 'unsafe-inline'` на живом стенде | `Quick Win` (2 ч) |
| **SEC-02** | **P0** | Backend / Auth | **Живой краш `passlib==1.7.4` на `bcrypt==5.0.0`** внутри `infra-backend-1` (`ValueError > 72 bytes`) + устаревший `python-jose` | `S` (0,5–1 дн.) |
| **UX-01** | **P0** | UI/UX Chat | Поле ввода в правой панели «Светы» сжато иконками до **~65 px (`«Спросит»`)** и сверстано тегом `<input type="text">`, где не работает многострочный ввод `Shift+Enter` | `Quick Win` (2 ч) |
| **ARCH-01** | **P1** | Backend API | Гарантированный **`NameError: name 're' is not defined`** при веб-импорте документа (`backend/app/api/documents.py:717`) | `Quick Win` (15 мин) |
| **FE-01** | **P1** | Frontend | **Ноль файлов `error.tsx` / `global-error.tsx`** на 92 маршрутах — любое несовпадение JSON-ответа роняет всё приложение вместе с сайдбаром в белый экран `#__next_error__` | `Quick Win` + `S` |
| **DB-01** | **P1** | PostgreSQL | **51 внешний ключ без индекса** в живой БД (`invoice_lines`, `extraction_fields`, `document_versions`, `email_messages`, `action_receipts` и др.) + **406 тыс. `seq_scan`** на `work_orders` | `S` (1 дн.) |
| **UX-02/03** | **P1** | UI/UX Models & Chat | Дезинформирующая карточка про «автоматический порядок фолбэков» и оборванное `«Всегда закрыто: .»` на `/settings/models`; вечный жёлтый техбаннер и сломанные падежи `«Спросите Света»` | `Quick Win` (3 ч) |
| **AI-01/02** | **P1** | Cloud AI | Облачный стриминг `Anthropic` теряет `model_override` и `thinking`; не кэшируются 347 инструментов `tools`; в `llm_usage_receipt.v2` теряются `cache_read/creation_input_tokens`; `fail-closed` блок облака в части `E21` | `M` (2–3 дн.) |
| **RAG-01** | **P1** | Qdrant / Search | `tool_catalog_visual` содержит **`0 точек`** (при 45 029 в `tool_catalog`), сплит коллекций `4B (2560)` vs `8B (4096)` без алиасов и полное отсутствие разреженных `BM25/SPLADE` векторов (`sparse=None`) | `M` (2–3 дн.) |
| **SEC-03** | **P1** | Docker / Infra | **7 сервисов с монтированием `/var/run/docker.sock`** (вопреки `CLAUDE.md`) и единая плоская сеть `app`, объединяющая `web-browser`/`searxng` с `postgres`/`redis`/`minio` | `M` (2 дн.) |
| **INF-01/02** | **P1** | DevOps / CI | Плавающие теги `:latest` в проде (`minio`, `qdrant`, `ollama`, `searxng`) и нерабочий `.github/workflows/ci.yml` (Node 20, нет БД, нет `constraints.txt`, не гоняются `vitest`/контракты) | `S` (1 дн.) |
| **FE-02/03** | **P1** | Frontend | `@tanstack/react-query` установлен, но используется в **0 файлах** (91 сырой `fetch`, 41 `setInterval` без паузы в фоне); сломанный серверный Sentry в Next.js 15; уязвимый `xlsx@0.18.5` | `M` (3–4 дн.) |
| **MOB-01/02** | **P1** | Mobile & A11y | `maximumScale: 1` запрещает пинч-зум счетов и чертежей на смартфонах; критические ошибки WCAG 2.2 AA (`select-name`, `label`, контраст `bg-emerald-600`); вылет `+200 px` на 4 экранах `320px` | `S` (1 дн.) |
| **CAD-01/02** | **P1** | CAD Sidecars | `technical-vectorizer` работает на древнем `PyTorch 1.7.1 + CUDA 11.0` (раздутый VRAM и сбои `500`), а `cad-kernel` собирается из нестабильного `debian:sid` | `M` (2 дн.) |
| **UX-04** | **P2** | Info Arch | Навигационная перегрузка: 92 маршрута, разнобой `«Кейс»` vs `«Дела»`, два конкурирующих чата, сбитая вёрстка пункта «Технология» без иконки, 14+5 вкладок в настройках | `M` (3 дн.) |

---

## 3. Поэтапная дорожная карта реализации (План на 3 этапа)

> **Статус закрытия (2026-12-10):** основные пакеты Этапов 1–3, серверного Rust (`R1–R3.5`), а также завершающие хвосты `INF-01` (единая сборка образа `backend` для 6 сервисов), `RAG-01` (единые алиасы Qdrant и очистка осиротевших `8B` коллекций), `UX-04` (унификация «Дела» и контраст `/technology`), каталог/загрузка `.wasm`-плагинов + постпроцессор ЧПУ (`D2`) и браузерный Rust→WASM CAD-ускоритель (`D4-Web`, без Tauri) выполнены и развёрнуты в проде (подробности — в [`09-rust-and-hybrid-roadmap.md`](./09-rust-and-hybrid-roadmap.md)).

### Этап 1. Немедленные исправления и закрытие критических рисков (`Quick Wins & P0`, 2–3 дня)
1. **Безопасность и стабильность рантайма:**
   - Заменить `CanvasMarkdown` на безопасный рендер без сырого `innerHTML`, убрать `xlsx` с клиента, перевести `passlib` + `python-jose` на `pwdlib` + `PyJWT`, добавить `import re` в `documents.py:717` и обернуть `fitz.open` в `catalogs.py` в `asyncio.to_thread`.
2. **Мгновенное улучшение ежедневного UX и мобильности:**
   - Переделать композер правой панели «Светы» в двухэтажную полноширинную `<textarea>` с поддержкой `Shift+Enter`, убрать вечный жёлтый баннер в тултип, исправить фразы `«Спросите Света»`.
   - Исправить тексты в `/settings/models` (`RoutingChains` и `DataAccessCard`), починить иконку «Технология» в `sidebar.tsx`, убрать `maximumScale: 1` из `layout.tsx`, добавить `app/error.tsx` и `app/global-error.tsx`.
3. **Инфраструктурная гигиена:**
   - Зафиксировать версии образов вместо `:latest`, объединить базовый образ `backend` для всех 6 `celery-worker*`, актуализировать `.github/workflows/ci.yml`, вычистить мусор (`test.db`, `sveta-debug.apk`, `cleanup_test_files/`) из корня и накатить миграцию с 51 индексом внешних ключей в PostgreSQL.

### Этап 2. Архитектурная консолидация, Гибридное Облако и UX-схлопывание (Недели 2–4)
1. **Полноценный облачный и гибридный контур ИИ (Контур В):**
   - Включить сквозной Prompt Caching для `tools` + `system` в `Anthropic` / `OpenAI` / `DeepSeek` / `Gemini`, добавить учёт кэш-токенов в `llm_usage_receipt.v2` + дневные лимиты расходов, обобщить бюджетную границу `E21` на облачные провайдеры.
2. **Поиск Qdrant 2.0:**
   - Включить гибридный поиск `Dense + Sparse BM25` с серверным `RRF` на номенклатуре и документах, перевести коллекции на единые алиасы и проиндексировать `tool_catalog_visual`.
3. **Информационная архитектура и Frontend Data Layer:**
   - Внедрить ролевые пресеты меню (*Закупки / Инженер / Оператор ИИ*), вертикальную навигацию внутри `/settings`, автогенерацию типизированного API-клиента (`openapi-typescript` + `openapi-fetch`) и `@tanstack/react-query` (с отключением поллинга фоновых вкладок).
   - Сегментировать Docker-сети (`edge` / `data_internal` / `untrusted_egress`) и закрыть прямые монтирования `docker.sock` через `docker-socket-proxy`.

### Этап 3. Масштабирование, SOTA-стек и модульная декомпозиция (Месяц 2–3)
1. **Модернизация ядра:** переход на `uv` (`uv.lock`) + Python 3.12/3.13, `psycopg` v3 + `SQLAlchemy 2.1+`, подключение **React Compiler**, апгрейд `technical-vectorizer` на PyTorch 2.6+ / CUDA 12 и фиксация сборок `cad-kernel`.
2. **Аппаратное масштабирование (Контур Б) и пакетный ИИ:** разделение GPU-пулов (`device #0` под резидентный `vLLM v1` агента без холодных стартов + `device #1` под VLM/CAD/ComfyUI), запуск `Cloud Batch API` для массовой фоновой обработки каталогов/архивов и сквозная трассировка `OpenTelemetry GenAI`.
3. **Декомпозиция монолитных файлов:** планомерное разрезание модулей >3 000 строк (`spec_fragments.py`, `cad_trace.py`, `agent_loop.py`, `db/models.py`, `settings/page.tsx`) с фиксацией архитектурных границ через `import-linter`.
