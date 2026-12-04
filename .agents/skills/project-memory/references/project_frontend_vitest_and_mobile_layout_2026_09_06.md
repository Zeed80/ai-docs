---
name: project-frontend-vitest-and-mobile-layout-2026-09-06
description: На фронте появились unit-тесты (vitest) и e2e-проверка мобильной раскладки; мобильное приложение — WebView поверх того же сайта
metadata: 
  node_type: memory
  type: project
  originSessionId: bd03335c-5a0d-4d51-ad97-55b804102a32
  modified: 2026-09-06T04:46:28.407Z
---

6 сентября 2026 на фронтенде впервые появился юнит-раннер: **vitest + jsdom +
Testing Library**, конфиг `frontend/vitest.config.mts` (именно `.mts` — package.json
не объявляет `type: module`), тесты в `frontend/tests/unit/`. Запуск:
`npm test` в `frontend/`, `make test-frontend`, и он же входит в `make test` и в
pre-commit (хук «Vitest (frontend)», ~3 с). Playwright остаётся отдельно:
`testDir` = `tests/e2e`, vitest берёт только `tests/unit`.

**Мобильное приложение не имеет своего UI.** `mobile/` — Capacitor-оболочка,
WebView поверх живого сайта; «проверить совместимость с приложением» = прогнать
интерфейс на 320–412 px. Закреплено в `frontend/tests/e2e/mobile-layout.spec.ts`
(15 страниц × 2 ширины): падает при горизонтальном переполнении, элементы внутри
контейнера с `overflow-x: auto` из проверки исключены — широкая таблица со своим
скроллом это норма.

**Why:** без раннера чистые функции фронта не проверялись вообще, а мобильную
раскладку никто не открывал глазами — ломалась она предсказуемо и одинаково.

**How to apply:** новые чистые функции и примитивы UI покрывать в `tests/unit`;
при правке любой строки `flex items-center` в шапке или панели действий сразу
проверять `PLAYWRIGHT_MOCK_API=1 npx playwright test mobile-layout`. Общий мок
пустого API для e2e без бэкенда — `tests/e2e/helpers/mock-api.ts`.

Единственная причина всех четырёх найденных дефектов раскладки: `flex
items-center` без `flex-wrap` и без `min-w-0` — flex-элемент по умолчанию не
сжимается уже своего содержимого. См. [[project-models-ui-audit-remediation-2026-09-05]].
