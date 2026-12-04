---
name: project_user_edit_encoding_and_authentik_update_2026_07_24
description: "Фикс двойного URL-кодирования sub в /admin/users/[sub] + тулзет апгрейда Authentik"
metadata: 
  node_type: memory
  type: project
  originSessionId: a93b7404-600d-4025-a9bc-90542d1362f1
  modified: 2026-07-24T14:18:28.983Z
---

Две задачи, задеплоено 2026-07-24 (backend+frontend образы пересобраны). Прод =
https://ptsai.ru (маппится на этот infra-стек; NEXT_PUBLIC_API_URL=same-origin,
`/api/*` идёт через Next Route Handler `app/api/[...proxy]/route.ts`).

## 1. Баг «Изменить → 403/404, не вижу назначения разделов»
Причина НЕ CSRF/роли (это ложные следы — проверял). `useParams().sub` в этой
версии Next возвращает УЖЕ percent-encoded сегмент; у всех реальных юзеров sub с
двоеточием (`authentik:N`, `local:uuid`) → код делал `encodeURIComponent(sub)`
ещё раз → `%253A` → бэкенд не находил юзера → 404 (у прокси мог быть 403) →
страница показывала только ошибку, редактор section-access не рендерился.
Фикс: `decodeSub()` (decodeURIComponent один раз) в
`frontend/app/admin/users/[sub]/page.tsx` + в редиректе `settings/users/[sub]`.
ГОЧА на будущее: `[sub]`/любой param со спецсимволами — декодировать перед
повторным encode. `[id]/[caseId]` (UUID) не затронуты. Подтверждено live
Playwright: GET 200, 36 чекбоксов, PATCH save 200. Способ репро: mint_local_session
(admin sub) как cookie access_token, Playwright на ptsai.ru.

## 2. Апгрейд Authentik 2024.12.3 → 2026.5 + автообновление с подтверждением
ГОЧА: Authentik НЕЛЬЗЯ прыгать через мажоры — миграции ломаются. Лестница от
2024.12: 2025.2→2025.4→2025.6→2025.8→2025.10→2025.12→2026.2→2026.5 (в 2026 3-мес
цикл, 2026.4 нет). Плавающие major.minor теги есть (2026.5 → латест патч).
Breaking changes требуют ревью (2025.12: уникальные имена групп; /media→/files).

Решения пользователя: «сначала тулзет, апгрейд запускаю вручную»; механизм = «UI
показывает + host-runner исполняет» (backend НЕ может compose/.env — нет docker
CLI, файлы не смонтированы; только docker.sock).

Реализовано:
- Версия параметризована: compose `${AUTHENTIK_TAG:-2024.12.3}` + `.env AUTHENTIK_TAG`.
- `infra/installer/upgrade-authentik.sh` — staged (--check/--next/--to/latest),
  на каждом шаге: backup.sh (вкл. Authentik-БД, пишет в host `backups/`, НЕ в
  volume GUI) + быстрый дамп для роллбэка → bump tag → pull → up -d
  authentik-server/worker → ждёт `/-/health/ready/` (2xx) → при провале откат.
- **ВЫПОЛНЕНО 2026-07-24**: апгрейд проведён живьём на ptsai.ru, все 8 шагов
  (2024.12.3 → 2026.5.6) прошли чисто (~2 мин/шаг, дублей групп не было).
  Оба контейнера healthy на 2026.5.6; JWKS 200, OIDC discovery целы, login-flow
  рендерится, backend health 200. .env AUTHENTIK_TAG=2026.5. 8 страховочных
  бэкапов в host `backups/` (restore.sh <архив>). GUI now up_to_date=True.
- Host-агент `update-agent.sh` + `update-agent.{service,timer}` + README: читает
  заявку из тома `_control/authentik-update.json`, гоняет upgrader, пишет статус.
  **УСТАНОВЛЕН и включён** на хосте (update-agent.timer enabled/active;
  WorkingDirectory=/home/project/document-invoices-ai_codex). Апгрейд провёл
  прямым запуском скрипта (мониторинг), не через агент — агент для будущих GUI-обновлений.
- Backend `app/api/updates.py` (`/api/admin/updates/authentik*`): детект версии
  через docker-сокет, лестница, POST заявки (human-admin+CSRF) пишет control-файл,
  status/cancel. AUTHENTIK_LADDER дублируется в py и sh — держать в синхроне.
- GUI: вкладка Администрирование → Обновления (`app/admin/updates/page.tsx`) —
  версии, кнопки next/latest с confirm, поллинг статуса, лог, отмена.
Проверено live: GET показывает 2024.12.3→2026.5 лестницу; POST заявки пишет
control; агент читает том (mountpoint /mnt/ssd2tb/.../infra_backups_data/_data);
cancel чистит.

Связано: [[project_backup_nonblocking_fix_2026_07_24]], [[project_section_access_2026_07_24]],
[[project_auth_db_role_bootstrap]], [[project_deployment_mode]].
