---
name: project-session-refresh-2026-10-06
description: Сессия обрывалась каждый час (access-токен Authentik 1 ч, не продлевался); сделано продление через refresh-токен
metadata:
  type: project
---

2026-10-06: токен Authentik живёт 1 ч, кука access_token выставлялась на тот же срок — через час все запросы 401, а экраны без перехода на вход показывали это как ошибку кнопки («Не удалось сохранить настройки» в панели Strata).

Сделано (коммит 99cf32fc): scope `offline_access` (добавлен в блюпринт, применён `ak apply_blueprint /blueprints/custom/ai-workspace.yaml`), refresh-токен в httpOnly-куке path=/api/auth SameSite=Strict 30 дн, `POST /api/auth/refresh` (single-flight через Redis, `?if_expiring_within=` для keep-alive), фронт: повтор после 401 в apiFetch и lib/models/api.ts, `SessionKeeper` в app/layout.tsx продлевает каждые 10 мин. Проверено вживую на https://ptsai.ru входом тестового аккаунта.

**Why:** старые сессии refresh-куки не имеют — после выката нужен один повторный вход.
**How to apply:** перед `ak apply_blueprint` сравнить отпечаток OAUTH_CLIENT_SECRET в env воркера Authentik и в БД (блюпринт перезаписывает секрет из env). Входить в Authentik через Playwright: поле перерисовывается, `fill` теряет пароль — вводить `pressSequentially` и жать кнопку Continue. check-yaml не понимает теги блюпринтов — для infra/authentik/blueprints отдельный хук с --unsafe.
