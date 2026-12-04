---
name: project_migration_baseline_idempotency
description: "Baseline-миграция = create_all(текущих моделей); все пост-baseline миграции ОБЯЗАНЫ быть идемпотентными, иначе чистая установка падает"
metadata: 
  node_type: memory
  type: project
  originSessionId: 683ca935-dfa6-4f17-87e7-64c4ae2b21a8
---

Активная цепочка alembic — `backend/migrations/` (alembic.ini → script_location, entrypoint.sh: `alembic upgrade heads`). База `20260424_0001_baseline.py` делает `Base.metadata.create_all()` — строит ПОЛНУЮ ТЕКУЩУЮ схему из моделей.

**Следствие:** на чистой БД после baseline уже существуют все таблицы/колонки/индексы текущих моделей. Любая пост-baseline миграция, которая безусловно `create_table/add_column/create_index` объект, уже присутствующий в моделях, падает с DuplicateTable/DuplicateColumn → чистая установка (`make prod-up` на пустом `infra_postgres_data`) неработоспособна.

**Правило:** каждую новую миграцию писать идемпотентно — guard через `sa.inspect(conn).has_table(...)` / `get_columns(...)` / `get_indexes(...)`, либо `IF NOT EXISTS`. Большинство существующих миграций уже guarded.

Исправлено 2026-06-20 (коммит db7f137): `20260602_0001` (uq_parties_inn — skip если есть), `20260619_0001` (добавлен `CREATE EXTENSION IF NOT EXISTS pg_trgm` перед GIN-trigram), `20260619_0002` (recipe_skills.intent/output_channel — add только если нет). Проверка: `DROP SCHEMA public CASCADE` + штатный entrypoint → вся цепочка до `20260619_0004`, 121 таблица, backend healthy.

Связано: [[project_installer_ops_2026_06_14.md]] (entrypoint авто-upgrade). Тест чистой установки: модели в томах сохраняются (`infra_ollama_data`/`infra_vllm_models`/`infra_llamacpp_models`), сносить только data-тома (postgres/qdrant/minio/redis/authentik).
