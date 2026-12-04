---
name: project-spec-tables
description: "Spec-таблицы (2026-06-12) — декларативный TableSpec-движок, данные SQL→стол напрямую, правки без LLM"
metadata: 
  node_type: memory
  type: project
  originSessionId: 942c3b12-adbf-46eb-981f-217db10d589a
---

Реализован TableSpec-движок (2026-06-12): «таблица = спецификация, данные = SQL». Связан с [[project-agent-refactor-2026-06]].

- `backend/app/domain/table_spec.py` — TableSpec/PatchOp, каталог источников (invoices с агрегатом items_list через string_agg, invoice_items, suppliers) с русскими синонимами полей и стеммингом окончаний (_RU_ENDINGS); исполнитель всегда отдаёт true total (cap MAX_ROWS=5000, флаг truncated); smart-фильтр = стемминг-токены + числа как word-boundary regex + расширение через CanonicalItem.
- `backend/app/api/spec_tables.py` — /api/workspace/agent/spec-table, /patch (ops или русская command), /catalog. Spec хранится в workspace-блоке.
- Fast-path в orchestrator `_try_spec_table_patch_directly`: распознанная правка («добавь столбец с ндс перед суммой», «отсортируй по…», «покажи только…») применяется к последней spec-таблице за 0 LLM; нераспознанная/ошибка → обычный dispatch.
- capability `workspace` actions: spec_table / spec_table_patch / spec_table_catalog (главный инструмент таблиц в capabilities.yml); legacy invoice_table/pivot оставлены.

**Why:** модель не должна быть транспортом данных (теряет строки, медленно); полные данные гарантирует SQL.

**How to apply:** новые поля/источники добавлять ТОЛЬКО в каталог SOURCES (whitelist — модель не пишет SQL). Источников 9: invoices, invoice_items, suppliers, warehouse (below_min «Да/Нет» = дефицит), documents, payments (join Invoice+Party), anomalies, emails (вычисляемые has_attachments/direction), drawings (title/material из JSON title_block через .as_string()). Smart-фильтр через карту _smart_targets (text-колонка + canonical_item_id per source). Морфология: стрип окончаний (_RU_ENDINGS, включая «ие»/«ые») + фолбэк беглой гласной (_drop_fleeting_vowel) — «остатка»/«остаток», «перечнем»/«перечень», «наименования»/«наименование» матчатся, «сумма»≠«сумка», «номер»≠«номенклатура».
