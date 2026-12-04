---
name: installer-ops-backup
description: "One-line installer, updater, backup/restore (CLI + GUI), alembic-факты"
metadata: 
  node_type: memory
  type: project
  originSessionId: 94ab274e-0310-4dbb-809c-085fb4c968ac
---

Инфраструктура установки/обслуживания (2026-06-14). Linux/macOS, Windows не нужна.

## Установщик
- `install.sh` (корень) — one-liner: `curl …/install.sh | bash`. Bootstrap (клон
  репо) или запуск из клона. Флаги: --mode dev|prod, --domain, --email, --no-ai,
  --reconfigure, --yes, --branch, --dir.
- `infra/installer/lib.sh` — общие функции: логи, detect_os/arch, check_dependencies,
  gen_secret, TUI-обёртки (whiptail с fallback на read), set_env_var/get_env_var
  (awk, НЕ grep|head — иначе SIGPIPE под pipefail), wait_for_backend.
- `infra/installer/init-ai.sh` — pull моделей Ollama, дефолты агента (PATCH
  /api/ai/agent-config), закрепление планировщика (PUT routing/orchestrator_planning),
  прогрев APEX keep_alive=-1. Модели через env AIW_AGENT_MODEL и т.д.
- `update.sh` — авто-бэкап → git pull --ff-only → build → up (миграции в entrypoint)
  → health.

## Alembic (БЫЛ настроен, я ошибся раньше)
- script_location=migrations → `backend/migrations/` (env.py + 16 версий). НЕ
  backend/alembic/versions (там пусто — отвлекающая директория).
- `backend/entrypoint.sh` запускает `alembic upgrade heads` при старте backend
  (celery воркеры: SKIP_DB_MIGRATE=1, чтобы не гонка). Миграции авто при up.
- Моя миграция 20260614_0001: context_prefix, worker_confirmations, confirmed_replays
  (idempotent inspect-guarded). ВАЖНО: alembic downgrade на проде РАЗРУШИТЕЛЕН
  (drop column = потеря данных, напр. context_prefix у 303 чанков). Не делать на проде.

## Backup/Restore
- CLI: `infra/installer/backup.sh` (pg_dump app+authentik + tar volumes
  minio/qdrant/redis + .env → backups/*.tar.gz, ~302M), `restore.sh` (down →
  restore volumes → psql → up).
- GUI: `backend/app/api/maintenance.py` (роль admin) — POST /api/admin/maintenance/
  backup, GET /backups, /{name}/download, /upload, DELETE /{name}, POST /{name}/restore.
  Через docker SDK (pip docker>=7.1) + docker.sock + новый volume backups_data
  (:/app/backups). Restore: volumes stop→replace→start; postgres online
  (terminate сессий + put_archive дампа + psql -f).
- Frontend: `app/admin/backups/page.tsx` + вкладка «Бэкапы» в `app/admin/layout.tsx`.
  Создание/список/скачать/восстановить/удалить/загрузить.
- ИЗВЕСТНОЕ: GUI backup на Python tarfile+gzip медленный (~5-7 мин на 300M).
  Оптимизация на будущее: compresslevel=1 или нативный tar через alpine-хелпер.

Всё в ветке perf/agent-context-rag-latency. Связано с [[deployment-mode]].
