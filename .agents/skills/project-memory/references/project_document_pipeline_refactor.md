---
name: project-document-pipeline-refactor
description: "Унификация добавления/обработки/редактирования документов всех форматов (реестр парсеров, OCR-качество, type-aware извлечение)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 543833e9-ffde-4f4c-a9c0-5c8d03b1a8d0
---

Рефакторинг pipeline документов (2026-06-02), все 4 этапа выполнены и протестированы:

**Этап 0 — реестр парсеров (единый источник правды):** новый пакет `backend/app/ai/parsers/` (`registry.py` + `ParsedDocument`/`parse_document`). Работает на bytes, по расширению/MIME → текст; флаг `needs_ocr` для image/scanned-PDF (OCR делает вызывающий). Перенёс парсеры DOCX/XLSX/STEP/DXF/DWG/EML/plain. `extraction.py:_get_document_text` и `document_processing.py:extract_text` теперь обёртки над реестром (устранено дублирование двух pipeline). Удалены мёртвые `_get_dwg_text/_get_dxf_text` (extraction) и приватные парсеры (document_processing). Guard `_looks_textual` против «бинарного мусора» при utf-8 decode неразбираемого бинаря.

**Этап 1 — качество OCR (строго локально, только VLM):** `_ocr_pdf_content` — все страницы (cap `settings.ocr_max_pages=15`), **постранично** с маркерами `[Страница N]` (раньше: первые 3 одним вызовом → таблицы путались), препроцессинг через `app/ai/drawing_preprocessor.preprocess_drawing_image` (CLAHE/deskew). Fallback-цепочка моделей `_resolve_ocr_model_chain()` из `task_routing.get_routing_for(INVOICE_OCR)`. Настройки в `config.py`: `ocr_max_pages`, `ocr_render_scale`.

**Этап 2 — форматы:** DOCX/XLSX/EML/CSV через реестр. `.eml`/`.msg` прямая загрузка + разбор вложений в связанные Documents (`_ingest_eml_attachments` в `api/documents.py`, link_type=`email_attachment`, переиспользует `imap_client.parse_email_message`). Согласованы `DEFAULT_ALLOWED_EXTENSIONS` (documents.py) и frontend `EXT_TYPE_MAP`/`accept`.

**Этап 3 — type-aware извлечение + редактирование:** новая Celery-задача `extract_generic_fields` для letter/contract/act/waybill/commercial_offer (`GENERIC_EXTRACTION_TYPES`), промпт `EXTRACT_GENERIC_PROMPT`+`GENERIC_FIELD_HINTS`, метод `ai_router.extract_document_fields`. `classify_document` маршрутизирует эти типы в извлечение (раньше — сразу needs_review). Поля пишутся в `DocumentExtraction`/`ExtractionField` → автоматически видны/редактируемы в `ExtractionPanel` (не привязан к invoice). Line items: новый эндпоинт `PATCH /api/invoices/{id}/lines/{line_id}` (`InvoiceLineUpdate`, авто-пересчёт amount), api-client `invoices.updateLine`, `LineItemsTable` стал редактируемым (inline cells).

**Этап 4 — тесты:** `tests/domain/test_parser_registry.py` (10+), тесты line-update в `test_invoices.py`. tsc 0 ошибок.

Ключевое архитектурное решение пользователя: строго локально (политика `confidential` сохранена, без облака для OCR), только VLM (без Tesseract/Paddle), единый pipeline. См. [[project_example_invoices]] для регрессии на example-invoices.
