---
name: project-mailserver-remediation-2026-07-24
description: "Mailcow УДАЛЁН 2026-10-16 (сервер + интеграция + архивы, 12637c1f); правило приватности личных ящиков остаётся"
metadata: 
  node_type: memory
  type: project
  originSessionId: fcd46893-8d2d-4d71-9933-c48de134eca2
  modified: 2026-10-16T05:06:25.977Z
---

**2026-10-16: Mailcow удалён решением владельца** (коммит `12637c1f`). Сняты контейнеры,
тома, сети и образы `mailcowdockerized`, установщики, `mailcow_api`, `mail_deploy`,
`updates/mailcow`, задание update-agent, маршрут Traefik, ветки backup/restore.
Миграция `20261016_0001` убрала колонки API и выдачи ящиков из `mail_server_config`;
остались домен, вебмейл и почтовые политики. Личный ящик из админки больше не создать,
отзыв только останавливает опрос. Страховочные архивы тоже удалены по просьбе владельца
(2026-10-16) — восстановить mailcow нельзя, только поставить заново. Каталог `infra/mailcow` (gitignored)
пользователь удалил сам 2026-10-16 (хук блокирует rm -rf). Почта проекта — imap.mail.ru. Ниже — история.

Доработка почтовой интеграции (коммит-база `800a245`), 2026-07-24. План и статус
по пунктам — `docs/mail-server-remediation-plan.md` (сделано всё, кроме 4.5
Authentik→Mailcow SSO). Mailcow на стенде НЕ установлен (`infra/mailcow` нет),
поэтому сквозная проверка установки/certdump/бэкапа не выполнялась.

**Грабли, которые стоили ошибок и не видны из кода:**
- `HTTP_PORT` из `mailcow.conf` прокидывается ВНУТРЬ контейнера: nginx-mailcow
  слушает 8080, а не 80. Traefik должен идти на `nginx-mailcow:8080`.
- `SKIP_LETS_ENCRYPT=y` отключает ACME целиком: Postfix/Dovecot остаются на
  self-signed, пока `infra/installer/mailcow-certdump.sh` не скопирует cert/key
  из `acme.json` Traefik в `data/assets/ssl/` (копия, не симлинк) и не
  перезапустит postfix/dovecot/nginx. Пересоздание контейнеров при апдейте
  сбрасывает это — certdump вызывается повторно из update-mailcow.sh.
- Пин версии живёт в `MAILCOW_TAG` (infra/.env), его читают install/update и
  `render_traefik_routes`; дублировать константу в скриптах нельзя.

**Приватность личных ящиков (правило, зашитое в код):** содержимое читает только
владелец — ни коллеги, ни админы, ни headless-агент. Точки контроля:
`backend/app/domain/email_access.py` (API), `domain/table_spec.py` (spec-таблицы
идут в SQL мимо API), `auth/acting.py` + `ai/actor_context.py` (агент действует
от имени собеседника через `X-Acting-User`). Триаж личного ящика — opt-in
(`mailbox_configs.sweep_enabled`, по умолчанию false), сбор через `BODY.PEEK` +
`last_seen_uid`, чтобы не сбивать «прочитано» у сотрудника.

**Тесты:** `backend/tests/test_email_personal_mailbox_access.py`,
`test_personal_mailbox_lifecycle.py`. ГОЧА тестов: Celery-путь ходит в БД через
свою sync-сессию (`app/db/sync_session.py`), а `get_mail_server_config()` — через
свой async-факторий; данные из откатываемой тестовой транзакции им не видны,
нужно патчить (`sync_session`, `get_mail_server_config`). Пароль из
`test_engine.url` берётся только через `render_as_string(hide_password=False)`.

Связано: [[project_section_access_2026_07_24]], [[project_deployment_mode]].
