---
name: project-cases-cockpit
description: "Cases/Cockpit feature — WorkCase + CaseDocument, /api/cases endpoints, frontend cockpit page, approval gates integration"
metadata: 
  node_type: memory
  type: project
  originSessionId: e231b3ed-aa73-4fdd-a7b0-c0cdf179e928
---

Cases/Cockpit feature fully implemented (2026-05-22).

**Why:** First feature in priority queue after Эпик 8C. Enables grouping documents into work cases with approval gates and audit timeline.

**Backend changes:**
- `app/db/models.py`: Added `WorkCase`, `CaseDocument` models; `UniqueConstraint` import; new `ApprovalActionType` enum values (`email.send.request_approval`, `tech.process_plan_from_drawing`)
- `app/api/cases.py` (new): Full CRUD — POST/GET /api/cases, GET/PATCH /api/cases/{id}, POST/GET /api/cases/{id}/documents, GET /api/cases/{id}/audit, POST /api/cases/{id}/approvals/{id}/decide
- `app/api/scenarios.py`: Updated `ScenarioRunRequest` with `case_id`, `draft_id`, `requested_tools`; creates `Approval` records when approval tool requested
- `app/main.py`: Registered `cases.router`; added `AUTO_CREATE_SCHEMA=true` → `Base.metadata.create_all()` in lifespan
- `migrations/versions/20260523_0001_work_cases.py` (new): work_cases + case_documents tables
- `migrations/versions/20260524_0001_approval_action_types_ext.py` (new): ALTER TYPE for new enum values
- `aiagent/config/gateway.yml`: Added `draft_email` scenario entry

**Frontend changes:**
- `app/cases/[caseId]/page.tsx`: Full cockpit page (documents, approval gates, timeline, file upload)
- `app/cases/page.tsx`: WorkCase list (replaced old collections page)
- `app/page.tsx`: Added `CreateCaseForm` with placeholders for case creation

**Tests:**
- `tests/test_api_cases.py` (new): 12 passing tests
- `frontend/tests/e2e/cockpit-flow.spec.ts`: 2 tests enabled (were skipped), both mock API responses (ClamAV + direct DB access not available in E2E)

**Key notes:**
- `AUTO_CREATE_SCHEMA=true` now actually runs `create_all()` via lifespan (was only blocking production before)
- E2E cockpit tests use full browser-level mocking (no live backend needed)
- 5 pre-existing failures in `test_agent_role_websocket.py` — not related to this feature

**How to apply:** When adding new endpoints, register router in `main.py`; if SQLite E2E needs tables, rely on `AUTO_CREATE_SCHEMA=true` lifespan logic.
