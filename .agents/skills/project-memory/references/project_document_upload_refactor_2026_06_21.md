---
name: project-document-upload-refactor-2026-06-21
description: Полный ремонт загрузки документов и разделение notes/special_marks в счетах (2026-06-21)
metadata: 
  node_type: memory
  type: project
  originSessionId: cff0c7e2-8304-40d2-9961-c0dc11f553ea
---

Реализован полный аудит и ремонт пайплайна загрузки документов.

**Why:** Критические баги (stale state, N×11 SQL, отсутствие visibility), UX-проблемы, дублирование кода, неправильное смешение пользовательского поля notes с AI-данными.

**How to apply:** При работе с documents.py, page.tsx, invoices.py помнить о выполненных изменениях.

## Выполненные изменения

### Бэкенд (documents.py)
- `_batch_pipeline_status()` — 12 запросов на N документов вместо N×12
- `list_document_workspace` — visibility-фильтр, scoped status_counts, batch queries, current_user
- `ingest_document` — owner_sub из current_user при создании Document
- `_ingest_eml_attachments` — asyncio.to_thread() для upload_file/file_exists
- `upload_file` в ingest_document — asyncio.to_thread()
- `.xlsm` добавлен в _EXT_TO_DOC_TYPE
- `PIPELINE_STEP_DEFINITIONS` вынесен в `backend/app/domain/pipeline.py`

### Бэкенд (special_marks)
- Миграция `20260621_0001_invoice_special_marks.py` — добавлен столбец
- `Invoice.special_marks` — новое поле в models.py
- AI пишет в `special_marks`, `notes` только для пользователя
- Обновлены: extraction_prompts.py, extraction.py, confidence.py, invoices.py, tables.py, workspace.py, _registry.yml, _registry.json

### Фронтенд (page.tsx)
- `uploadPendingFiles` — local counters вместо stale `pendingFiles.some()`
- Параллельные загрузки (CONCURRENCY=3) через workers
- `clearDoneFromQueue` — сохраняет файлы со статусом error
- `retryFile` — автозапуск uploadPendingFiles после сброса статуса
- `isPipelineActive` — убраны ложные `doc.status` чеки
- QueuePanel synthetic row — добавлены пропущенные поля (graph_review_pending, embedding_records, ntd_checks, ntd_open_findings)
- Глобальный drag-and-drop (`document.addEventListener`)
- `beforeunload` guard при активной загрузке
- Пагинация реестра (REGISTRY_PAGE_SIZE=50, "Загрузить ещё" кнопка)

### Фронтенд (special_marks)
- extraction-panel.tsx — special_marks вместо notes в AI-полях + textarea для пользователя
- invoice-columns.ts — special_marks не в DEFAULT_ORDER (скрыта)
- invoices/page.tsx — special_marks как read-only plain text колонка
- review/page.tsx — notes сохраняются через invoicesApi.update, InvoiceDetail.notes/special_marks уже в api-client.ts
- Invoice (api-client.ts) — добавлены notes и special_marks

### Фронтенд (3.3 sourceChannel split)
- `uploadSourceChannel` (localStorage) — отдельно от filterSourceChannel (`sourceChannel`)
- uploadOneFile использует uploadSourceChannel, UploadPanel получает dropdown-выбор канала
- Каналы: upload/email/manual/scanner/other

### Фронтенд (3.4 queue counters)
- UploadPanel: раздельные счётчики errorCount/quarantinedCount/duplicateCount/uploadedCount
- Заголовок очереди показывает каждую категорию с цветом (ошибки=красный, карантин=жёлтый)
- Кнопка переименована: "Очистить завершённые"

### Фронтенд (4.6 OfflineQueueWidget)
- addFilesToQueue — при !navigator.onLine сохраняет файлы через enqueueUpload (IndexedDB)
- Показывает сообщение пользователю что файлы сохранены

### Бэкенд (2.4 auto_process=False pipeline)
- При auto_process=False: job создаётся status="queued", current_step="embedding"
- Промежуточные шаги (classification/extraction/sql_records/memory_graph) помечены "skipped"
- embed_document (embedding.py) уже корректно финализирует job через all(skipped/done) проверку
