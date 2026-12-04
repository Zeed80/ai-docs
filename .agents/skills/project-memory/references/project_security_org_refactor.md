---
name: project_security_org_refactor
description: Рефакторинг безопасного web-доступа (только 80/443) + модель отделов/иерархии + visibility + коллаборация (2026-05-31)
metadata: 
  node_type: memory
  type: project
  originSessionId: f64f22a3-b696-4b75-82de-adeccf2013c0
---

Большой рефакторинг безопасности и оргмодели (2026-05-31). План: `/root/.claude/plans/deep-stirring-hartmanis.md`.

**Безопасность доступа (web только через 80/443):**
- `infra/docker-compose.yml` теперь **secure-by-default**: Traefik публикует только 80/443; dev-порты (8080 dashboard, authentik 9100/9443, ML 1143x) вынесены в `docker-compose.dev.yml`. Причина: compose **складывает** `ports` между файлами — убрать оверлеем нельзя.
- Новый `infra/docker-compose.prod.yml` подменяет конфиг Traefik на `traefik.prod.yml`+`traefik/prod/` (volumes сливаются по target). `make prod` = base+prod.yml (раньше `--profile prod` не выбирал ничего).
- `traefik/prod/routes.yml`: добавлены OIDC-роуты Authentik на 443 (иначе prod-логин сломан без порта 9100), привязан security-headers. CSP НЕ в Traefik (ломает Authentik nonce-CSP) — владелец CSP это FastAPI + сам Authentik.
- HTTP→HTTPS редирект включён в `traefik.prod.yml`. Authentik blueprint: prod redirect_uris строго `https://${TRAEFIK_DOMAIN}/...`.
- `docs/production-deployment.md` — firewall, env, ForwardAuth для инфра-админок (опционально).

**Конфиг fail-closed:** `backend/app/config.py` `model_post_init` — в `APP_ENV=production` падает при dev-дефолтах секретов/`AUTH_ENABLED=false`. `infra/scripts/gen-secrets.sh`. `.env.example` переписан (AUTHENTIK_URL=internal).

**Отзыв токенов:** `app/auth/jwt.py` `_assert_user_active()` + Redis-кеш (TTL 45с, fail-open). `invalidate_active_cache()` зовётся из admin update/deactivate.

**Оргмодель (Этап 4):** `Department` модель + `User.department_id/manager_sub/title`. `app/domain/org.py` (get_subordinate_subs, is_manager_of, get_department_manager_sub). Маппинг `dept:<code>` групп в `user_service.upsert_user`. Исправлен баг: `_ROLE_PRIORITY` без technologist. Admin API CRUD отделов в `app/api/admin.py`.

**Visibility (Этап 5):** `app/domain/access.py` `apply_visibility/visibility_filter` — admin/manager видят всё; остальные: unowned(legacy)+свои+отдел subtree. Применён в `documents` и `cases` листингах. Поля `Document.owner_sub/department_id`, `WorkCase.department_id`.

**Коллаборация (Этап 6):** `CaseMember` модель+API (`/api/cases/{id}/members`). `app/domain/mentions.py` общий резолвер (comments рефакторен). Approval auto-route руководителю отдела при пустом assigned_to.

**Frontend (Этап 7):** `/admin/departments` страница + вкладка; секция «Организация» (отдел/должность/руководитель) на `/admin/users/[sub]`.

**Миграции** (`backend/migrations/versions/`, активная дир — `migrations/`, НЕ `app/db/migrations/`): `20260531_0001` departments+user org, `_0002` document/case ownership, `_0003` case_members. batch_alter_table для portability (sqlite требует имя FK).

**Тесты (testcontainers postgres, медленно):** test_org_hierarchy, test_visibility, test_departments_api, test_collaboration + расширен test_auth_jwt. 89 целевых + регресс documents/cases (71) зелёные. Не закоммичено.
