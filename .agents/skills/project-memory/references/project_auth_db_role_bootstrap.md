---
name: project_auth_db_role_bootstrap
description: "Роль для RBAC берётся из БД users.role (подмешивается в JWT-роли); первый админ — INITIAL_ADMIN_EMAIL, который ОБЯЗАН быть в x-backend-env"
metadata: 
  node_type: memory
  type: project
  originSessionId: 683ca935-dfa6-4f17-87e7-64c4ae2b21a8
---

В проде (`AUTH_ENABLED=true`) `_verify_token` (`backend/app/auth/jwt.py`) строит роли из JWT-групп Authentik **И** подмешивает `users.role` из БД (`_db_role_for_sub`, union, кэш Redis `auth:role:` TTL 45с). Это нужно, потому что роли из SSO-групп часто не настроены, а app-RBAC (bootstrap-админ, админское управление ролями через `/api/admin` → `users.role`) должен действовать на каждом запросе. Инвалидация — `invalidate_active_cache(sub)` (чистит и active, и role; вызывается при смене роли/active).

Первый админ: `upsert_user` (на логине) повышает пользователя с email `INITIAL_ADMIN_EMAIL` до admin, пока ни одного активного админа нет. **`INITIAL_ADMIN_EMAIL` обязан быть в `x-backend-env` в docker-compose.yml** — иначе `settings.initial_admin_email` пуст и промоут не срабатывает (баг чистой установки, фикз 2026-06-20, коммит d561570).

Симптом, если сломано: первый SSO-пользователь = `viewer` → **403 на всех `/api/providers/*`, `/api/admin/*`** → в UI «модели нельзя назначить», хотя live-models и каталог (27) сидятся нормально. Лечение существующего пользователя без релогина: `UPDATE users SET role='admin' WHERE email=…` + `invalidate_active_cache(sub)`.

Связано: [[project_model_management_refactor_2026_06_14.md]] (provider-центричный GUI /settings/models, /api/providers/*), [[project_migration_baseline_idempotency.md]] (чистая установка).
