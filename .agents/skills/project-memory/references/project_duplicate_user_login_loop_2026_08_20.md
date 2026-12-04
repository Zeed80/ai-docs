---
name: project_duplicate_user_login_loop_2026_08_20
description: Admin-provisioned placeholder user never adopted the real SSO sub on first login → duplicate row → deactivating the wrong one caused an infinite /auth/login redirect loop until Authentik rate-limited it
metadata: 
  node_type: memory
  type: project
  originSessionId: 9c7feb2d-01d3-458f-ba69-d59af1b277c8
  modified: 2026-08-20T07:31:57.050Z
---

2026-08-20: пользователь сообщил про два `users`-ряда с одним email
(`ota-sw@mail.ru`) и про то, что после деактивации одного из них попытка
залогиниться под вторым уходила в бесконечный редирект и упиралась в
`{"detail":"Too many requests"}` на `/api/auth/login?redirect_uri=...`.

**Причина дубликата**: `POST /api/admin/users` ([[backend/app/api/admin.py]]:60
`create_user`) заранее создаёт "плейсхолдер" со синтетическим `sub`
(`authentik:<pk>` или `local:<uuid>`) — комментарий в коде обещал, что
"the real sub gets updated on first OIDC login via upsert_user", но
`upsert_user` ([[backend/app/auth/user_service.py]]) искал строку только по
точному `sub`, никогда не находил совпадение (реальный OIDC `sub` — длинная
opaque-строка, не совпадает с плейсхолдером) и создавал ВТОРУЮ строку с
role="viewer" по умолчанию. Живые данные подтвердили ровно это: плейсхолдер
`authentik:9` role=engineer, `last_seen_at=NULL` (никогда реально не
логинился) + новая строка с настоящим `sub`, role=viewer, созданная в момент
попытки логина.

**Причина redirect-loop**: `/api/auth/callback` ([[backend/app/api/auth.py]])
оборачивал ВСЁ — и `_verify_token()`, и `upsert_user()` — в один
`except Exception`, который просто логировал и ставил cookie как ни в чём не
бывало. Когда `_verify_token` кидает 403 "User account is deactivated"
(`_assert_user_active` в [[backend/app/auth/jwt.py]]), это тоже проглатывалось
— cookie выставлялась для деактивированного юзера. Каждый следующий запрос
`/api/auth/me` реально получал 403 → фронт (`AuthProvider`) редиректил на
`/auth/login` → та страница безусловно шла на SSO → Authentik (сессия ещё
жива) молча редиректил обратно на callback без участия человека → цикл,
пока не сработал rate-limit самого Authentik.

**Fix**: (1) `upsert_user` при несовпадении `sub` сначала ищет строку с тем
же email и sub-префиксом `authentik:`/`local:` (плейсхолдер) и "усыновляет"
её (меняет `sub` на настоящий) вместо создания дубликата; настоящий дубликат
(два разных реальных sub на один email) не трогает, только логирует
`duplicate_email_different_identity`. (2) `callback()` теперь ловит
`HTTPException` от `_verify_token` отдельно — редиректит на
`/auth/login?error=deactivated` БЕЗ cookie, не проваливаясь в тот же
best-effort except, что и ошибки записи в БД. (3) фронтовая `/auth/login`
теперь при `?error=...` показывает текст + кнопку "попробовать снова" вместо
безусловного авто-редиректа в SSO.

**Важно, не забыть сказать пользователю**: `user.role` в БД перезаписывается
на КАЖДОМ логине по группам Authentik (`upsert_user`, `canonical_role =
pick_primary_role(info.roles)`) — это существующее поведение, не трогал.
Значит роль "engineer", вручную выставленная админом на плейсхолдере и
перенесённая мной на живую запись, слетит обратно на "viewer" при следующем
логине, если `ota-sw@mail.ru` не состоит в группе `engineers` в самом
Authentik. Нужно поправить членство в группе на стороне Authentik, а не
только в БД приложения.

**Why**: расследование причины дубликата было ключом к пониманию цикла —
без live-данных (`select * from users where email ilike ...`) это выглядело
бы как два независимых бага.

**How to apply**: при похожих "почему-то два юзера" в этом проекте сразу
смотреть `sub`-префикс (`authentik:`/`local:` = плейсхолдер от
`/api/admin/users`, никогда не логинился) и `last_seen_at` (NULL = плейсхолдер).
