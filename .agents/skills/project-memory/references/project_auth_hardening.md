---
name: project-auth-hardening
description: "Auth hardening (2026-05-23): глобальный _auth dependency, apiFetch, 401-редирект, RBAC в cases"
metadata: 
  node_type: memory
  type: project
  originSessionId: e231b3ed-aa73-4fdd-a7b0-c0cdf179e928
---

Auth hardening завершён (2026-05-23), коммит 6d64528. Authentik SSO включён (коммит 40cb505). Порты убраны из фронтенда (коммит ee43dc4).

**Why:** Все ~40 API роутеров были незащищены — get_current_user нигде не вызывался.

**Backend changes:**
- `main.py`: добавлен `_auth = [Depends(get_current_user)]` ко всем `include_router()` кроме трёх публичных (health, auth, agent WebSocket). Один коммит защищает всё API.
- `cases.py`: `current_user.sub` вместо строки "system" в аудитных записях; RBAC-проверка на `decide_case_approval` (manager или admin); убраны поля `created_by`/`added_by` из тел запросов (теперь берётся из токена).

**Frontend changes:**
- `auth-context.tsx`: при `fetchMe()` → null (истёкший/отсутствующий токен) редирект на `/auth/login?next=...`
- `auth.ts`: добавлен `apiFetch()` — враппер с `credentials:"include"`, CSRF-заголовками, обработкой 401 → redirect to login
- `cases/[caseId]/page.tsx`, `cases/page.tsx`, `page.tsx`: переведены на `apiFetch`

**SSH-туннель поддержка (2026-05-23, коммит 62681ef):**
- Проблема: `AUTHENTIK_EXTERNAL_URL` был hardcoded (localhost), но через SSH-туннель браузер видит localhost:8080
- Решение: `auth.py` строит authorize URL из `redirect_uri` параметра (= `window.location.origin`)
  → authorize URL всегда совпадает с портом браузера
- Blueprint: redirect_uris используют `matching_mode: regex` (НЕ regexp — неверный вариант!)
  → regex pattern: `http://(localhost|127\.0\.0\.1|\d{1,3}...\d{1,3})(:\d+)?/auth/callback`
- Пользователь подключается: `LocalForward 8080 127.0.0.1:80` → всё работает через порт 8080

**Authentik 2024.12 API changes (важно!):**
- Authorize endpoint: `/application/o/{slug}/authorize/` → `/application/o/authorize/` (slug убран)
- JWKS endpoint: `/application/o/{slug}/.well-known/jwks.json` → `/application/o/{slug}/jwks/`
- Login flow UI: `/if/flow/...` → `/flows/-/...` (Traefik нужен маршрут `/flows/`)
- Canonical source of truth: `/application/o/{slug}/.well-known/openid-configuration`

**Port-free setup (2026-05-23, коммит ee43dc4):**
- Authentik роутится через Traefik port 80: `/application/`, `/if/`, `/flows/`, `/.well-known/`, `/static/dist/`, `/static/authentik/`, `/media/` → priority 300
- `/api/v3/` → Authentik priority 250 (выше чем /api→backend priority 100)
- `AUTHENTIK_WEB__TRUSTED_PROXY_CIDRS` = приватные сети Docker (trust X-Forwarded-*)
- `AUTHENTIK_EXTERNAL_URL=http://localhost` (без порта, через Traefik)
- `getAiAgentWebSocketUrl()` в браузере: same-origin `/aiagent-ws` (не хардкод :18789)
- Единственный нужный порт — 80 (Traefik). Port 9100 опционален (прямой доступ к Authentik Admin)

**Authentik SSO (2026-05-23, коммит 40cb505):**
- `infra/.env` — единственный `.env`, читаемый Docker Compose (project dir = infra/, т.к. первый -f файл = infra/docker-compose.yml). Корневой `.env` только для локальной разработки без Docker.
- blueprint `ai-workspace.yaml` исправлен: добавлен `invalidation_flow` (обязательно в 2024.12), `redirect_uris` переведён в list-формат с `matching_mode: strict`.
- `config.py`: поле `authentik_external_url` (для split-brain: браузер обращается на localhost:9100, контейнер — на authentik-server:9000).
- `auth.py`: login redirect использует `authentik_external_url` (не internal URL).
- `OAUTH_CLIENT_SECRET` должен быть в `infra/.env` до первого запуска воркера — иначе blueprint применится с пустым секретом. Если это произошло — `UPDATE authentik_providers_oauth2_oauth2provider SET client_secret = '...' WHERE client_id = 'ai-workspace'`.
- Текущий `OAUTH_CLIENT_SECRET`: `I7XsG52r5vKxa8e0DPsTvcNwCNbkZzGCYvd2XkDR2I6qzjf6C3cyPA`

**User management (2026-05-23, коммит f71e56a):**
- Создание пользователя: `POST /api/admin/users` теперь также создаёт пользователя в Authentik через `/api/v3/core/users/` (если `AUTHENTIK_API_TOKEN` задан). Поле `password` опционально.
- Сброс пароля: `POST /api/admin/users/{sub}/set-password` → вызывает Authentik `/api/v3/core/users/{pk}/set_password/`
- Сервис: `backend/app/services/authentik_api.py` — `provision_user`, `find_user_by_email`, `set_password`
- AUTHENTIK_API_TOKEN = `2fa8a688a7af46cbe7e870b0a6fa3d67ca6fe49a5b1db0d317caac39ea14` (создан в Authentik как `ai-workspace-backend-token`)
- Logout: `POST /api/auth/logout` возвращает `{status, logout_url}` — URL Authentik end-session endpoint. Frontend делает `window.location.href = logout_url` для полного выхода из SSO (иначе автологин).
- Безопасность: CSP включён в Next.js headers и backend middleware; APP_SECRET_KEY и CSRF_SECRET заданы в infra/.env

**Authentik admin account (2026-05-23):**
- Bootstrap user: `username=akadmin`, `email=admin@company.com`, `password=changeme_in_production`
- Bootstrap env vars (`AUTHENTIK_BOOTSTRAP_*`) применяются только при первой инициализации БД. Если БД уже была создана — используй Django shell:
  ```bash
  docker exec infra-authentik-worker-1 ak shell -c "
  from authentik.core.models import User
  u = User.objects.get(username='akadmin')
  u.set_password('NEW_PASS'); u.email = 'NEW_EMAIL'; u.save()
  "
  ```
- `akadmin` добавлен в группу `admins` (blueprint-группа) через `u.ak_groups.add(g)` → токен содержит claim `"groups": ["admins"]` → роль `admin` в приложении
- Для добавления в группу: `Group.objects.get_or_create(name='admins')` + `u.ak_groups.add(g)` (группа может уже существовать из blueprint)

**Key notes:**
- В dev-режиме (`AUTH_ENABLED=false`) `get_current_user` возвращает `_DEV_USER` (admin) — все тесты проходят без изменений
- Публичные роутеры: `health.router`, `auth.router` (login/callback/logout), `agent.router` (WebSocket)
- RBAC для approve работает: `UserRole.manager` или `UserRole.admin`; в dev-режиме `_DEV_USER` всегда admin
- `GET /api/auth/me` → 401 (prod) или `{sub: "dev-user", ...}` (dev)

**How to apply:** Чтобы добавить новый защищённый роутер — добавить `dependencies=_auth` в `include_router()` в main.py. Не нужно трогать каждый endpoint.
