---
name: project_postgres_shared_memory_oom_2026_08_20
description: "Postgres \"out of shared memory\" (max_locks_per_transaction) took down the whole DB for ~3.5h; fixed by restart + raising the limit + pool_pre_ping"
metadata: 
  node_type: memory
  type: project
  originSessionId: 9c7feb2d-01d3-458f-ba69-d59af1b277c8
  modified: 2026-08-20T07:12:50.916Z
---

2026-08-20: пользователь сообщил «назначение моделей в настройках ломается,
пишет Ошибка: {}» (`/settings/models`, POST `/api/providers/assignment-draft/apply`).
Симптом обманчив — фронт просто делает `JSON.stringify(d.detail || d)` на пустом
`{}`, когда бэкенд отвечает 500 без JSON-тела ([[frontend/app/settings/models/page.tsx]]:2740).

**Реальная причина**: Postgres (`infra-postgres-1`) исчерпал shared memory под
таблицу блокировок — `max_locks_per_transaction=64` (дефолт) стало не хватать,
и с 03:32 (~3.5 часа) НИ ОДНО новое подключение к БД не проходило — даже голый
`psql`. Это не баг одной страницы: параллельно валился `work.dispatch_ready`
(celery-beat, каждые 5 сек) и bulk-upsert `model_catalog_runtime_entries` в
`GET /api/providers/live-models` (много "discovered" моделей за один upsert-цикл).//
Once the shared lock table is globally exhausted, it doesn't self-heal —
дальше идёт бесконечный поток `ERROR: out of shared memory` для вообще
любого запроса, восстанавливает только `docker restart` контейнера (пересоздаёт
shared-memory сегмент).

**Fix**:
1. `docker exec -u root infra-postgres-1` — дописал `max_locks_per_transaction = 256`
   в конец `/var/lib/postgresql/data/postgresql.conf` (нельзя `ALTER SYSTEM` —
   на момент фикса ни одно подключение не проходило).
2. `docker restart infra-postgres-1` — единственный способ снять уже
   исчерпанный shared-memory лимит.
3. Добавил `pool_pre_ping=True` в `create_async_engine` ([[backend/app/db/session.py]])
   — без него после ЛЮБОГО рестарта Postgres пул SQLAlchemy отдаёт мёртвые
   соединения и роняет случайные запросы `InterfaceError: connection is closed`,
   пока пул сам не перециклится. Это сопутствующая находка, не первопричина.
4. Пересобрал и `--force-recreate` backend + все celery-* контейнеры (образ
   поменялся, `docker compose up -d` без `--force-recreate` не трогает
   celery-beat, если явно не указать).

**Как проверить живьём** (когда HTTP-auth недоступен из shell): дёрнуть
Python-эндпоинт напрямую внутри контейнера backend через
`app.api.providers_api.apply_assignment_draft(payload, db, user)` с
самодельным `UserInfo` — быстрее, чем городить логин через `httpx`+JWT.

**Why**: чтобы при следующем похожем «странная пустая ошибка в UI» сразу
проверять `docker logs infra-postgres-1 | grep "out of shared memory"`
вместо перекапывания кода конкретной страницы — фронтовый `alert` тут
вообще ни при чём, первопричина глубже на 2 слоя (Postgres shared memory,
не HTTP, не бизнес-логика assignment).

**How to apply**: при любом «Ошибка: {}» / «Ошибка: undefined» в этом проекте
сначала смотреть `r.status`/тело ответа бэкенда, а не код конкретной кнопки —
паттерн `JSON.stringify(d.detail || d)` на пустом объекте почти всегда значит
"бэкенд отдал 500 без JSON тела", т.е. неперехваченное исключение выше уровня
FastAPI (нет глобального `exception_handler` в `app/main.py`).
