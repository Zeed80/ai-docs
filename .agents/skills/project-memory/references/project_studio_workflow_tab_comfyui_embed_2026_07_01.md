---
name: project_studio_workflow_tab_comfyui_embed_2026_07_01
description: "Вкладка «Воркфлоу» студии: компактный список справа + встроенный живой ComfyUI через authenticated backend-proxy; клик мгновенно грузит граф на канвас (playwright-verified)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1894f979-fd1a-4337-bf23-7f3e40e6d7fa
---

По запросу пользователя переработана вкладка «Воркфлоу» в `/studio`
(`frontend/components/studio/WorkflowPanel.tsx`): список наших сохранённых
Workflow-записей — справа, компактный (однострочные пункты по категориям),
клик открывает панель деталей/действий снизу (slide-up через transform).
Основное поле — встроенный ЖИВОЙ ComfyUI (iframe), ноды видны и редактируются
тем же UI, что и в самом ComfyUI.

**ComfyUI работает на отдельном on-prem узле** (бэкенд ходит по внутреннему
`host-gateway:8188`, браузер не видит) → backend-прокси через FastAPI
(`backend/app/api/comfyui_proxy.py`, `/api/comfyui-proxy/*`), не Traefik-роут/
поддомен — держит ComfyUI (полный UI, шире графа) за нашей же авторизацией,
без нового DNS/TLS. iframe same-origin → httpOnly `access_token`-кука уходит
автоматически, `get_current_user` уже поддерживает и HTTP, и WebSocket (общий
`HTTPConnection`). Фронтенд ComfyUI сам вычисляет `api_base` из
`location.pathname.split('/').slice(0,-1).join('/')` — REST и WS корректно
попадают под префикс, если iframe src оканчивается на `/`.

## Клик по воркфлоу реально грузит граф на канвас (не просто сохраняет файл)

