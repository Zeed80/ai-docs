---
name: project-downstream-agent-tests
description: "Тесты нисходящей обработки (БД/граф/вектора) и агента (таблицы, рабочий стол); tz-фикс в process_approved_document"
metadata: 
  node_type: memory
  type: project
  originSessionId: 543833e9-ffde-4f4c-a9c0-5c8d03b1a8d0
---

Тесты downstream-обработки документов и агента (2026-06-02), все зелёные (107 passed):

**`tests/test_downstream_pipeline.py`** (self-contained, in-memory SQLite + StaticPool, мок `_get_sync_session`/`embed_document.delay`/`check_invoice_anomalies.delay`): `process_approved_document` на реалистичном счёте (валидные ИНН) →
- SQL: Party (supplier+buyer, дедуп по ИНН), Invoice (суммы), InvoiceLine, pending WarehouseReceipt+lines, SupplierProfile (накопление по 2 счетам).
- Граф: KnowledgeNode (документ) + EntityMention + KnowledgeEdge через `build_document_memory_sync`.
- Дедуп Party по ИНН между счетами.
Важно: тест **поймал tz-баг** — `process_approved_document` сравнивал naive `invoice_date` (из `_parse_date`, UTC-aware) с `profile.last_invoice_date`; защитная правка нормализует tzinfo обеих дат (2 места в extraction.py). На проде Postgres tz-aware, артефакт был SQLite-only, но правка устойчива.
Подводный камень: `test_extraction_api.py` на импорте ставит MagicMock вместо `app.tasks.extraction` (если реальный не загружен) → downstream-фикстура форс-загружает реальный модуль через `_real_extraction_module()` (устойчиво к порядку коллекции).

**`tests/test_agent_workspace_realistic.py`** (conftest client + testcontainer Postgres, workspace-блоки через in-memory fallback без redis): засев 2 реальных счетов →
- `/api/tables/query` (invoices) — реальные строки/значения/line_count; `search` ищет ТОЛЬКО по invoice_number.
- `/api/tables/export` xlsx — парсинг openpyxl, данные присутствуют.
- `/api/workspace/agent/invoices/table` → `/api/workspace/blocks` — публикация на рабочий стол, строки = счета; `verify-block`.
- `/api/workspace/agent/invoices/items-table` — таблица позиций на столе (путь именно `invoices/items-table`).

**`tests/test_vector_db_live.py`** (`@pytest.mark.live`, скип без сервисов): эмбеддинг текста счёта (qwen3-embedding:8b, 4096-dim cosine) → Qdrant upsert во временную коллекцию → семантический поиск. Доказано live на проде: «режущий инструмент…ЧПУ» → фреза.pdf (0.55) выше графита/подшипника; «углеродные электроды» → графит.pdf (0.72). pytest нет в прод-образе — гонять в CI/контейнере с PYTHONPATH=/app. Для счетов текстовых эмбеддингов достаточно.

Часть [[project-document-pipeline-refactor]] / [[project-invoice-extraction-quality]].
