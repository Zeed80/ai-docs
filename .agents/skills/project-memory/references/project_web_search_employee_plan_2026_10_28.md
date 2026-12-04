---
name: web-search-employee-plan-2026-10-28
description: "План доработки веб-поиска и браузера агента W0–W7 ЗАВЕРШЁН; всё в main (af187907), запушено 2026-11-22; 5/5 web-кейсов eval-world прошли"
metadata:
  node_type: memory
  type: project
  originSessionId: b8c1cdc6-e4d0-4cbb-9ac1-47cc276bb119
  modified: 2026-10-28T21:45:20.957Z
---

План: `/root/.claude/plans/web-validated-pony.md`. Все этапы W0–W7 закоммичены и слиты в `main` (2026-11-22, b5b55a2e). Приёмка: 5/5 web-кейсов eval-world. Ветка `feature/agent-web-employee` fast-forward слита, отдельной работы в ней нет.

Решения владельца 2026-10-28:
- Анти-бот: свой стек плюс необязательный пул прокси. CAPTCHA решает владелец через handoff, платного решателя нет.
- Чтение свободно; gate только на submit/login/transact — это W3.
- Облако — по назначению слота.

Сделано:
- **W0** (37768e84): модель видит все источники; конверт ToolResult сэмплируется; есть `read_source`.
- **W1** (3af1ce65): список провайдеров с RRF, Yandex/Exa/Jina/MCP, кэш, квоты, темп по хосту через Lua.
- **W2** (2026-10-29): настоящий Chrome 156 в окне на Xvfb.
  - Профили на томе `browser_profiles` по владельцу (`reader`, `login`).
  - Прокси через egress upstream (CONNECT к уже проверенному IP).
  - Человеческий ввод; кириллица идёт через CDP `dispatchKeyEvent` с кодами ЙЦУКЕН.
  - Стены бота: ожидание прохождения; «прошёл» засчитывается только при статусе текущего документа < 400.
  - Ссылки внутри iframe (`rev:n@k`), JPEG-кадры для передачи владельцу.

- **W3** (2026-10-29): чтение свободно, отправка по подтверждению.
  - Автоматический доступ на чтение `auto:read` (`*`, 500 действий, 4 ч), флажок `browser_read_autogrant`.
  - Новые `desktop_open` и `desktop_search`. Класс элемента по фактам DOM (read/submit/login/transact); на не-чтении — `needs_approval` с карточкой.
  - Хосты доступа (`grant_hosts`) уходят в браузер, и он не действует вне них. Привязку сессии через Redis убрал: падала без записи.
  - Доступ выдаёт владелец заказа или руководитель, агент — нет. Блок «Доступ браузера» на странице поручения.
  - `docs/agent-employee-delivery/tool-effect-inventory.md` должен перечислять каждую операцию каталога, иначе падает `test_capability_catalog_consistency`.

- **W5** (2ce1ac85): `app/ai/web_citations.py` — SourceRegister, номера [n], 4 AuditCode, один ремонт ответа, «⚠ Не подтверждено источниками», «Источники:». Попутно исправлены 2 дефекта: durable-чат сохранял черновик вместо answer.revised, self-refine не видел прежний ответ.
- **W6** (b7e4d51a): сноски [n] в чате, карточка поиска с источниками и таблицей фактов, web.sources в metadata сообщения.
- **W7** (f18d495a + 4dbcb8f1): eval-world sites/pump,dealer,guard,search + 5 кейсов web-*. `data/` в .gitignore — добавлять yaml через `git add -f`.
- **W4** (05125d19): `search.plan` (бриф) и `research mode=deep`, код в `app/ai/web_research.py`.
  - Факт засчитывается, только если цитата есть в тексте страницы.
  - Сверка источников: confirmed / single / conflict / missing.
  - Задача `web_research`, слот `agent_web`; не назначен — модель сотрудника.
  - Живой ход чата ставится из кода через `submit_agent_intake` (`scratchpad/chatlive.py`), без входа в браузере.
  - Ответ сотрудника однажды оборвался на полуслове — похоже на потолок вывода, не разбирал.

Живой прогон W7 (2026-11-22) нашёл два дефекта кода и один дефект стенда:
- `research mode=deep` с brief, переписанным моделью (без site/unit/why/ambiguities), отвечал 422 три раза подряд → теперь обязательные nullable-поля подставляются сами.
- read-cache в `agent_loop._execute_single_tool` гасил `desktop_read`/`desktop_observe` после смены страницы (аргументы те же) — новая страница возвращалась как already_read старой; для computer_use дедуп отключён.
- фиксированный searxng.json отдавал весь мир на любой запрос → заменён на `eval-search` (python http.server, ранжирование по словам запроса).

Грабли W2:
- `--enable-unsafe-swiftshader` ломает скриншоты Chrome в окне.
- `go_back` из bfcache не даёт `domcontentloaded` — нужен `wait_until="commit"`.
- `keyboard.type` вводит кириллицу без `keydown`.

Замер на 16 защищённых сайтах: 5 → 10 с текстом. ozon, avito и g2 режут по IP сервера — без прокси это не обойти.

**Why:** вживую из 5 источников модель видела примерно один, а браузер выдавал себя (headless, Windows-UA на Linux, без cookies).

**How to apply:** план закрыт. Полный backend-прогон: 8064 passed, 0 failed. 3 теста test_learning_injection починены (заглушка без headers=). Обрыв ответа: _finish_reason во всех stream-путях + одно продолжение, проверено вживую. Полный прогон нужно гонять с `--timeout 300` (polling-шаг в сценариях когда-то вешал прогон на 53%). Отдельные незавершённые нити: блокировка ozon/avito/g2 по IP сервера (нужен прокси). Грабля инфры: свежая сборка backend подтягивает SQLAlchemy 2.1, где postgresql:// = psycopg3, а в проекте psycopg2 → constraints.txt (sqlalchemy<2.1), иначе alembic падает и контейнер рестартит.

`tests/ai/test_learning_injection.py` (3 теста) падает и на чистом main, не от этой работы.
