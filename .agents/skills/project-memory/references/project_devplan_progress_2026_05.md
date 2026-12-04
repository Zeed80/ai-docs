---
name: devplan-progress-2026-05
description: DEVPLAN implementation progress as of May 2026 — Эпики 2-6 + cross-cutting tests completed
metadata: 
  node_type: memory
  type: project
  originSessionId: 45faf447-e031-44b4-a691-6ff01f8759dc
---

Continuous implementation of DEVPLAN items in order, skipping email/IMAP items.

## Current state (2026-05-20, session 4)

- E2E test suite: ~43 specs (Scenarios 1-8 covered)
- Backend test suite: **51 test files, 482 tests passing** (1 failure: extraction_integration needs Ollama)
- All DEVPLAN Эпики 0–6 + Cross-cutting fully implemented

## Completed in session 2026-05-20 (fourth session)

### Эпик 6 completion
- **Similar cases**: anomalies/[id] — виджет похожих аномалий; invoices — кнопка + slide-over панель
- **i18n**: en.json дополнен разделами review и normalization (паритет с ru.json)
- **formatCurrency**: `lib/format.ts` — централизованная утилита с RUB/USD/EUR/CNY/KZT/BYN
- **Skills Marketplace**: `/settings/skills/page.tsx` — карточки по категориям, toggle, плагины
- **Mobile PWA**: manifest.json, sw.js, offline page, ServiceWorkerRegistration + InstallPrompt, offline-queue.ts (IndexedDB), OfflineQueueWidget

### Testing (Cross-cutting)
- `test_capability_router.py` — 9 тестов на capability dispatcher
- `test_draft_email.py` — 11 тестов на Draft Email API (/api/draft-emails)

### Observability (Cross-cutting)
- `middleware/prometheus.py`: PrometheusMiddleware — HTTP req count + latency с нормализацией путей
- `core/metrics.py`: gauges `celery_queue_depth`, `ollama_vram_used_bytes`, `ollama_model_loaded`; counter `agent_steps_total`
- Grafana dashboard: добавлены панели HTTP rate/p95, Celery queue, VRAM, agent steps, WS connections

### Security (Cross-cutting)
- `security/clamav.py`: ClamAV INSTREAM протокол, graceful fallback, `CLAMD_HOST`/`CLAMD_PORT` env
- `documents.py` ingest: scan перед dedup; HTTP 422 при обнаружении угрозы

## Completed in session 2026-05-20 (third session — this session)

### Bug Fixes
- **MetaData alias collision** (systemic): Pydantic `Field(None, alias="metadata")` with `from_attributes=True` reads SQLAlchemy class-level `MetaData()` object instead of the column value. Fixed globally by changing `technology.py`, `documents.py`, `ntd.py` domain schemas to use `AliasChoices("metadata_", "metadata")` as validation_alias, which tries attribute name first.
- **NTD endpoint explicit conversion** (ntd.py): Added `_doc_out`, `_clause_out`, `_requirement_out` helpers using dict-based `model_validate` to avoid MetaData collision in list/create endpoints.
- **BOM MissingGreenlet fix** (boms.py): `db.refresh(bom)` after PATCH/approve doesn't reload `lines` relation; replaced with `selectinload` re-query.

### Backend Tests Added (12 new files, ~100 tests)
- `test_ntd_api.py` — NTD control settings, normative docs, clauses, requirements, search, availability (10 tests)
- `test_comments.py` — comment CRUD with auth ownership (8 tests)
- `test_handovers.py` — handover create/inbox/outbox/accept/forward/return (7 tests)
- `test_notifications.py` — notification list/filter/unread/mark-read/all-read (10 tests)
- `test_agent_control_plane.py` — tasks/teams/cron/plugins/proposals/status (14 tests)
- `test_technology.py` — resources/templates/plans/operations/learning-rules (13 tests)
- `test_scenarios.py` — list, run not-found, reload config (3 tests)
- `test_agent_actions.py` — action CRUD with session filter (7 tests)
- `test_email_templates.py` — template CRUD + render (8 tests)
- `test_dynamic_skill_runner.py` — list skills, audit log, cache stats (3 tests)

### Key patterns established
- `_DEV_USER.sub = "dev-user"` (not "dev") — auth-gated endpoint fixtures must use this sub
- `NotificationType` enum values: `document_ready`, `approval_assigned`, `handover`, etc. (not `document_uploaded`, `approval_required`)
- `EmailTemplateCategory` enum: `payment`, `inquiry`, `confirmation`, `reminder`, `request`, `custom`
- Agent tasks/teams/cron/plugins endpoints return 200 (no `status_code=201` decorator)
- Handover forward returns NEW handover (pending), not original (forwarded)
- Technology `sequence_no` not `operation_number` for OperationCreate

