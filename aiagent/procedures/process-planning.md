---
name: process-planning
description: "Техпроцесс из чертежа, маршрутные и операционные карты, нормы времени, нормоконтроль ТП и НТД"
---
# Техпроцессы и нормирование

## Документы технолога (ГОСТ ЕСТД)
- **Титульный лист (ТЛ)** — ГОСТ 3.1105-2011;
- **Маршрутная карта (МК)** — последовательность операций (строки М/О/А/Б/К/Т); ГОСТ 3.1118-82;
- **Операционная карта (ОК)** — обработка резанием (ГОСТ 3.1404 / 3.1702), слесарно-сборочная (ГОСТ 3.1407 / 3.1707), сварка (ГОСТ 3.1705), термообработка (ГОСТ 3.1405), покрытия (ГОСТ 3.1408);
- **Комплектовочная карта (КК)** — состав сборочной единицы с контролем 100% разноски BOM; ГОСТ 3.1123-84;
- **Ведомость оснастки и инструмента (ВО)** — с разделением «На складе ЦИЗ» / «Под заказ»; ГОСТ 3.1122-84;
- **Ведомость материалов (ВМ)** — основные заготовки (КИМ) и вспомогательные материалы (СОЖ, проволока, газы, ЛКП); ГОСТ 3.1123-84;
- **Карта эскизов (КЭ)** — операционные эскизы с базами ГОСТ 21495; ГОСТ 3.1105-2011;
- **Маршрутно-сопроводительный лист (МСЛ)** — цеховой паспорт партии с QR-кодом (`/technology/shop-floor/<qr_token>`).

## Новые разделы в интерфейсе
- `/equipment` — парк станков и постов с цифровыми паспортами, оснастка, КИП с контролем сроков поверки и тарифная сетка ЕТКС;
- `/tooling` — единый реестр инструмента (в наличии на складе ЦИЗ + витрина «под заказ» из каталогов/веба), инструментальные сборки (L/D) и автозаявка дефицита в `/procurement`;
- `/technology/{id}` — `TechProcess Studio` (детали и сборки из BOM, припуски, себестоимость, экспорт полного комплекта PDF со штампами ГОСТ 3.1103 и XLSX).

## Быстрый 2-шаговый цикл для чертежа из чата (`document_id`) или `/drawings` (`drawing_id`) — РЕКОМЕНДУЕТСЯ
1. **Вызови `tech` `action=synthesize_tp_from_drawing`** (`body: {document_id, batch_size: 10, auto_equip: true, commit_plan: true}` — либо `drawing_id` для CAD-чертежа). Инструмент за **один шаг** выполняет 2-проходный VLM-разбор штампа ГОСТ 2.104 и поверхностей, проверяет полноту данных, синтезирует маршрут ГОСТ 3.1118/3.1404 с установами, переходами и нормами времени, автоматически подбирает станки/оснастку/КИП из парка предприятия и сохраняет готовый ТП в БД (`status="created"`, `plan_id`).
   - Если в ответе `status == "needs_clarification"` (или `needs_clarification == true`) — **немедленно остановись и спроси пользователя через `clarify`** с вопросами из `clarification_questions`. После ответа пользователя повтори `synthesize_tp_from_drawing` с `material_override` / `blank_type_override` / `user_hint`.
2. **Выгрузи комплект карт ГОСТ ЕСТД**: вызови `tech` `action=export_estd_package` (**`entity_id: plan_id` строго на верхнем уровне вызова, НЕ внутри `body`!** `body: {format: "pdf", forms: ["ТЛ","МК","ОК","ВО","ВМ","МСЛ"], save_document: true}`). При необходимости расчёта себестоимости добавь `tech` `action=recalculate_tp_cost` (`entity_id: plan_id, body: {batch_size}`).
3. **ПРАВИЛО ОСТАНОВКИ**: как только `export_estd_package` (или `export_gost_forms`) вернул `status: "ok"` и `download_url`, закрой пункты `todo` (`status: "done"`) и **СРАЗУ напиши финальный инженерный ответ пользователю** (паспорт детали, маршрут операций, оборудование, замечания и ссылки на PDF). **НЕ вызывай повторно `process_plan_validate`, `list_equipment`, `operation_add` и НЕ пересоздавай ТП!**
4. **Правка существующего черновика ТП**:
   - Если в уже созданном ТП не привязаны станки/оснастка/КИП — вызови `tech` `action=auto_equip_tp` (`entity_id: plan_id`), а для точечной правки конкретной операции — `tech` `action=operation_update` (`entity_id: operation_id`, `body: {...}`).
   - **НЕ вызывай `tech.delete_process_plan` [GATE]** для правки собственного черновика в середине хода — редактируй операции или запускай `auto_equip_tp` напрямую.
   - Для просмотра всех станков парка используй `tech` `action=list_equipment` с `filters: {resource_type: "machine"}` **без текстового `q`** (парк компактный, а поиск по окончаниям вроде «токарная» может дать пустой список).

