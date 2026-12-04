---
name: project-foreign-postgres-on-5432
description: "На localhost:5432 висит postgres ЧУЖОГО проекта china_key_learning — наш стек порты не публикует, тесты обязаны получать TEST_DATABASE_URL и POSTGRES_* явно"
metadata: 
  node_type: memory
  type: project
  originSessionId: f5b7f35e-4a17-4dce-8b1a-6f8abcd048b8
  modified: 2026-08-31T18:07:07.106Z
---

На этом сервере живёт не только наш проект. `localhost:5432` занимает
**`china-key-learning-postgres-1`** из `/home/project/china_key_learning/infra`
(пользователь `app`, база `china_key_learning`, появился 2026-08-30).
Использовать его нельзя ни для чего.

Наш postgres (`infra-postgres-1`) и база Authentik (`infra-authentik-db-1`)
**порты на хост не публикуют** — с хоста они доступны только по IP в
docker-сети (`docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'`).

**Почему это важно.** `backend/tests/conftest.py::_resolve_db_url` при
отсутствии `TEST_DATABASE_URL` проверяет доступность `localhost:5432`,
находит там чужой postgres и строит туда URL с нашими кредами. Прогон падает
на `FATAL: password authentication failed for user "aiworkspace"` — шумно, но
причина выглядит загадочно. Записать в чужую базу при этом нельзя: другой
пользователь и другая база.

**Настоящая опасность в другом** (проверено на себе 2026-08-31): синхронные
пути (Celery-задачи через `app.db.sync_session`) строят DSN не из
`TEST_DATABASE_URL`, а из `POSTGRES_*`. Если указать там боевую базу
`aiworkspace` вместо `aiworkspace_test`, тесты пишут фикстуры прямо в
продакшен — так в боевую базу попали 2 документа и 3 письма в несуществующих
ящиках `procurement`/`archive-box`. Чистилось вручную, с проверкой
ссылочной целостности.

Прогон тестов с хоста требует ОБА набора переменных, и оба — на тестовую базу:

```sh
export TEST_DATABASE_URL="postgresql://aiworkspace:<pw>@<ip infra-postgres>:5432/aiworkspace_test"
export POSTGRES_HOST=<ip infra-postgres>   # НЕ localhost
export POSTGRES_DB=aiworkspace_test        # НЕ aiworkspace
export POSTGRES_USER=aiworkspace
export POSTGRES_PASSWORD=<pw>
export MINIO_ENDPOINT=<ip infra-minio>:9000   # + ключи и бакет
export REDIS_URL="redis://<pw>@<ip infra-redis>:6379/0"
```

Перед прогоном сверять `POSTGRES_DB` глазами: цена ошибки — запись в
продакшен. См. также [[project_full_test_run_host]] и
[[feedback_silent_losses_are_the_expensive_bugs]].
