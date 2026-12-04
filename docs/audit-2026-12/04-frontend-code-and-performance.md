# 04. Аудит инженерии Frontend, архитектуры Next.js 15 / React 19 и веб-производительности

**Дата аудита:** 2026-12-03  
**Охват:** `frontend/` (299 файлов TS/TSX, **108 588 LOC**, **92 маршрута `page.tsx`**), сборка в `infra-frontend-1` (Next.js `15.3`, React `19.1`, Tailwind `4.1`), тесты `Vitest` (16 спеков) и `Playwright` (48 спеков).  
**Индекс зрелости контура:** **5.4 / 10** *(чистая компиляция `tsc --noEmit` и `eslint --quiet`, изоляция тяжёлых библиотек со страниц верхнего уровня, но полное отсутствие `error.tsx`/`loading.tsx`, 93,5% клиентских страниц, 0 использований установленного `@tanstack/react-query` против 91 сырого `fetch` и падение 10+ экранов в белый экран при несовпадении формы JSON).*

---

## 1. Ключевые метрики кодовой базы Frontend (фактические замеры)

| Показатель | Значение | Оценка |
|---|---:|---|
| Всего файлов `.ts` / `.tsx` | **299** (108 588 LOC) | Крупное enterprise-приложение |
| Маршрутов `app/**/page.tsx` | **92** | Высокая разветвлённость |
| Доля `"use client"` среди страниц | **86 из 92 (93,5 %)** | Де-факто классическое CSR SPA поверх Next.js |
| Файлов `error.tsx` / `global-error.tsx` / `loading.tsx` / `not-found.tsx` | **0 / 0 / 0 / 0** | **Критический пробел устойчивости** |
| Файлов с `@tanstack/react-query` (`useQuery`/`useMutation`) | **0** (пакет висит мёртвым грузом в `package.json`) | Архитектурный дрейф |
| Файлов с ручным `fetch(...)` / таймерами `setInterval(...)` | **91** / **41** | Дублирование, гонки, фоновый поллинг |
| Немых блоков `.catch(() => {})` | **64** | Тихое проглатывание сбоев сети |
| Суммарный вес `/app/.next/static/chunks/app` | **2,7 МБ** (крупнейшие общие чанки: `368 КБ`, `344 КБ`, `328 КБ`) | Умеренно тяжёлый старт |

---

## 2. Критические и высокоприоритетные проблемы Frontend-инженерии

### `[P1] FE-01` — Полное отсутствие `error.tsx` / `global-error.tsx` и отсутствие валидации API-ответов (падения всего интерфейса в `#__next_error__`)
- **Доказательство (живой браузерный обход 42 маршрутов):**
  В `frontend/app/` нет **ни одного** файла `error.tsx` или `global-error.tsx`. При малейшем отклонении формы ответа API (например, бэкенд или прокси вернул `{ items: [] }` вместо `[]`, либо `502`/`500` с объектом ошибки, а код без проверки `Array.isArray` вызвал `.map()` / `.filter()` / `.find()`) падает **весь корневой `RootLayout`**, снося и боковое меню, и панель «Светы» в белый экран `#__next_error__`:
  - `/handovers` → `TypeError: items.map is not a function`
  - `/work-orders` → `TypeError: orders.find is not a function`
  - `/email` → `TypeError: setup.filter is not a function`
  - `/engineering` → `TypeError: projects.map is not a function`
  - `/cad` → `TypeError: Cannot read properties of undefined (reading 'projected_models')`
  - `/studio` → `TypeError: Cannot read properties of undefined (reading 'global_active')`
  - `/settings/procedures`, `/settings/recipes`, `/settings/browser`, `/settings/cooling`, `/settings/system`, `/settings/comfyui` — аналогичные необработанные `TypeError` на вложенных полях ответа.
- **Решение (`Quick Win` + `S`):**
  1. Немедленно добавить `frontend/app/error.tsx` (внутри рабочей области `ClientLayout`, чтобы меню и чат «Светы» оставались живыми даже при сбое конкретного экрана!), `frontend/app/global-error.tsx` и `frontend/app/not-found.tsx`.
  2. Ввести единый типизированный API-клиент (см. отчёт `08`: `openapi-fetch` + нормализатор ошибок/списков), запрещающий вызывать `r.json()` без проверки `r.ok` и формы ответа.