## Completed in session 2026-05-20 (session 2)

### Backend Tests Added (10 new files)
- `test_dashboard.py` — feed (approvals+anomalies), today summary (7 tests)
- `test_export.py` — Excel/1C export jobs, list/filter/download (10 tests)
- `test_workspace_blocks.py` — blocks CRUD, verify, publish, general block (9 tests)
- `test_quarantine.py` — list, count, release, delete, allowlist CRUD (12 tests)
- `test_boms.py` — BOM CRUD, add/delete line, approve, stock-check (10 tests)
- `test_canvas.py` — publish markdown/table/chart/auto-id/append (5 tests)
- `test_memory_api.py` — chat-turn, pin, prune (4 tests; 3 skipped: pg_trgm)
- `test_drawings.py` — drawings CRUD, features CRUD, bulk-delete (12 tests)
- `test_tool_catalog.py` — suppliers CRUD, entries CRUD (14 tests)
- `test_ai_settings.py` — AI config, agent config, models (11 tests)
- `test_graph.py` — knowledge nodes/edges, neighborhood, path (9 tests)

### Bug Fixes Found During Tests
- `boms.py`: `db.refresh(bom)` after PATCH and approve didn't reload `lines` relation
  (MissingGreenlet) — replaced with explicit `selectinload` re-query
- `test_dashboard.py`: `Approval` model has no `title`/`body` fields; use `context={}` dict
- `test_quarantine.py`: `DocumentStatus.quarantined` doesn't exist — use `DocumentStatus.suspicious`
- Canvas block field is `"id"` not `"canvas_id"` in blocks list response

### E2E Tests Added
- `scenario-1-smart-ingest.spec.ts` — inbox shows doc, status badge, navigate to review (3 tests)

## Completed in session 2026-05-20 (session 1)

### Backend Tests Added (5 new files, 61 tests)
- `test_procurement.py` — purchase requests CRUD, send-rfq, supplier contracts (14 tests)
- `test_payments.py` — payment schedules, mark paid, overdue/upcoming (11 tests)
- `test_auto_approval.py` — CRUD, check invoice matching with trust score (8 tests)
- `test_canonical.py` — normalization dictionary CRUD, suggest/confirm mapping (12 tests)
- `test_warehouse.py` — inventory CRUD, stock movements, receipts confirm (16 tests)
- `test_search.py` — saved queries CRUD, text search, NL search, similar (10 tests)

### API Endpoints Added/Fixed
- `POST /api/email/drafts/{id}/risk-check` — was registered in capability_router but missing from draft_email.py
- Bug fix: `Party.contact_email` (not `.email`) in procurement.py send-rfq handler
- Bug fix: `datetime.utcnow()` → `datetime.now(timezone.utc)` in auto_approval.py

## Previously Completed (sessions 2026-05-18 and 2026-05-19)

### E2E Tests Added
- `scenario-2-assisted-review.spec.ts` — Extraction fields, confidence badges (3 tests)
- `scenario-3-draft-email.spec.ts` — Email tabs, draft compose flow (3 tests)
- `keyboard-shortcuts.spec.ts` — Esc/a/j/k on review page (4 tests)
- `degraded-mode.spec.ts` — AiAgent offline indicator (3 tests)

### Features Added
- **Similar documents widget**: document detail sidebar fetches `/api/search/similar/document/{id}`
- **CommentThread array guard**: `setComments(Array.isArray(data) ? data : [])`
- **search.similar skill**: registered in `_registry.json` and `_registry.yml`

### Эпик 4.5 — Chat context improvements
- Strict/reasoning toggle, action chips, pin context, shareable link

### Эпик 5 — Anomalies, Compare КП, Calendar
- Anomaly explain UI, bulk approve/reject, all 5 anomaly detectors
- Compare КП full UI, trust score, auto-approval, calendar/reminders
- Bulk-approve with diff UI, delegation, SLA, escalation (Celery)

### Cross-cutting
- Prometheus metrics, trigram FTS, sparklines, proactive Celery tasks
- Sentry (frontend + backend), iCal export, 1C export

**Why:** Continuing autonomous DEVPLAN implementation per user instruction "делай по порядку без email".
**How to apply:** Backend is now comprehensively tested (46 files, ~330 tests). All Эпики 1–5 implemented. Next: look at Эпик 6 (Proactive agent Celery, possible CAD preview, or address any remaining gaps).
