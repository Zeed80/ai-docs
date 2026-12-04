---
name: project_engineering_projections_ui_e2_2026_07_13
description: E2 плана DXF CAD — UI проекций инженерной ревизии (CAD IR/чертёж/BOM/техпроцесс с current/stale) построен и проверен живьём
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнен E2 из DXF_CAD_DEVELOPMENT_PLAN.md (коммиты 496d6a6 код, 4f7d93f план; 2026-07-13). Чисто фронтендовая доработка — backend проекций был готов.

**Что сделано:** `frontend/components/engineering/ProjectionsPanel.tsx` добавлен на страницу `/engineering/[projectId]`. Показывает список проекций выбранной ревизии (`GET /api/engineering/revisions/{id}/projections`): тип артефакта (CAD IR снимок / Чертёж / Спецификация BOM / Техпроцесс), бейдж `state` — зелёная «актуальна» / янтарная «устарела», короткий entity_id (8 символов) + дата; deep-link «Открыть» для CAD IR (через `metadata.generation_id` → `/cad/{genId}`) и для drawing (`/drawings/{id}`). Форма связывания (dropdown entity_type + UUID + роль) показывается только для непринятой ревизии (`POST .../projections`). API-методы `listProjections`/`createProjection` в `frontend/lib/engineering-api.ts` + тип `EngineeringProjection`.

**Живая проверка (playwright, claude@test.com):** создан проект+ревизия через API, связана реальная `cad_ir_revision` (id из БД `docker exec infra-postgres-1 psql -U postgres -d ai_workspace -tAc "SELECT id FROM cad_ir_revisions LIMIT 1"`) с metadata.generation_id — панель отрисовала строку CAD IR + бейдж «актуальна» + рабочий «Открыть». Скриншот подтверждает.

**Гочи:** (1) `page.request.post` в playwright НЕ добавляет CSRF — нужен заголовок `X-CSRF-Token` из cookie `csrf_token` (иначе 403). (2) Проекция валидирует существование target по entity_type→модель (`_PROJECTABLE_MODELS`), поэтому фейковый UUID → 404; для смоука брать реальный id. (3) Схема отдаёт поле как `metadata` (serialization_alias), не `metadata_`. (4) state=current/stale — per-revision: новая канонич. ревизия проекта помечает проекции ПРЕДЫДУЩЕЙ как stale (логика в backend, покрыта test_engineering_api::test_revision_lifecycle_and_projection).

**Осталось по E:** E3 (change management), E4 (EBOM/MBOM), E5 хвост (exact B-Rep interference, exploded view). Следующее по очередности плана после E2: C2-C4 (машиночитаемый ЕСКД-профиль ГОСТ, редактор штампа/рамки, структурные аннотации — допуски/базы/шероховатость/резьбы как CAD-сущности). Связь: [[project_vectorize_semantics_b2_b6_2026_07_13]] [[project_cad_section_i1_i3_2026_07_12]]
