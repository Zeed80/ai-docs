---
name: full-test-run-host
description: Как корректно гонять полный backend-тестпрогон с хоста (secure-by-default не публикует порты MinIO/Redis; quality-тест требует пин модели)
metadata: 
  node_type: memory
  type: project
  originSessionId: 7cd6502c-b693-441f-90f2-7323faae3545
---

Полный прогон `backend/tests` с хоста (2026-06-12): secure-by-default compose не публикует порты MinIO/Redis, поэтому без env тесты с реальным storage ВИСНУТ (minio urllib3 бесконечный retry в `ingest_document → upload_file`), а Redis-тесты падают ConnectionRefused.

**Why:** порты убраны в Security Refactor 2026-05-31 ([[project_security_org_refactor]]); host-тесты ходят на `localhost:9000`/`localhost:6379` по дефолтам config.py.

**How to apply:**
```bash
MINIO_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' infra-minio-1)
REDIS_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' infra-redis-1)
# креды из infra/.env; бакет подменить, чтобы не сорить в прод
MINIO_ENDPOINT=$MINIO_IP:9000 MINIO_ACCESS_KEY=... MINIO_SECRET_KEY=... \
MINIO_BUCKET=test-suite-documents REDIS_URL=redis://:PASS@$REDIS_IP:6379/9 \
python3 -m pytest tests/ -q --ignore=tests/e2e -m "not live and not llamacpp and not vllm"
```
- `test_invoice_extraction_quality` с хоста резолвит fallback `gemma4:e4b` (не видит прод ai_config, где `qwen3.5:9b`) → ложный fail `text_layer_micro 0.899 < 0.93`. Запускать с `INVOICE_QUALITY_MODEL=qwen3.5:9b` (архив: 0.9958) или скипать. На проде извлечение идёт правильной моделью (проверено в контейнере).
- `pytest -x` раньше маскировал всё это: останавливался на `test_downstream_pipeline` (nextval/SQLite, починен 2026-06-12) до storage-тестов.

**Дополнение 2026-09-23.** Того же класса, но не только MinIO/Redis: с хоста не
видны ещё Qdrant (6333) и наш Postgres. Порты только `EXPOSE`, без публикации —
`docker ps` показывает `9000/tcp` без `->`, а на хостовом 5432 висит ЧУЖОЙ
`china-key-learning`. Проверка одной строкой: `ss -ltn | grep :9000` — пусто.

«Контейнер не поднят» и «порт не опубликован» с хоста выглядят одинаково
(Connection refused). Сначала `docker ps`, потом выводы: 2026-09-23 я списал
30 падений на «MinIO и Qdrant не подняты», а они работали 7 дней.

Полный рецепт (30 падений → 2):
```bash
IP() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' infra-$1-1; }
set -a; . <(grep -E "^(MINIO_ACCESS_KEY|MINIO_SECRET_KEY|POSTGRES_PASSWORD|QDRANT_API_KEY)=" infra/.env); set +a
MINIO_ENDPOINT=$(IP minio):9000 MINIO_BUCKET=test-suite-documents \
QDRANT_URL=http://$(IP qdrant):6333 \
POSTGRES_HOST=$(IP postgres) POSTGRES_USER=aiworkspace POSTGRES_DB=aiworkspace_test \
TEST_DATABASE_URL="postgresql://aiworkspace:$POSTGRES_PASSWORD@$(IP postgres):5432/aiworkspace_test" \
python3 -m pytest backend/tests -m "not live and not llamacpp and not vllm" -q
```
- `QDRANT_API_KEY` обязателен: без него Qdrant отвечает 401 «Must provide an API
  key», и падение выглядит как ошибка ingest-конвейера, а не как доступ.
- Почтовые тесты (`email.send_draft`, `email.triage_message`) открывают своё
  соединение по конфигу приложения, а не через фикстуру, поэтому им нужны
  `POSTGRES_*`, а не только `TEST_DATABASE_URL`. База — строго `aiworkspace_test`.
- Без этих переменных conftest уходит в testcontainers: изолированно и безопасно,
  но ~30 тестов с реальным storage падают и создают ложный фон.

См. [[feedback-compare-branch-failures-against-main-baseline]].

**2026-10-15:** в рецепт нужен ещё `OLLAMA_URL=http://<IP infra-ollama-cpu-1>:11434`. Без него
эмбеддинги из тестов уходят на хостовый `localhost:11434` (GPU-Ollama без модели эмбеддингов)
и `test_vector_db_live` падает 500, хотя в бою эмбеддинги идут на CPU-узел и работают.

**2026-10-20, E49 и MinIO:** `test_e49_live_eval.py` пишет PDF-фикстуры в MinIO и запускается только из `backend/`, потому что путь к корпусу относительный. Боевой MinIO для этого не трогать. Нужен одноразовый: `docker run -d --rm --name e49-minio-tmp -p 127.0.0.1:19000:9000 -e MINIO_ROOT_USER=minioadmin -e MINIO_ROOT_PASSWORD=testsecret123 minio/minio:latest server /data`, затем `MINIO_ENDPOINT=localhost:19000 MINIO_ACCESS_KEY=minioadmin MINIO_SECRET_KEY=testsecret123 python3 -m pytest tests/test_e49_live_eval.py -q`. Результат: 22 passed. Падения с `Connection refused localhost:9000` — это окружение, а не код.
