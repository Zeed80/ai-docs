---
name: feedback-tests-must-isolate-shared-stores
description: Тесты пишут в БОЕВЫЕ конфиги стенда — data/ примонтирован с хоста, Redis тот же; изолировать до первого прогона
metadata:
  type: feedback
---

Тест назначения слота вызвал `update_builtin_agent_config` без изоляции и
переписал боевую `auditor_model` работающего стенда: `backend/data/` —
bind-mount с хоста, а `REDIS_URL` в `testenv.sh` указывает на ту же базу, что
у стека. Обнаружилось только при живой проверке — прогон был зелёный.

**Почему:** «тестовая база» в `TEST_DATABASE_URL` касается только Postgres.
Всё остальное состояние — `agent_config` (файл + Redis), `task_routing`,
набор cloud-слотов, `ai_config` — общее со стендом.

**Как применять:** перед первым запуском теста, который что-то ПИШЕТ в
конфиг, поставить autouse-фикстуру: monkeypatch `_redis_get_agent_config` /
`_redis_set_agent_config` на dict, `_CONFIG_FILE` на `tmp_path`,
`app.utils.redis_client.get_sync_redis` на фейк. Образец —
`backend/tests/test_compression_and_auditor_slots.py`. Соседние тесты
(`test_slot_thinking.py`) изолируют только `task_routing._redis_get/_set` —
этого мало для агентских слотов.

Связано: [[project-foreign-postgres-on-5432]],
[[feedback-silent-losses-are-the-expensive-bugs]].

2026-09-17: localhost:6379 на хосте — Redis чужого стека china-key-learning; тесты настроек писали туда `ai_config`/`agent_config`, телеметрия — `ai_telemetry:*` (ключи удалены по решению оператора). Закрыто f98aa3f5: conftest ставит REDIS_URL недоступным, клиенты Redis — fakeredis на тест (команда уступает циклу, иначе меняется порядок корутин), `data/*config.json`, agent_sandbox/staging — в tmp; настоящий Redis — только `TEST_REDIS_URL`, тесты пулов — метка `real_redis_client`. Базу падений сравнивать на одноразовом Redis на своём порту, не на общем.
