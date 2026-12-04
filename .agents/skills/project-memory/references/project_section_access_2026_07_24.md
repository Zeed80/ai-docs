---
name: project_section_access_2026_07_24
description: Per-user allowed sections (admin assigns checkbox tree; hidden+redirect if not granted)
metadata: 
  node_type: memory
  type: project
  originSessionId: a93b7404-600d-4025-a9bc-90542d1362f1
  modified: 2026-07-24T12:25:53.375Z
---

Per-user раздел-доступ: админ галочками назначает каждому пользователю видимые
разделы/подразделы; неотмеченные скрыты из меню И заблокированы редиректом.
Задеплоено 2026-07-24 (backend live + migration + frontend rebuilt).

**Решения (выбор пользователя):** enforcement = UI-only (скрыть в sidebar +
route-guard редирект на `/`, без backend 403). Дефолт для ненастроенного юзера =
только базовый раздел `feed` («Сегодня»); админ всегда видит всё. Модель =
поштучно per-user (не шаблоны ролей).

**Хранение:** `users.section_access` JSON nullable (migration `20260724_0001`,
down_revision `20260721_0001`). NULL/[] → только base для не-админов; список =
allowlist. Резолв в `visible_section_keys(roles, section_access)`.

**ГОЧА — два каталога разделов ОБЯЗАНЫ быть синхронны по ключам:**
`backend/app/domain/sections.py` (source of truth, валидация + `/api/admin/sections/catalog`)
и `frontend/lib/nav-catalog.ts` (структура sidebar + `pathToSectionKey` для гварда).
Ключи (`inbox`,`documents`,`invoices`,`cad`,`warehouse`…) — стабильные, не
переименовывать. `admin`-раздел = admin_only (не в каталоге назначений, гейтится
ролью). `feed` = base (не назначается).

**Поток:** `/me` (UserInfo) теперь отдаёт `sections` (резолв) — jwt.py
`_db_section_access_for_sub` (Redis-кэш 45s, инвалидация в `invalidate_active_cache`).
Sidebar/CommandPalette фильтруют через `canUseSection`; `SectionGuard`
(в client-layout) редиректит. Админ-UI: чекбокс-дерево в
`/admin/users/[sub]` → PATCH `section_access` (валидируется `validate_section_keys`).

Связано: [[project_auth_db_role_bootstrap]], [[project_smoke_test_account_2026_07_10]],
[[project_deployment_mode]], [[project_migration_baseline_idempotency]].