Первая версия (в этом же сеансе) только пушила граф в `userdata/workflows`
ComfyUI и просила пользователя найти его через меню Workflow → Open —
пользователь явно попросил переделать: "всё должно открываться в нашем
приложении". Решение: `postMessage`-мост в `window.comfyAPI.app.app.
loadApiJson(graph, name)` — ТОТ ЖЕ вызов, которым сам ComfyUI открывает
API-format JSON при перетаскивании файла на канвас (найдено чтением
собственного минифицированного бандла ComfyUI: `if(this.isApiJson(e))
{this.loadApiJson(e,r);return}` в его file-drop handler). Наш
`ComfyWorkflow.graph` уже в этом формате — конвертация не нужна.

**Живая браузерная проверка (Playwright, установлен в сессии, реальный прод
через ptsai.ru) нашла и потребовала исправить 5 препятствий, ни одно из
которых НЕ проявлялось в httpx-тестах** (CSP/rate-limit/framing — чисто
браузерные механизмы, invisible без реального браузера):

1. **CSP `script-src 'self'`** блокировал inline `<script>` моста — вынесен
   во внешний файл того же origin: `GET /api/comfyui-proxy/__bridge.js`,
   зарегистрирован ДО catch-all прокси-роута (Starlette матчит HTTP-роуты по
   порядку объявления, `/{path:path}` иначе бы его затенил и проксировал
   апстриму).
2. **Traefik `rate-limit`** (100/s burst 50, `infra/traefik/prod/routes.yml[.template]`)
   душил десятки статических запросов ComfyUI на одну загрузку страницы —
   новый Traefik-роут `backend-comfyui-proxy` (`PathPrefix(/api/comfyui-proxy)`,
   priority 150 > backend-api's 100) без rate-limit/security-headers middleware.
3. **Глобальный app-CSP** (`script-src 'self'`, без eval/wasm/blob-workers) —
   тяжёлый Vue-фронтенд ComfyUI не грузится без `unsafe-eval` (ICU
   message-format в его i18n-либе), `data:`-WASM и `blob:`-воркеров — легче и
   надёжнее выключить CSP целиком для `/api/comfyui-proxy/*`
   (`backend/app/middleware/security.py`, `_CSP_EXEMPT_PATH_PREFIXES`), чем
   гнаться за точной строкой разрешений, которая меняется с каждым
   апдейтом ComfyUI. Обоснование: CSP защищает от XSS В НАШЕМ контенте,
   не от доверенного self-hosted сервиса за своей же auth.
4. **CSRF-мидлварь** блокировала (403) внутренние POST/PUT-запросы самого
   ComfyUI (настройки, userdata, custom-node расширения) — оно физически не
   может подписать их нашим `X-CSRF-Token`, не знает о его существовании.
   Исключено в `backend/app/middleware/csrf.py`. Не голая дыра:
   `access_token` — `SameSite=Lax` (`app/api/auth.py`), кросс-*сайтовые*
   запросы уже не несут куку на уровне браузера — это и есть реальная угроза,
   от которой защищает CSRF; сам роут всё ещё за `get_current_user`.
5. **Next.js собственный `frame-src 'none'` + `X-Frame-Options: DENY`**
   (`frontend/next.config.ts`) — глобально запрещает ЛЮБОЕ фреймирование
   отовсюду; блокирует iframe МОЛЧА на клиенте (ни один network-запрос даже
   не уходит — распознаётся по `chrome-error://chromewebdata/` без единого
   отклика/ошибки сети). Точечно ослаблено до `frame-src 'self'` ТОЛЬКО для
   `/studio` (отдельная запись в `headers()`), остальные страницы не тронуты.

**Тайминг-баг в самом мосте**: `app.rootGraph` существует почти сразу после
буста ComfyUI, но регистрация ВСЕХ типов нод (core + каждый custom-node
пакет) — асинхронный процесс, продолжающийся ЕЩЁ несколько секунд ПОСЛЕ
готовности `rootGraph`. Вызов `loadApiJson` в этом окне не бросает исключение
и не пишет ошибку — просто молча создаёт ПУСТОЙ граф (каждый `Cr.createNode
(class_type)` возвращает falsy для ещё-не-зарегистрированного типа, `r&&(...)`
тихо пропускает). Эмпирически подтверждено: тот же вызов с ручным 12-секундным
ожиданием — успех (16/16 нод), без ожидания — 0/16, без единой ошибки в обоих
случаях. Мост теперь не просто ждёт существования `app.loadApiJson` (готово
почти сразу) — вызывает её и проверяет ФАКТИЧЕСКИЙ прирост числа нод,
повторяя каждую секунду до 25 раз.

`POST /api/image-gen/workflows/{id}/push-to-comfyui` (сохранение в
`userdata/workflows/{slug}.json` ComfyUI, его штатный REST API) оставлен как
вторичное действие «Сохранить в файлы ComfyUI» (персистентность/видимость в
собственном браузере воркфлоу ComfyUI) — отдельно от мгновенной загрузки на
канвас через postMessage, которая теперь основной путь "открытия".

**Полностью проверено живым Playwright-тестом через РЕАЛЬНУЮ страницу
`/studio`** (не синтетический httpx-тест): клик по воркфлоу в правом списке
→ граф из БД (16 нод: KSampler/VAEDecode/UNETLoader/...) появляется на
канвасе встроенного ComfyUI. Браузер+Chromium установлен в venv
`/tmp/pw-venv` для этой сессии (не персистентно, если нужно повторить в
новой сессии — `pip install playwright && playwright install --with-deps
chromium`, ~300MB).

Тесты: `backend/tests/api/test_comfyui_proxy.py` (12 — httpx.MockTransport
для инъекции/проксирования + отдельные unit-тесты на CSP/CSRF exemption,
MagicMock-паттерн для CSRF аналогично `test_auth_jwt.py`).

## Найденный после (пользователь): LoadImage-нода показывала битый файл

Наши шаблоны хранят `image="input.png"` в LoadImage-нодах — чисто
структурный плейсхолдер (никогда не читается: `build_workflow()` при
реальной генерации всегда перезаписывает его настоящей загрузкой, см.
`comfyui_client.py`). Но при открытии воркфлоу на канвасе через
postMessage→`loadApiJson` это значение форсировалось на виджет буквально —
на сервере без файла с именем ровно "input.png" нода показывала битую
иконку. Исправлено с двух сторон: `stripPlaceholderImageInputs()` во
фронтенде (`WorkflowPanel.tsx`, перед postMessage) и
`_strip_placeholder_image_inputs()` на бэкенде (`image_generation.py`,
для push-to-comfyui) — убирают `inputs.image` у LoadImage-нод, ComfyUI сам
подставляет виджету свой обычный дефолт (первый реально существующий файл).
Подтверждено живым Playwright-тестом (значение виджета сменилось с
"input.png" на реальный файл сервера).

Второе сообщение пользователя в той же сессии ("File upload failed 401" при
клике на иконку папки в LoadImage) — не удалось надёжно воспроизвести
(стандартный upload через `input[type=file]` вернул 200); пользователь
сообщил "заработало" до завершения диагностики. Вероятные версии (не
подтверждены): access_token TTL всего 1 час
(`infra/authentik/blueprints/ai-workspace.yaml`, `access_token_validity:
"hours=1"`) без silent-refresh механизма нигде в приложении — долгая
интерактивная сессия в новой вкладке «Воркфлоу» больше подвержена этому,
чем обычные короткие запрос-ответ страницы; ИЛИ это была не наша логика
вообще, а отдельная иконка от extension ComfyUI-S3-IO (виден
`s3_io_upload.js` в загрузках) со своей S3-аутентификацией. Если повторится —
проверить именно эти два направления.
