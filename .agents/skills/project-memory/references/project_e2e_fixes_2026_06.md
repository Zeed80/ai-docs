---
name: project-e2e-fixes-2026-06
description: "Баги, найденные полным E2E на проде, и их фиксы (гонка Party, event-loop, проценты уверенности, контраст review)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 543833e9-ffde-4f4c-a9c0-5c8d03b1a8d0
---

Полный E2E реальных документов на проде (3 JPG + 3 PDF, реальный Celery + qwen3.5:9b) 2026-06-02 выявил и пофикшено:

**1. Гонка `_upsert_party` (КРИТИЧНО, extraction.py).** 4 воркера параллельно + check-then-insert без unique constraint → дубликаты Party по одному ИНН → `scalar_one_or_none()` падает `MultipleResultsFound` → каскад: все последующие счета с этим контрагентом теряются (в E2E 3 из 6). Фикс: (а) толерантный `.scalars().first()` (order by created_at) вместо scalar_one_or_none; (б) insert в `db.begin_nested()` (SAVEPOINT) + перехват IntegrityError → re-select; (в) **миграция `20260602_0001`**: partial unique index `uq_parties_inn` (WHERE inn IS NOT NULL) + дедуп существующих (мерж supplier_profiles, перепривязка FK invoices/email_threads/price_history/warehouse_receipts/supplier_contracts); (г) модель Party: `__table_args__` с тем же индексом. Тест: `tests/test_party_concurrency.py` (8 потоков → 1 Party).

**2. event-loop в periodic-задачах.** `proactive.py` (4 шт) использовал `asyncio.get_event_loop().run_until_complete` → «no current event loop» в форкнутом воркере; `skill_evolution.py` — `new_event_loop` без set → «Future attached to a different loop». Фикс: везде `asyncio.run()`.

**3. Неправильные проценты уверенности (confidence.py).** Две причины: (а) `validate_arithmetic` имел баг НДС «в том числе» (только subtotal+tax=total) → VAT-inclusive счета ложно помечались ошибкой → conf 0.3; (б) валидаторы ИНН/БИК/счетов были ТОЛЬКО по длине (regex), не контрольные суммы → мис-OCR с верной длиной давал ложные 0.95, верные не повышались. Фикс: новый `app/ai/ru_validators.py` (контрольные суммы ИНН/р-с/к-с по БИК, kpp, `arith_total_ok` с VAT-inclusive) — общий с quality-тестом; `compute_field_confidences` заземлён: проверяемые поля verified→0.97 / failed→0.25, суммы по арифметике, дата по формату, непроверяемые prior 0.85 (был 0.5). Результат: верный счёт 0.93 (было ~0.85), битый ИНН 0.25 (было ложно 0.95).

**4. Контраст/просмотр документа.** Реальный экран проверки из «Входящих»: `/inbox` → клик по документу → **`app/documents/[id]/page.tsx`** (НЕ `/documents/[id]/review`!). Эта страница была светлой темой (bg-white карточки) в тёмном приложении, причём значения `<dd>` без явного цвета наследовали светлый text-slate-100 body → светлый текст на белом = невидимо. Фиксы: (а) вся страница переведена на тёмную тему (bg-white→slate-900, border-slate-200→700, badge bg-*-100→*-900/40, и т.д.); (б) PDF-вьюер `pdf-viewer.tsx` переведён на тёмную тему + iframe `absolute inset-0 h-full w-full` (на всю область, без cap 800px); (в) окно документа на `calc(100vh-180px)` вместо фикс 640, правая колонка `overflow-auto`; (г) **PDF не отображался** — `SecurityHeadersMiddleware` слал `X-Frame-Options: DENY` + CSP `frame-ancestors 'none'` → браузер блокировал iframe → пустое белое поле; поменял на `SAMEORIGIN` + `frame-ancestors 'self'` + `frame-src 'self' blob:`.

**5. Orphan в savepoint-фиксе `_upsert_party`.** Первый фикс гонки был неполным: `db.add(party)` стоял СНАРУЖИ `begin_nested()`, поэтому откат savepoint не убирал pending-INSERT → последующий flush в `process_approved_document` повторял вставку → UniqueViolation → PendingRollbackError (E2E: снова 4/6). Правильно: `db.add` ВНУТРИ `begin_nested()` (откат сам чистит), БЕЗ `expunge` (он падает «not present in session», т.к. объект уже откачен). Тест усилен: после upsert делает `s.flush()` в той же сессии (воспроизводит orphan), 8/8 стабильно.

**ВАЖНО про деплой:** celery-worker/celery-beat — ОТДЕЛЬНЫЕ образы (тот же Dockerfile). `docker compose build backend frontend` их НЕ пересобирает → воркеры на старом коде. Всегда пересобирать `backend celery-worker celery-beat frontend` и `up -d --force-recreate`.

Развёрнуто пересборкой backend+frontend; миграция применяется авто на старте backend. См. [[project-downstream-agent-tests]], [[project-invoice-extraction-quality]].