### `[P1] FE-02` — Архитектурный парадокс данных: `@tanstack/react-query` установлен, но в 91 файле написаны сырые `useEffect + fetch` и 41 `setInterval`
- **Места:** [package.json](file:///home/project/document-invoices-ai_codex/frontend/package.json#L19) (`"@tanstack/react-query": "^5.65"`), [sidebar.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/ui/sidebar.tsx#L19-L49), [gpu-status-bar.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/gpu-status-bar.tsx) (1 411 строк!) и ещё 89 файлов.
- **Последствия в бою:**
  - Нет кэширования между переходами по разделам (каждый клик в меню заново грузит списки с нуля, страница `/settings/permissions` и `/settings/users` держали загрузку 4,7–6,2 с).
  - 41 независимый `setInterval` продолжает опрашивать сервер даже в свёрнутых/фоновых вкладках браузера (без учёта `document.visibilityState`), порождая сотни тысяч холостых запросов и `seq_scan` в БД (`DB-02`).
  - Нет `AbortController` в большинстве `useEffect` — быстрое переключение фильтров приводит к гонкам состояния (`race conditions`).
- **Решение (`M`):** подключить `QueryClientProvider` в `ClientLayout` и перевести сначала глобальные счётчики (`sidebar`, `notification-bell`, `gpu-status-bar` с `refetchIntervalInBackground: false`), а затем списочные экраны на `@tanstack/react-query`.

### `[P1] FE-03` — Нерабочая серверная конфигурация Sentry в Next.js 15 и уязвимости в зависимостях (`npm audit` + `xlsx@0.18.5`)
- **Доказательства:**
  1. При запуске Next.js 15 выводится прямое предупреждение SDK: `[@sentry/nextjs] It appears you've configured a sentry.server.config.ts file. To ensure correct functionality of the SDK, Sentry.init must be called inside instrumentation.ts` — файл `frontend/instrumentation.ts` отсутствует, серверные ошибки рендеринга и Route Handlers не перехватываются корректно.
  2. Прогон `npm audit --omit=dev` зафиксировал уязвимости в дереве `@sentry/nextjs@^8.55.2` → `@opentelemetry/core < 2.8.0` (`GHSA-8988-4f7v-96qf`, неограниченное выделение памяти в W3C Baggage) и `@babel/core <= 7.29.0` (`GHSA-4x5r-pxfx-6jf8`, Arbitrary File Read).
  3. Пакет `xlsx@0.18.5` в [package.json](file:///home/project/document-invoices-ai_codex/frontend/package.json#L43) давно заморожен в публичном реестре npm и имеет известные CVE (Prototype Pollution / ReDoS на специально сформированных прайс-листах).
  4. В [frontend/Dockerfile](file:///home/project/document-invoices-ai_codex/frontend/Dockerfile#L7) используется `RUN npm install --no-audit --no-fund` вместо воспроизводимого `npm ci`.
- **Решение (`S`):** обновить `@sentry/nextjs` до актуальной мажорной ветки с переносом инициализации в `instrumentation.ts`, заменить `xlsx` на `exceljs` (или изолировать генерацию/чтение Excel исключительно на бэкенде через `openpyxl`), заменить `npm install` на `npm ci` в `Dockerfile`.

### `[P2] FE-04` — 93,5% маршрутов помечены `"use client"` с самого верха `page.tsx` и гонка состояния в `durable-chat`
- **Детали:**
  - Только 6 страниц из 92 являются Server Components (и 4 из них — это 5-строчные `redirect(...)` в `/settings/*`). Даже статические оболочки экранов вынуждены гидратироваться целиком на клиенте.
  - Во время прогона Playwright (`5 workers`) зафиксировано нестабильное падение [durable-chat.spec.ts](file:///home/project/document-invoices-ai_codex/frontend/tests/e2e/durable-chat.spec.ts#L109): `getByRole('textbox', { name: 'Сообщение Света' })` не успевает получить `aria-label="Сообщение Света"` сразу после `page.reload()` под нагрузкой `next dev`, так как `agentName` подгружается асинхронно на клиенте, а `playwright.config.ts` запускает тяжёлый dev-сервер `npx next dev` вместо собранного `next start`.
- **Решение (`S–M`):** перевести `playwright.config.ts` в CI/аудите на `next build && next start`, передавать начальное имя сотрудника/сессию из Server Layout (устраняя мерцание `aria-label` и лишний клиентский roundtrip на старте), а `page.tsx` оставлять тонкими серверными обёртками над интерактивными клиентскими виджетами.
