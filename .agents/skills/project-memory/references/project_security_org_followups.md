---
name: project_security_org_followups
description: "Отложенные задачи после security+org рефакторинга — visibility invoices/approvals, ForwardAuth, prod-верификация (на 2026-05-31+)"
metadata: 
  node_type: memory
  type: project
  originSessionId: f64f22a3-b696-4b75-82de-adeccf2013c0
---

Остаток плана после [[project_security_org_refactor]] (план-файл `/root/.claude/plans/deep-stirring-hartmanis.md`). Этапы 1–7 сделаны и запушены (коммиты `ab11741`, `07914f9`).

**Prod-домен (для пункта 3):** `ptsai.ru`, ACME-email `zeed@yandex.ru` → выставить в `infra/.env`: `TRAEFIK_DOMAIN=ptsai.ru`, `TRAEFIK_ACME_EMAIL=zeed@yandex.ru`, `CORS_ORIGINS=https://ptsai.ru`, `AUTHENTIK_EXTERNAL_URL=https://ptsai.ru`.

**Полный прогон тестов (2026-05-31):** 1087 passed, 24 failed, 39 skipped — все падения инфра/`live` (нет реальных Ollama/llama.cpp/vLLM/agent-стека) или event-loop pollution (`TestRunAsyncFix`/`extract_endpoint` проходят в изоляции). Регрессий от рефактора НЕТ.

**✅ 1. Visibility на invoices/approvals — СДЕЛАНО** (коммит `2561577`): list_invoices наследует видимость от Document через outer join; list_pending_approvals — non-managers видят assigned_to==me / requested_by==me / unassigned, admin+manager всё. Тесты `test_visibility_invoices_approvals`.

~~**1. Visibility на invoices/approvals (топ-приоритет, завершает Этап 5).**~~
- `app/api/invoices.py:list_invoices` — нет фильтра видимости. У `Invoice` нет owner/department, но есть `document_id` → наследовать видимость через join к `Document` (owner_sub/department_id). Переиспользовать `app/domain/access.py` (`apply_visibility`/`visibility_filter`).
- `app/api/approvals.py` `/pending` — показывает все pending. Логичнее: только `assigned_to == me` ИЛИ requested_by в моём отделе ИЛИ admin/manager видят всё. Approval НЕ имеет department — фильтровать по assigned_to/requested_by + org-иерархии (`domain/org.py`).
- Добавить тесты (по образцу `tests/test_visibility.py`).

**✅ 2. ForwardAuth для инфра-админок — НЕ ТРЕБУЕТСЯ (решено 2026-05-31).** MinIO (хранилище файлов) и Grafana/Prometheus (мониторинг) — внутренние админ-инструменты, наружу выставлять не нужно. В проде MinIO без host-портов, мониторинг-overlay не запущен. Доступ к консолям при необходимости — через SSH-туннель, не публично. Middleware `authentik-forwardauth` остаётся в `prod/routes.yml` (роутеры закомментированы) на случай будущей надобности.

**Prod-эксплуатация Authentik (gotchas, решено в сессии 2026-05-31):**
- Доступ в приложении = группы из JWT (`_groups_to_roles`), НЕ поле users.role. Bootstrap akadmin НЕ в группе `admins` по умолчанию → был viewer. Добавлять пользователей в группы (admins/managers/...) — это даёт роль.
- `redirect_uri` mismatch: blueprint строит URI через `!Env [TRAEFIK_DOMAIN]`; добавлен `TRAEFIK_DOMAIN` в `x-authentik-env`. Если меняешь домен — blueprint надо переприменить вручную: `ak apply_blueprint /blueprints/custom/ai-workspace.yaml` (Authentik пропускает повторное применение по хэшу файла).
- Authentik live-UI WS `/ws/client` конфликтовал с нашим `backend-ws` (`/ws`) → добавлен роутер `authentik-ws` (prio 250) в `prod/routes.yml`. Наш app-WS = `/ws/chat`.
- **Настройка Authentik API-токена — теперь из админки** (`/admin` → Интеграция, коммит `a2323a0`): `app/services/integration_config.py` хранит токен/external_url в Redis (fallback на env), эндпоинты `/api/admin/integrations/authentik` (+/test). Токен клиенту не возвращается. Раньше `AUTHENTIK_API_TOKEN` не пробрасывался в backend и юзеры из админки не провижинились в Authentik.
- Hard-delete юзеров в админке нет (только деактивация) — by design (аудит). Удалять «пустых» можно SQL.

**✅ 3. Prod go-live — СДЕЛАНО (2026-05-31, коммит `594edf7`).** Боевой `https://ptsai.ru` поднят (`make prod` = base+docker-compose.prod.yml). Чистый старт: `down -v` (стёрли 3/3/1 тест-данные), свежие секреты в `infra/.env` (gitignored), `APP_ENV=production`. Верифицировано снаружи (WebFetch): HTTPS 200, валидный Let's Encrypt, HTTP→HTTPS 308, HSTS, только 80/443.
  - **Сеть: двойной NAT** — RPi(OpenWrt, публичный 77.51.220.57, LAN 192.168.5.0/24) → ASUS TUF-AX5400(WAN 192.168.5.118, LAN 192.168.1.0/24) → сервер 192.168.1.246. Проброс по цепочке: OpenWrt firewall redirect WAN 80/443 → 192.168.5.118; ASUS port-forward → 192.168.1.246. Проверять снаружи (NAT hairpin изнутри обманчив).
  - **Грабли Traefik:** (1) статический YAML НЕ раскрывает `${ENV}` → ACME-email через env `TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_EMAIL`; (2) PathPrefix-правила без `Host()` → ACME не знает домен → добавлен `tls.domains: ptsai.ru` в `prod/routes.yml`.
  - **Топология dev/prod = A** (переключение, одна БД). Откат в dev: `cp infra/.env.dev.bak infra/.env && make prod-down && make dev`. Бэкап dev-конфига: `infra/.env.dev.bak`.
  - **Первый вход в Authentik:** bootstrap akadmin, email `zeed@yandex.ru`, пароль в `infra/.env` (`AUTHENTIK_BOOTSTRAP_PASSWORD`). `INITIAL_ADMIN_EMAIL=zeed@yandex.ru` → первый OIDC-вход этим email авто-промоутит в app-admin.

**Мелочи:** кастомный parameter-profile с именем `1` — мусорный (`DELETE /api/local-models/parameter-profiles/1`). `backend/app/ai/generated_skills/workspace_general_tool.py` — авто-генерируемый артефакт, не правка.

**Тесты:** для полного прогона нужен Redis на localhost:6379 (`docker run -d --rm --name test-redis -p 6379:6379 redis:7-alpine`) — иначе WS/agent-тесты (`tests/ai/test_agent_role_websocket.py`) падают на Error 111. Это инфра-зависимость, не регрессия. Suite использует testcontainers postgres, ~1146 тестов, медленно.
