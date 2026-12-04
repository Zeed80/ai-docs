---
name: project_email_client_refactor_2026_08_28
description: "Рефакторинг почтового клиента P0-P5 на ветке feature/email-client-refactor, не закоммичено"
metadata: 
  node_type: memory
  type: project
  originSessionId: e16e87d4-8610-4b1e-8210-e0dc953f72d9
  modified: 2026-08-28T06:34:00.191Z
---

Ветка `feature/email-client-refactor`, план `/root/.claude/plans/playful-bouncing-moon.md`. **Смержено в main** (PR #10 → merge commit f11b12d + фикс bb4e881), РАЗВЁРНУТО на проде. Ветка feature/email-client-refactor не удалена. (rebuild из рабочего дерева, `docker compose ... build backend frontend celery-worker celery-worker-gpu celery-worker-lora celery-beat` — это 5 РАЗНЫХ образов! + `up -d --no-deps`; миграции `20260828_0001/0002` применены entrypoint'ом).

## Живая верификация (Playwright, тестовый аккаунт claude@test.com, mint_local_session)
Реальный ящик пользователя = `svetlana` / `ptsai-sveta@mail.ru` (imap.mail.ru, password auth). Именно из-за нестандартного имени `svetlana` старый beat его не поллил → «не настроена». После деплоя — синхронизируется, `last_sync_at` пишется, письма подтягиваются. 3-панельный клиент, sandbox-iframe письма (нужен был `frame-src 'self'` для `/email` в `next.config.ts` — по умолчанию `'none'`), TipTap, AI-помощь end-to-end с локальной моделью (~40 с). Agent capabilities через AGENT_SERVICE_KEY все ОК.


## Корень «почта не настроена»
Celery beat (`celery_app.py`) опрашивал ЖЁСТКО только `procurement`/`accounting`/`general`. Ящик с любым другим `name` не опрашивался ничем. Плюс `fetch_unseen_from_mailbox` глотал все ошибки IMAP в `[]`, а `last_sync_at`/`sync_error` не писались никогда.

## Сделано (P0-P5, P5 минимально)
- **Beat → БД-driven**: `email_triage.dispatch_mailbox_polls` веером по всем активным `MailboxConfig`. `list_active_mailboxes(require_sweep=)`.
- **Миграции**: `20260828_0001` (EmailLabel/EmailThreadLabel/EmailAttachment, поля read/star/folder/references/snippet, GIN FTS `to_tsvector('russian',...)`), `20260828_0002` (EmailRule/EmailRuleLog). Проверены up+down на изолированной БД.
- **Фронт**: 3-панельный клиент `frontend/app/email/_components/`. Rich-редактор — **TipTap** (`@tiptap/react`+starter-kit+link). Список — **виртуализация** `@tanstack/react-virtual`. Входящий HTML в `<iframe sandbox="" srcdoc>` (CSP `/email` → `frame-src 'self'`, см. next.config.ts). MailSidebar сворачивается. i18n namespace `email`.
- **Отправка человеком**: `POST /api/email/send` (не gated, `may_write_mailbox`). Threading: `email_thread.py::resolve_threading_headers`+`record_outbound_message` → исходящие видны в поиске/треде (закрыт агентский гэп). `email_sender.py` шлёт In-Reply-To/References/Message-ID + вложения из `EmailAttachment`.
- **Фильтры**: `email_rules.py` (движок, вызывается из `poll_imap_mailbox` после создания EmailMessage), `api/email_rules.py` (`/api/email/rules/*`, mount ПЕРЕД `email.router` — иначе catch-all `/{email_id}` перехватывает). `RuleBuilder` в настройках почты.
- **Помощь агента = НАСТОЯЩИЙ агентский ход** (`email_compose._run_agent_email_turn` → `AgentSession`, роль `procurement_specialist`, модель из маршрутизации `AITask.EMAIL_DRAFTING`). Агент сам ищет факты инструментами. Проверено вживую: «выясни позиции по счёту УТ-2562 и напиши про наличие» → агент нашёл счёт, 2 позиции с артикулами, поставщика, договор, написал письмо, в notes отметил отсутствие e-mail поставщика. Ход идёт минутами → **async**: `POST /compose/assist` → task_id, `GET /compose/assist/{task_id}` поллинг (Celery `email.compose_assist`, очередь scheduler). Композер поллит раз в 3 с, показывает «Агент работает… N с». `generate_draft_body` (агентские email.compose/reply) — single-shot (вызывающий агент уже с инструментами). Извлечение письма из свободного ответа: `_cut_to_letter` снимает «Нашёл счёт… Готовый текст: --- Тема: …».
- **Агент**: новые действия `email.compose/reply/label/get_attachment/recognize_attachment` в `_DISPATCH`+`gateway.yml`+`capabilities.yml`+`routes.yml` (intent `email_compose`). `email` capability добавлена ролям accountant/invoice_specialist. `_store_attachment` теперь ВСЕГДА пишет `EmailAttachment`+байты. `known_domains(db)` из MailServerConfig+ящиков+поставщиков вместо хардкода `{"company.ru","company.com"}` в risk_check.
- **Fast-path «явное указание»** (`agent_loop.py::_explicit_send_authorized`): эвристика — императив (отправь/пошли/send) + адресат (@/поставщик/клиент), исключая «черновик». Обходит WS-запрос approval, но с аудитом `actor=user:explicit_instruction`. Гейт `email.send` для всех прочих случаев сохранён.
- **P5.1**: ветка `assigned_role=="agent_ingress"` в `poll_imap_mailbox` → `work_email_ingress`.
- **P5.2**: действие фильтра `auto_reply_template` — черновик по шаблону + уведомление, НИКОГДА не шлёт без человека. Авто-send сознательно не делал.
- **Починена реальная SMTP-отправка** (3 пре-существующих бага): (1) `send_email_draft` импортировал несуществующий `AsyncSessionLocal` → `_get_session_factory()()` + `run_async`; (2) эндпоинт ставил `executed=True` до задачи → `already_sent` без отправки → executed ставит только задача, идемпотентность через `with_for_update`; (3) MIME без Date/MIME-Version + некодированный Cyrillic Subject/From → mail.ru `550 invalid headers` → `formatdate`+`Header`+`formataddr`. Проверено: письмо ушло через smtp.mail.ru.

## Не сделано
- **P1.7**: активная палитра = `components/ui/command-palette.tsx` (`/api/search/hybrid`), НЕ мёртвая `components/CommandPalette.tsx` (`/api/search/unified` — такого эндпоинта нет). Email-результаты добавлены в активную через параллельный `/api/email/search`.
- `pytest` не в прод-образе (`pip install .` без `[dev]`) — ставить ad-hoc.
- Композер показывает `Name <email>` в поле «Кому» (адрес извлекается при отправке через getaddresses).

## Тесты
`test_email_client_p0/p1/p2.py`. 167 passed узкой email/mailbox/capability/approval выборкой. Пре-существующий флейк `test_work_order_metrics` при широком `-k` (проходит изолированно, не от моих тестов).

## ГОЧИ
- `/aiagent` bind-mounted в `infra-backend-1` **read-write live** — правки `aiagent/*.yml` на хосте сразу видны работающему агенту. `docker cp` в `/aiagent` падает («read-only»), но правка файла на хосте — проходит. Деплоить ветку целиком.
- backend `/app` в `infra-backend-1` НЕ примонтирован — тестировал через `docker cp` файлов → pytest → восстановление из `git show main:`.
- alembic env.py берёт DSN из `settings.database_url_sync` ← `POSTGRES_DB` env. Для scratch-БД: `-e POSTGRES_DB=emailmig_test`. **НЕ** через `DATABASE_URL` override (игнорируется).
- Инцидент (1-я итерация): миграцию по ошибке применил к боевой `aiworkspace`, откатил. Финально применена штатно через entrypoint при деплое.
- f-string с `\` в выражении — SyntaxError на Python 3.11 (контейнер), ок на 3.13 (хост). Проверять `docker exec ... python3 -c "ast.parse(...)"`.
- `Party` — поле `role` (enum supplier/buyer/both), НЕ `party_type`.


## Раунд 2 (коммит 0b59bf1)
- **Баг «отправленные во входящих»**: `record_outbound_message` создавал тред `folder="inbox"` → теперь `"sent"`. Папка «Отправленные» = треды с исходящим, кроме trash/spam.
- **Адресная книга** `EmailContact` (`/api/email/contacts/book` CRUD, автозапоминание получателей при отправке, мёрж в автодополнение). Секция в настройках.
- **Подписи** `EmailSignature` (`/api/email/signatures`, `resolve?mailbox=` → подпись ящика→личная). Композер подставляет в конец. Секция в настройках.
- **Авто-отправка фильтром** (protected): `EmailRule.auto_send` + `MailServerConfig.auto_send_enabled` (админ) + гардрейлы `_auto_send_allowed` (не на auto-submitted, не если был человеческий ответ, дневной лимит). «Политика почты» в настройках.
- **Ретеншен вложений**: beat `email.prune_attachments` (сутки), удаляет байты > `attachment_retention_days` (180) не связанные с Document.
- **Триграммы**: `pg_trgm` + GIN trgm на subject/body/contacts. Поиск находит артикулы `3SUE100220S10`, латиницу. Проверено вживую.
- Стриминг шагов агента в «Помощь агента» (Redis progress → поле `progress` в поллинге).
- Бейджи количества у папок в сайдбаре (`/api/email/folder-counts`).
- Миграция `20260828_0003`. ГОЧА: на **пустой** БД alembic использует metadata-create+stamp, минуя `upgrade()` SQL — trgm-индексы/EXTENSION на новых инсталляциях НЕ создаются (деградирует gracefully: ILIKE без индекса). На существующих БД (прод) — создаются штатно.


## Раунд 3 (коммит ff027de): адресная книга в клиенте + автодополнение
- **Адресная книга ПЕРЕЕХАЛА из настроек в почтовый клиент**: пункт «👤 Контакты» в сайдбаре → `ContactsPanel` (список с аватар-инициалами, поиск, фильтр избранное/метки, импорт/экспорт CSV, карточка контакта с «Написать письмо»). В настройках почты осталась только конфигурация (подписи + политика).
- **`RecipientInput`** — Gmail-style чип-комбобокс для Кому/Копия/Скрытая: удаляемые чипы с аватаром, выпадающий список (имя/адрес/организация/бейдж источника), навигация ↑↓ Enter/Tab/`,`/`;`, вставка нескольких адресов, валидация. Заменил нативный `<datalist>`.
- Автодополнение при пустом вводе → избранное + частые (как Gmail). История сохраняет отображаемое имя `"Пётр Смирнов" <...>`, фильтр ё/е-нечувствительный (`_norm`), ищет по получателям исходящих. `remember_recipients` берёт имя из заголовка.
- Новые API: `/api/email/contacts/tags`, `/export` (CSV), `/import` (CSV upsert).
- Тесты: name-from-history, empty-q favorites, CSV import/export.
