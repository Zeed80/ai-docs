---
name: project_eskd_profile_c2_2026_07_13
description: "C2 плана DXF CAD — машиночитаемый версионируемый профиль ЕСКД (rule_id + fix_hint + цитата), покрытие ГОСТ 2.304/2.307 добавлено"
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнен C2 из DXF_CAD_DEVELOPMENT_PLAN.md (коммит 324a919; 2026-07-13). Backend + frontend.

**Что сделано:**
- Новый `backend/app/ai/eskd_profile.py` — версионируемый реестр правил ЕСКД. Константа `ESKD_PROFILE_VERSION="1.0.0"` (бампить при любом изменении правила). Dataclass `EskdRule(rule_id, code, gost, clause, level, default_severity, fix_hint)`. `RULES: dict[code→EskdRule]`, `rule_for(code)`. Также `GOST_2304_TEXT_HEIGHTS_MM`.
- `cad_validate.eskd_issue(code, message, entity_ids, severity=None)` — новый хелпер параллельно старому `_issue`; резолвит правило из реестра и штампует `rule_id` + `fix_hint` + `norm_ref` (голая цитата ГОСТ) + level + severity. Все ЕСКД-чеки переведены на него (`_check_line_weights`, `_check_scale_standard`, `_check_sheet_format`, `_check_title_block_complete`, `_check_contour_geometry`, `_check_roughness_values`).
- Схема: `ValidationIssueIR` +`rule_id`/`fix_hint`; `ValidationReportIR` +`eskd_profile_version` (пишется в `validate_ir`).
- Новое покрытие: `_check_text_heights` (ГОСТ 2.304 — высота шрифта из ряда 2,5/3,5/5/7… мм, ТОЛЬКО при известном масштабе, px×scale→мм, info) и `_check_dimension_complete` (ГОСТ 2.307 — DimensionEntity обязан иметь value_mm ИЛИ text, иначе warn). Коды `ESKD_TEXT_HEIGHT`/`ESKD_DIMENSION_INCOMPLETE`.
- Frontend: `IrValidationIssue` +`norm_ref`/`rule_id`/`fix_hint`; `ValidationPanel.tsx` показывает под замечанием цитату и «→ fix_hint».

**КРИТИЧНАЯ ГОЧА (стоила одного фейла):** `norm_ref` ОБЯЗАН оставаться голой цитатой ГОСТ ("ГОСТ 2.303-68"), НЕ добавлять пункт/clause. `norm_citation.resolve_norm_citations` делает `_doc_code_base` (rpartition по "-", отрезает год) и prefix-match против ингестированных NormativeDocument — если в norm_ref есть ", п. 2, табл. 1", резолв ломается (тест `test_full_check_resolves_norm_citations_against_ingested_corpus`). Пункт живёт в реестре (rule.clause) и передаётся через rule_id, а не через norm_ref.

**Тесты:** 40 в test_cad_validate (обновлён старый citation-тест на `startswith`, +6 новых на profile/2.304/2.307). Полный CAD-сьют 126 passed. Известные преэкзистирующие падения: agent_role_dispatch, router structured_output (не связаны).

**Осталось по C:** C3 (редактор рамки/штампа/основной надписи), C4 (структурные аннотации — допуски/базы/шероховатость/резьба как CAD-сущности), C5 (release package с hash-манифестом). Связь: [[project_engineering_projections_ui_e2_2026_07_13]] [[project_vectorize_semantics_b2_b6_2026_07_13]]
