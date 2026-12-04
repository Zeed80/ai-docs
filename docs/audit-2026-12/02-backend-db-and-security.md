# 02. Аудит Backend, PostgreSQL/RLS, Celery и информационной безопасности

**Дата аудита:** 2026-12-03  
**Охват:** ~75 API-роутеров (`backend/app/api/`), аутентификация/SSO (`auth/`, `oauth.py`), криптография (`secret_box.py`), изоляция ИИ (`sql_row_security.py`, `data_access.py`, `capability_router.py`), песочницы (`agent-script-supervisor`, `web-browser`), живая БД `infra-postgres-1` (PostgreSQL 16.14, **204 таблицы**, head `20261122_0001`).  
**Индекс зрелости контура:** **6.0 / 10** *(отличные архитектурные механизмы защиты ИИ — Postgres RLS, `X-Work-Effect-Fence`, DNS-rebinding-proof egress-прокси браузера — соседствуют с критической XSS-цепочкой в Canvas при `CSP 'unsafe-inline'`, живым падением `passlib+bcrypt 5.0`, 51 внешним ключом без индекса и 7 контейнерами с `docker.sock`).*

---

## 1. Сильные стороны контура безопасности и данных

1. **Строгое покрытие роутеров аутентификацией:** ревизия [main.py](file:///home/project/document-invoices-ai_codex/backend/app/main.py#L469-L709) подтвердила, что все доменные роутеры монтируются с `dependencies=[Depends(_get_current_user)]`, а вынесенные отдельно [agent_delegations.py](file:///home/project/document-invoices-ai_codex/backend/app/api/agent_delegations.py#L97), [agent_channels.py](file:///home/project/document-invoices-ai_codex/backend/app/api/agent_channels.py#L26) и `chat_runs.py` явно требуют `Depends(human_owner)` или `Depends(admin)` на каждом маршруте.
2. **Образцовый egress-прокси браузера (`E33`):** [egress.py](file:///home/project/document-invoices-ai_codex/infra/web-browser/egress.py#L49-L82) запускает Chromium с `--proxy-bypass-list=<-loopback>`, самостоятельно резолвит DNS, блокирует RFC1918/loopback/link-local/CGNAT/IPv4-mapped IPv6 и соединяется напрямую с проверенным IP-адресом, полностью закрывая класс атак DNS rebinding.
3. **Качественная изоляция `sql_full_access` и RLS:** живой SQL-аудит всех **204 таблиц** `infra-postgres-1` против [data_access.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/data_access.py#L27-L45) подтвердил, что все таблицы с паролями, ключами провайдеров, API-ключами, ящиками почты, OAuth и `chat_sessions.share_token` корректно исключены из `agent_sql_reader_full`, а на пользовательских таблицах включён `relrowsecurity = true`.
4. **Забор побочных эффектов (`E24`):** `EffectFenceMiddleware` в `main.py` и `before_commit`-проверка жетона `X-Work-Effect-Fence` предотвращают запись в БД от отменённых или устаревших попыток воркера.

---

## 2. Критические уязвимости и блокеры (`P0`)

### `[P0] SEC-01` — Stored / Prompt-Injection XSS в `CanvasMarkdown` + нейтрализованный CSP (`'unsafe-inline'`)
- **Места:**
  - [canvas-markdown.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/canvas/canvas-markdown.tsx#L7-L19), строки `44`, `70`, `93`, `132`
  - Живой HTTP-заголовок `Content-Security-Policy` (`https://localhost/`): `script-src 'self' 'unsafe-inline' 'unsafe-eval'`
- **Доказательство:**
  Функция `parseInline(text)` делает 4 regex-замены (`**`, `*`, `` ` ``, `[text](url)`) **без экранирования исходного HTML и без проверки протокола `url`**, после чего результат вставляется напрямую в DOM через `dangerouslySetInnerHTML`:
  ```tsx
  function parseInline(text: string): string {
    return text
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      // ... НЕТ экранирования <, >, &, " и НЕТ фильтрации javascript: в $2!
      .replace(/\[(.+?)\]\((.+?)\)/g, '<a href="$2" ...>$1</a>');
  }
  ```
- **Вектор атаки (AI Prompt Injection → Admin Account Takeover):** внешний поставщик присылает счёт, письмо или веб-страницу со скрытым текстом `<img src=x onerror="fetch('/api/admin/...',{method:'POST',credentials:'include'})">` или ссылкой `[Спецификация](javascript:...)`. Когда «Света» публикует выжимку на холст (`canvas`), скрипт исполняется в сессии администратора/бухгалтера, так как `CSP` разрешает `'unsafe-inline'`.
- **Дополнительные точки риска `dangerouslySetInnerHTML` для ревизии:**
  - [Composer.tsx](file:///home/project/document-invoices-ai_codex/frontend/app/email/_components/Composer.tsx#L708) (`quoted`), [address-book.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/email/address-book.tsx#L166) (`edit.body_html`), [email-templates.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/email/email-templates.tsx#L507) (`preview.body_html`), [DrawingViewer.tsx](file:///home/project/document-invoices-ai_codex/frontend/components/drawings/DrawingViewer.tsx#L253) (`_cleanSvg`).
- **Решение (`Quick Win`, < 2 ч):**
  1. Заменить самописный `CanvasMarkdown` на безопасный React-рендерер (`react-markdown` без `rehype-raw` — строит чистые React-узлы без `innerHTML` и автоматически блокирует `javascript:`/`data:` URI) либо прогонять весь HTML во фронтенде через `DOMPurify.sanitize(..., { FORBID_TAGS: ['script', 'style', 'iframe', 'object'] })`.
  2. Перевести Next.js CSP на nonce-политику (`script-src 'self' 'nonce-...' 'strict-dynamic'`), убрав `'unsafe-inline'` и `'unsafe-eval'` из production.

### `[P0] SEC-02` — Живой краш локального хеширования паролей в контейнере (`passlib 1.7.4` + `bcrypt 5.0.0`)
- **Место:** [backend/pyproject.toml](file:///home/project/document-invoices-ai_codex/backend/pyproject.toml#L26) (`passlib[bcrypt]>=1.7` без верхней границы `bcrypt`)
- **Живое доказательство из работающего `infra-backend-1`:**
  ```text
  AttributeError: module 'bcrypt' has no attribute '__about__'
  PASSLIB_BCRYPT_CRASH: ValueError: password cannot be longer than 72 bytes, truncate manually if necessary
  ```
  В образ `infra-backend-1` установились `passlib==1.7.4` (не обновлялся с 2020 г.) и `bcrypt==5.0.0`. При первом же вызове `CryptContext(schemes=["bcrypt"]).hash(...)` внутренний self-test `passlib` передаёт тестовую строку > 72 байт и падает с необработанным `ValueError`. Также там же используется заброшенный `python-jose==3.5.0`.
- **Решение (`S`):** полностью удалить `passlib` и `python-jose`; перейти на активно поддерживаемые **`pwdlib[argon2,bcrypt]`** (с прозрачной проверкой старых `bcrypt`-хешей и записью новых в `Argon2id`) и **`PyJWT[crypto]`** / **`joserfc`**.

---

## 3. Высокоприоритетные проблемы безопасности, БД и производительности (`P1`)

### `[P1] DB-01` — 51 внешний ключ в живой PostgreSQL не имеет индекса
- **Живое доказательство (`pg_constraint` vs `pg_index` в `infra-postgres-1`):**
  Обнаружена **51 колонка внешнего ключа без ведущего индекса**, включая самые горячие таблицы документооборота и агентского рантайма:
  - **Документы и счета:** `document_versions.document_id`, `document_extractions.document_id`, `document_links.document_id`, `extraction_fields.extraction_id`, `invoice_lines.invoice_id`, `invoices.supplier_id`, `invoices.buyer_id`, `price_history_entries.invoice_id`, `price_history_entries.supplier_id`, `supplier_contracts.document_id`.
  - **Почта, склад и BOM:** `email_messages.thread_id`, `email_rule_logs.message_id`, `email_contacts.party_id`, `warehouse_receipts.{document_id,invoice_id,supplier_id}`, `warehouse_receipt_lines.{inventory_item_id,invoice_line_id}`, `bom_lines.{canonical_item_id,norm_card_id}`.
  - **Durable Runtime:** `chat_logical_actions.attempt_id`, `action_receipts.attempt_id`, `durable_chat_runs.{user_message_id,result_message_id,source_binding_id}`, `verified_commit_decisions.event_id`, `email_triage_results.work_order_id`.
- **Последствия:** при росте архива до десятков тысяч счетов и писем каждый `JOIN`, подгрузка строк счёта/полей извлечения и каждое каскадное удаление `DELETE` будут выполнять `Seq Scan` с удержанием блокировок таблиц.
- **Решение (`S`):** выпустить одну миграцию Alembic с `CREATE INDEX CONCURRENTLY` для всех 51 внешних ключей и добавить автоматический тест схемы `test_all_foreign_keys_are_indexed.py`.

### `[P1] DB-02` — Экстремальная частота `Seq Scan` от фоновых поллеров (`work_orders`: 406 852 сканирований)
- **Живое доказательство (`pg_stat_user_tables` за ~2 суток аптайма контейнера):**
  - `work_orders` (331 строка) — **406 852 `seq_scan`**, `work_steps` (592 строки) — **359 008 `seq_scan`**;
  - `mailbox_folders` (11 строк) — **139 165 `seq_scan` (`idx_scan = 0`)**;
  - `users` — **108 706 `seq_scan` (`idx_scan = 0`)**;
  - `email_messages` — **71 106 `seq_scan`**, `quarantine_entries` — **66 766 `seq_scan`**, `approvals` — **54 867 `seq_scan`**.
- **Причина:** комбинация частого Beat-диспетчера (`work.dispatch_ready`), почтового синка и клиентских `setInterval(fetch, 30_000)` без частичных индексов (`WHERE status IN ('ready', 'retry_scheduled')`) и без Redis/LISTEN-NOTIFY сигнализации о наличии работы.
- **Решение (`S–M`):** добавить покрывающие partial-индексы под запросы `dispatch_ready` и перевести пробуждение воркера на гибрид «событийный пинок в очередь при создании/изменении шага + редкий страховочный sweep раз в 30–60 с».

### `[P1] SEC-03` — 7 контейнеров с проброшенным `/var/run/docker.sock` и единая плоская сеть `app`
- **Места:** [docker-compose.yml](file:///home/project/document-invoices-ai_codex/infra/docker-compose.yml#L951-L1383)
- **Доказательство:** вопреки записи в `CLAUDE.md` («`agent-script-supervisor` — единственный с Docker socket»), сокет хоста смонтирован сразу в **7 сервисов**: `backend` (RW), `agent-script-supervisor` (RW), `authentik-worker` (RW), `celery-worker` (`:ro`), `celery-worker-gpu` (`:ro`), `celery-worker-lora` (`:ro`), `traefik` (`:ro`), плюс `gpu-temp-helper` запущен с **`privileged: true`**.
  > Флаг `:ro` на Unix-сокете `/var/run/docker.sock` **не ограничивает** отправку HTTP `POST /containers/create` с монтированием `/` хоста — любой из этих 7 контейнеров фактически эквивалентен `root` на хост-машине.
- **Плоская сеть:** все 30 сервисов (кроме `cad-code-runner`) находятся в одной сети `app` — в том числе `web-browser`, `searxng`, `comfyui`, `postgres`, `redis` (с пустым дефолтом `REDIS_PASSWORD`), `minio` и `qdrant`.
- **Решение (`M`):**
  1. Поставить легковесный `docker-socket-proxy` (Tecnativa / HAProxy ACL) с гранулярными правами: `traefik` — только чтение `CONTAINERS`; `backend` — только старт/стоп именованных контейнеров моделей (`strata`, `vllm-server`, `llama-server`); убрать `docker.sock` из `celery-worker*` вообще.
  2. Разделить сеть Compose на три сегмента: `frontend_edge`, `data_internal` (`postgres`, `redis` с обязательным паролем, `minio`, `qdrant` — `internal: true`), `untrusted_egress` (`web-browser`, `searxng`).

### `[P1] BACK-01` — Синхронные блокирующие вызовы `fitz.open` и `ezdxf.readfile` внутри `async def`
- **Места:**
  - [catalogs.py](file:///home/project/document-invoices-ai_codex/backend/app/api/catalogs.py#L706) (`get_catalog_page_image` вызывает синхронный `fitz.open` и рендеринг PDF-страницы прямо в event loop одного процесса `uvicorn`!)
  - `backend/app/tasks/catalog_pages.py` (`#L213`, `#L351`, `#L574`, `#L1143`) и `backend/app/tasks/drawing_analysis.py` (`#L1855`, `#L1915`, `#L1976`, `#L2528`).
- **Последствия:** пока рендерится крупная страница PDF-каталога на `/api/catalogs/.../image`, единственный event loop `backend` блокируется для всех остальных запросов (`/health`, чат, авторизация).
- **Решение (`Quick Win`):** обернуть CPU/IO-тяжёлый рендеринг PyMuPDF/`ezdxf` внутри `async def` в `await asyncio.to_thread(...)`.

---

## 4. Среднеприоритетные замечания безопасности (`P2`)

1. **`SEC-04` — Вывод ключа шифрования без KDF и отсутствие ротации в `secret_box.py`:** в [secret_box.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/secret_box.py#L28-L29) ключ Fernet строится как `SHA-256(settings.app_secret_key)` (тот же секрет, что и для сессий, без доменного разделения `HKDF` и без `MultiFernet([new_key, old_key])` для бесшовной смены ключа).
2. **`SEC-05` — Безусловное доверие прокси-заголовкам `--forwarded-allow-ips "*"`:** в [backend/Dockerfile](file:///home/project/document-invoices-ai_codex/backend/Dockerfile#L73) разрешена подмена `X-Forwarded-For` / `X-Forwarded-Proto` от любого контейнера плоской сети `app` (стоит сузить до подсети Docker/IP контейнера `traefik`, чтобы исключить обход IP rate-limiter'а).
3. **`SEC-06` — Уточнение скрытых колонок `data_access.py` и `FORCE ROW LEVEL SECURITY`:** добавить в `SECRET_COLUMNS` колонки `agent_outbox.lease_token` и `computer_use_grants.secret_ids`, а также проверить `ALTER TABLE ... FORCE ROW LEVEL SECURITY` на чувствительных таблицах на случай запуска запроса от владельца таблицы.
4. **`SEC-07` — Ошибка входа `redirect_uri origin is not allowed` при локальном обращении `https://localhost/auth/login`:** браузер редиректится на `/api/auth/login` и получает сырой JSON 400 на белом экране вместо человекопонятной страницы с подсказкой корректного домена стенда (`ptsai.ru`) или разрешения `localhost` в списке допустимых dev/admin origins.
