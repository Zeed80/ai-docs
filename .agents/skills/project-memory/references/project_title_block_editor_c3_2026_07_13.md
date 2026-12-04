---
name: project_title_block_editor_c3_2026_07_13
description: "C3 плана DXF CAD — структурированный редактор основной надписи (ГОСТ 2.104), поля штампа в IR + set_title_block PATCH-op + панель, живьём"
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнен C3 (основная надпись) из DXF_CAD_DEVELOPMENT_PLAN.md (коммиты 7f5cc1c, 09f42fb; 2026-07-13). Backend + frontend, проверено живьём.

**Что сделано:**
- `backend/app/ai/cad_ir/title_block.py` — `apply_title_block(ir, fields)`. Структурированные поля формы 1 ГОСТ 2.104 (`TITLE_BLOCK_FIELDS`: designation/name/material/scale/mass_kg/litera/sheet_no/sheet_count/developer/checked_by/norm_checked_by/approved_by/date/company) хранятся в `ir.sheet.title_block["fields"]` и рендерятся текстом в ячейки штампа. Размещение ПРОПОРЦИОНАЛЬНО региону штампа (форма 185×55мм маппится на pixel-box региона) — работает и на пустом листе (регион из размера листа+scale), и на скане (detected region), без зависимости от масштаба. Рисует рамку+сетку штампа если `ir.sheet.frame` false и есть scale. Идемпотентно: старые лейблы (tag `evidence=["title_block_text"]`) заменяются, рамка (tag `title_block_frame`) добавляется однократно.
- PATCH-op `set_title_block` (image_generation.py) + поле `title_block: dict`. После apply перестраивает `by_id` кэш (ir.entities заменяется). origin="editor".
- ЕСКД-чек полноты штампа (`_check_title_block_complete`) при наличии structured fields судит по обязательным обозначение+наименование.
- Frontend: `frontend/components/cad/TitleBlockPanel.tsx` (сворачиваемая форма) в CadWorkspace над ValidationPanel; тип IrPatchOp +set_title_block.

**Самосогласованность (коммит 09f42fb):** генерируемый штамп сначала использовал 4.2/4.0мм высоты для наименования/обозначения — новый C2-чек ESKD_TEXT_HEIGHT (ГОСТ 2.304) их флагал (пайплайн флагал собственный штамп!). Исправлено на номинальные 5.0мм + регресс-тест `test_generated_stamp_is_eskd_text_height_clean`. Мелкие лейблы (2.0-3.4мм) округляются к ряду в пределах допуска 0.35мм.

**Живая проверка (playwright через UI на ptsai.ru):** создан лист A4 с рамкой, открыта панель, заполнены обозначение/наименование/материал/масштаб, «Заполнить штамп» → 14 лейблов отрендерены (вкл. «Вал ведущий»), поля персистятся в IR, ESKD_TITLE_BLOCK_INCOMPLETE снят. Скриншот подтверждает + видно C2 fix-hints под замечаниями («→ Приведите высоту шрифта…»).

**Тесты:** 8 в test_cad_title_block_editor + API-тест `test_patch_ir_set_title_block_fills_stamp` (проверяет DXF несёт текст штампа). Полный CAD-сьют 135 passed.

**Осталось по C:** C3 хвост (редактор зон листа), C4 (структурные аннотации — допуски/посадки, базы, шероховатость, сварка, резьба как CAD-сущности), C5 (release package с hash-манифестом). Связь: [[project_eskd_profile_c2_2026_07_13]] [[project_vectorize_semantics_b2_b6_2026_07_13]]