## Интерактивный режим технолога (ОБЯЗАТЕЛЬНО при неполных данных чертежа)
1. После вызова `tech` `action=synthesize_tp_from_drawing` или `analyze_drawing_document` **ПЕРВЫМ ДЕЛОМ проверь** поля ответа `needs_clarification`, `missing_fields`, `clarification_questions` и `drawing.material`.
2. **КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО** выдумывать или подставлять «Сталь 45» / «Круг ГОСТ 2590», если марка материала не считана со штампа или нечитаема! От материала зависят вид заготовки (отливка/поковка/прокат), выбор оборудования и режимы резания.
3. Если `needs_clarification == true` (не распознан `material` или `surfaces`) либо для выбора оборудования/заготовки критически не хватает данных от пользователя (например, не ясно: отливка или прокат, единичное или серийное производство):
   - **НЕ сохраняй** неполный/выдуманный ТП в БД и **НЕ выгружай** карты на угаданном материале.
   - Коротко перечисли, **что уже успешно считано с чертежа** (наименование, обозначение, габариты, масса, распознанные поверхности, резьбы, шероховатости, ТТ).
   - **Немедленно вызови инструмент `clarify`** с вопросом и вариантами из `clarification_questions` (человек ответит кнопкой или текстом).
4. После получения ответа пользователя передай уточнённые данные в `tech` `action=synthesize_tp_from_drawing` (`body: {document_id, material_override, blank_type_override, batch_size, user_hint}`) и доведи разработку ТП до готового результата.
5. **Важные технические правила**:
   - Для файлов чертежей из чата (`document_id`) используй `synthesize_tp_from_drawing` (основной 1-шаговый путь) либо `analyze_drawing_document` → `create_manual_tp` (передав `document_id`, `material`, `blank_type`, `batch_size_default`, `auto_equip: true` и `custom_operations` из поля `ready_custom_operations` ответа `analyze_drawing_document`). **НЕ передавай `document_id` в `generate_tp_from_drawing`** (он работает только с `drawing_id` из CAD-реестра `/drawings`).
   - Во всех действиях над конкретным ТП (`process_plan_get`, `operation_add`, `auto_equip_tp`, `export_gost_forms`, `export_estd_package`, `recalculate_tp_cost`, `process_plan_validate`, `norm_estimate_suggest`) передавай **`entity_id: plan_id` на верхнем уровне аргументов** (рядом с `action`), а не внутри `body`.
   - Для чугунных отливок (`СЧ`, `ВЧ`, `КЧ` — `ISO K`) заготовка — **отливка по ГОСТ 26645**, операция `005` — **входной контроль и очистка отливки** (не отрезка круга на ленточнопильном станке).

## Полный цикл для детали (чертёж или ручной/шаблонный ТП)
1. Если прикреплён чертёж (`document_id`) — вызови `tech` `action=analyze_drawing_document` (`body: {document_id, web_fallback: true}`), чтобы визуально считать штамп (автоповорот + крупный кроп ГОСТ 2.104), геометрию, материал, массу, допуски, Ra и ТТ. Если `needs_clarification == true` — остановись и спроси пользователя через `clarify` (см. раздел выше).
2. Рассчитай межоперационные припуски и операционные размеры для критических поверхностей через `tech` `action=calculate_allowances` (`body: {surface_type, nominal_mm, tolerance, roughness_ra, heat_treated}`).
3. Проверь парк оборудования через `tech` `action=list_equipment` / `action=match_equipment` (или используй `machine_resource_id` из `route_card`) и инструмент (в наличии + под заказ) через `tech` `action=search_tooling` (`filters: {availability_source: "in_stock" | "orderable", iso_group}`).
4. Сохрани ТП в БД через `tech` `action=create_manual_tp` (передав `document_id`, `product_name`, `product_code`, `material`, `blank_type`, `batch_size_default`, `auto_equip: true`, `custom_operations` или `template_preset`) либо `generate_tp_from_drawing` (ТОЛЬКО если есть `drawing_id` из `/drawings`).
5. Посчитай плановую себестоимость через `tech` `action=recalculate_tp_cost` (`entity_id: plan_id, body: {batch_size}`), проверь расширенный нормоконтроль `tech` `action=extended_normcontrol` (`entity_id: plan_id`), выгрузи комплект ГОСТ ЕСТД в PDF/XLSX через `tech` `action=export_estd_package` (`entity_id: plan_id, body: {format: "pdf", forms: ["ТЛ","МК","ОК","ВО","ВМ","МСЛ"], save_document: true}`) и при необходимости выпусти партию в цех через `tech` `action=release_tp_batch` (`entity_id: plan_id, body: {batch_qty, order_code}`).
6. Если не хватает инструмента — предложи и вызови `tech` `action=create_tooling_deficit_request` [GATE] (`body: {tooling_item_ids: [...], batch_size}`).

