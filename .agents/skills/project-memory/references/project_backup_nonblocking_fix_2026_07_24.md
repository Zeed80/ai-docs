---
name: project_backup_nonblocking_fix_2026_07_24
description: Backup/restore GUI зависал весь API — вынесен в фоновый поток + опрос статуса
metadata: 
  node_type: memory
  type: project
  originSessionId: a93b7404-600d-4025-a9bc-90542d1362f1
  modified: 2026-07-24T13:03:51.293Z
---

Баг бэкапа (админка /admin/backups → maintenance API): после «Создать бэкап» весь
UI замирал (белый экран / пустой список), т.к. `create_backup`/`restore_backup`
были `async def`, но внутри — **синхронный Docker SDK** (pg_dump exec, tar тома в
память, tarfile). Backend запущен как `uvicorn app.main:app` **без `--workers`**
(один event loop), поэтому многоминутный блокирующий бэкап замораживал ВЕСЬ API
(`/api/auth/me` → белый экран). Плюс `containers.run(stdout=True)` грузил весь tar
тома (MinIO 513 МБ) в RAM → риск OOM.

**Фикс (2026-07-24, задеплоено, backend+frontend образы пересобраны):**
`backend/app/api/maintenance.py` переписан:
- Тяжёлая работа — в **фоновом daemon-потоке** (`threading.Thread`), endpoint сразу
  отдаёт `JobStatus` (202); event loop свободен. In-process реестр задач `_jobs`
  (dict+lock, single-flight → 409), шаги прогресса (step).
- Тома тарятся/разворачиваются **напрямую в backups-volume** alpine-helper'ом
  (`tar czf /out/...`), НЕ через stdout → RAM ограничена. Restore распаковывает
  архив на диск (temp subdir в backups-vol), helper читает члены оттуда.
- ГОЧА: `containers.run(remove=True, stdout=False, stderr=False)` → 400 «you must
  choose at least one stream». Нужен хотя бы один поток → `stdout=True, stderr=True`
  (бонус: ContainerError при ненулевом exit tar). У `exec_run` оба False — норм.
- Helper-образ пинён `alpine:3.20` + пре-пул (`_ensure_helper_image`).
- Новые роуты: `GET .../jobs/{id}`, `GET .../jobs/active` (фронт возобновляет опрос
  после перезагрузки — больше не белый экран). Frontend `admin/backups/page.tsx`
  опрашивает job, показывает шаг, баннер «идёт на сервере».

Проверено E2E живьём: бэкап 559 МБ, endpoint возврат 0.000s, 4 компонента, архив
валиден; single-flight 409; restore-helper на throwaway-томе развернул dump.rdb.
Исходный бэкап пользователя (`aiw-backup-20260724T124322Z`, 446 МБ) оказался ЦЕЛ —
старый код его доделал за ~13 мин, просто UI был заморожен.

Связано: [[project_installer_ops_2026_06_14]], [[project_deployment_mode]].
