---
name: cutting-tools
description: "Подбор режущего инструмента по поверхности детали (форма, Ra, допуск, ISO-материал), поиск по критериям, аналоги и импортозамещение, анализ поставщиков и загрузка каталогов"
---
# Подбор режущего инструмента и работа с поставщиками

## 1. Подбор по обрабатываемой поверхности (форма, Ra, допуск, материал)
Если пользователь описывает поверхность детали (например: «отверстие Ø42 H7, глубина 60 мм, Ra 1.6, сталь 12Х18Н10Т» или «паз шириной 12 мм, Д16Т, Ra 0.8»), **начинай с `tool_catalog` `action=select_for_surface`**:
- Передай `surface_type` (`hole`/`blind_hole`/`through_hole`/`thread_internal`/`thread_external`/`plane`/`pocket`/`slot`/`groove`/`external_cylinder`/`internal_cylinder`/`chamfer`), `workpiece_material`, `hardness_hrc`, `diameter_mm`, `depth_mm`, `width_mm`, `roughness_ra`, `tolerance`, `thread_spec`, `max_price`, `in_stock_only`, `web_fallback=true`.
- Инструмент сам определит группу **ISO 513 (P/M/K/N/S/H)**, соберёт цепочку этапов (черновой → получистовой → чистовой), проверит предупреждения (`L/D ≥ 5` внутренний подвод СОЖ, `Ra ≤ 0.4` шлифование, `L/D ≥ 4` антивибрационная оправка), найдёт позиции в локальных каталогах, проверит остатки на складе и при нехватке доберёт варианты в интернете.
- Опубликуй готовый `report` на Рабочий стол через `workspace.general` как есть; для точного расчёта режимов (`n`, `Vf`, мощность, основное время) дополни через `tech` `action=calculate_cutting_params` или `workbench.run_python`, а при необходимости выгрузи ведомость инструмента в `.xlsx`/`.docx` через `workbench.create_file`.

## 2. Критериальный поиск инструмента
1. В локальных каталогах — `tool_catalog` `action=search_positions` (точный артикул + опечатки + смысл; фильтры `tool_type`, `supplier_id`, `has_price`, `has_image`).
2. По фото/эскизу — `tool_catalog` `action=search_visual` (`image_base64` + уточнение словами).
3. Если в локальных каталогах пусто или мало вариантов — сразу дополни через `search` `action=research` (`mode=deep`) с `filetype="pdf"`/`"xlsx"` для паспортов и прайсов.

## 3. Аналоги и импортозамещение (Sandvik/Walter/ISCAR → ZCC-CT/Korloy/TaeguTec/КЗТС)
1. Если позиция есть в базе — `tool_catalog` `action=similar_positions` (`entry_id`, `exclude_same_supplier=true`).
2. Для точной замены по ISO-коду пластины (`CNMG 120408-PM 4325`, `APMT 160408` и т.п.) запусти `search` `action=research` (`mode=deep`, `publish=true`): найди официальную таблицу перекрёстных аналогов по геометрии стружколома и сплаву (ISO P/M/K/N/S/H), проверь наличие и цены в РФ со сносками `[n]`.
3. Всегда явно отмечай, что геометрию, радиус вершины и посадку в державку нужно сверить перед закупкой.

## 4. Комплексный анализ и сравнение поставщиков инструмента
Объединяй внутренние данные и живой веб-поиск:
1. Внутри: `suppliers` (`trust_score`, `check_requisites`, `price_history`), `tool_catalog` (`list_catalogs`, `list_entries`).
2. В интернете: `search` `action=research` (`mode=deep`) — официальный сайт, статус дилера, актуальные цены/прайсы (`.xlsx`/`.pdf`), сроки поставки, наличие на складе в РФ.
3. Итог — сравнительная матрица на Рабочий стол (`workspace.general`): поставщик | надёжность | каталоги/ассортимент | цены/условия | риски | рекомендация.

## 5. Поиск каталогов поставщика и загрузка в систему
- Только найти → `tool_catalog` `action=discover_catalogs` (`supplier_name`) → опубликовать `report` через `workspace.general`.
- Найти и загрузить → `tool_catalog` `action=attach_web_catalog` (`supplier_name`) → опубликовать `report` → статус через `ingest_status`.
- Если сайт за стеной бота или ЛК → `computer_use` (`desktop_start` → `desktop_open`/`desktop_save_download`), см. `procedures.read("supplier-catalogs")`.

## 6. Срочная закупка при дефиците на складе
1. Проверь остатки (`warehouse`) и каталоги текущих поставщиков (`tool_catalog.search_positions`).
2. При нехватке найди альтернативных поставщиков с наличием в РФ (`search.research(mode=deep)`).
3. Подготовь сравнительную таблицу и черновик запроса КП (`procurement.send_rfq` [GATE] — только после подтверждения человека).

## 7. Чертёж (PNG/JPG/PDF) → МК + ОК + инструмент + оборудование + оснастка
1. **Если прикреплён файл чертежа (`document_id`)** — сразу вызывай `tech` `action=analyze_drawing_document` (`body: {document_id, web_fallback: true}`), НЕ полагайся на `documents.read` (текстовый OCR не видит геометрию чертежа).
2. Опубликуй готовые `route_card_report` (Маршрутная карта) и `operation_card_report` (Операционная карта и инструмент) на Рабочий стол через `workspace.general`.
3. Если нужно дополнительно подобрать конкретный инструмент/станок по цене в интернете — вызови `search` `action=research` (`mode=deep`) со ссылками `[n]`.
