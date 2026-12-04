---
name: always-rebuild-restart-images
description: После изменений кода всегда пересобирать и перезапускать затронутые docker-образы, не спрашивая; у каждого celery-сервиса свой образ — build backend их не обновляет
metadata:
  type: feedback
---

Если изменения затрагивают код, который живёт в docker-образе (backend, celery-worker,
celery-beat, frontend, skill-runner) — пересборку и перезапуск делать **всегда и
самостоятельно**, не спрашивая разрешения и не откладывая «до конца фазы».

**Why:** образы этого стека собираются с кодом внутрь (bind-mount только для `aiagent/`,
`docs/`, `data/`), поэтому запущенный контейнер продолжает работать на старом коде, и
любая «живая проверка» проверяет не то, что написано. Пользователь сказал прямо
(2026-08-28): «Если надо пересобрать и перезапустить какой то образ, то делай это всегда».

**How to apply:** `docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml
build <service>` → `up -d <service>` для каждого реально изменённого сервиса; затем
`alembic upgrade head`, если были миграции. После — чистка по [[docker-cleanup-after-rebuild]]
(`image prune`, `builder prune`; НЕ `prune -a`, НЕ `volume prune`).
Связано: [[project-deployment-mode]].

**Каждый celery-сервис — свой образ** (`infra-celery-worker`, `-agent`, `-beat`, `-gpu`,
`-lora`), `build backend` их НЕ обновляет, а `up -d` поднимает их на старом образе. Ход чата
(оркестратор, маршрутизатор, быстрые пути, рецепты) исполняется в `celery-worker-agent`:
2026-10-16 живой прогон «проверил» правку подсчёта на старом коде воркера. Всегда
`build backend celery-worker celery-worker-agent celery-beat celery-worker-gpu celery-worker-lora`
и перед живой проверкой сверять код внутри нужного контейнера (`docker exec … python -c`).