## Полный цикл для сборки / сварного узла (по спецификации BOM)
1. Найди или проверь спецификацию через `tech` `action=bom_list` / `bom_get`.
2. Вызови `tech` `action=generate_tp_from_bom` (`body: {bom_id, is_welded: true|false, batch_size, generate_child_part_plans: true}`) — система построит маршрут сборки/сварки по ГОСТ 3.1707 / 3.1705 со 100% разноской позиций КД, моментами затяжки и расчётом себестоимости.
3. Проверь `tech` `action=extended_normcontrol` (`entity_id: plan_id`), выгрузи полный комплект карт с Комплектовочной картой (КК) через `tech` `action=export_estd_package` (`entity_id: plan_id, body: {format: "pdf", forms: ["ТЛ","МК","ОК","КК","ВО","ВМ","МСЛ"], save_document: true}`) и при запросе выпусти МСЛ в цех через `tech` `action=release_tp_batch`.

## Техпроцесс, МК и ОК по прикреплённому чертежу (PNG/JPG/PDF)
**НИКОГДА не отказывайся от чертежа после `documents.read`!** Обычный текстовый OCR с чертежей часто даёт < 50 символов.
1. Если в чате прикреплён чертёж (`document_id`) — **сразу вызывай `tech` `action=analyze_drawing_document` с `body: {document_id, web_fallback: true}`** (визуально читает чертёж через VLM, распознаёт поверхности, допуски, Ra, материал, строит **Маршрутную карту МК (ГОСТ 3.1118)**, **Операционную карту ОК (ГОСТ 3.1702)**, подбирает **оборудование, станочную оснастку, КИП и режущий инструмент** со склада/каталогов/интернета).
2. Опубликуй на Рабочий стол через `workspace.general` обе таблицы: `route_card_report` (МК) и `operation_card_report` (ОК). Если пользователь просит отдать техпроцесс файлом (`.xlsx` по ГОСТ ЕСТД или `.docx`/`.pdf`), вызови `tech` `action=export_gost_forms` (для сохранённого `plan_id`) либо оформи полный комплект карт через `workbench.create_file` / `workbench.run_python` и дай ссылки на скачивание.
3. В чате дай структурированный инженерный итог: паспорт детали, заготовка, перечень оборудования и оснастки, сводка инструмента и замечания (`warnings`), а если попросили найти цены/поставщиков — дополни через `search` `action=research` (`mode=deep`). Для точных расчётов допусков, размерных цепей, масс заготовки и мощностей резания используй `workbench.run_python`.

## Техпроцесс из оцифрованного чертежа (если уже есть `drawing_id`)
1. `documents` `action=get` — чертёж с элементами.
2. `tech` `action=process_plan_draft_from_document` (или `generate_tp_from_drawing`) — черновик ТП.
3. `tech` `action=ntd_run_check` — проверка по НТД.
4. `tech` `action=norm_estimate_suggest` — нормы по аналогам.
5. ТП — на Рабочий стол для проверки.
6. `tech` `action=process_plan_approve` [GATE] — после решения технолога.

Каждый элемент ТП ссылается на ГОСТ или стандарт предприятия из базы НТД
(`tech` `action=ntd_list`/`ntd_get`).

## Нормы времени
- **Основное (To)** — по режимам, `tech` `action=calculate_cutting_params`.
- **Вспомогательное (Tв)** — установка, измерения, около 15–30% от To.
- **Обслуживание рабочего места** — около 5–8% от To + Tв.
- **Подготовительно-заключительное** — на партию, обычно 10–20 мин.

## Несоответствия и обучение
- Нарушение НТД — `tech` `action=correction_record` с нарушением и ссылкой на стандарт.
- Повторяющиеся однотипные исправления — предложи правило:
  `tech` `action=learning_rule_create`.
