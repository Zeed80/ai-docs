/**
 * Human-readable Russian labels and batch compaction for agent tool calls and
 * pre-execution plans displayed in the chat panel.
 */

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HEX_HASH_RE = /^[0-9a-f]{24,}$/i;
const LEGACY_PLAN_CODE_RE = /^([a-z][a-z0-9_]*)\s*:\s*([a-z0-9_.-]+)$/i;

const CAPABILITY_ALIASES: Record<string, string> = {
  technology: "tech",
  invoice: "invoices",
  document: "documents",
  supplier: "suppliers",
};

export const CAPABILITY_BADGES: Record<string, string> = {
  tech: "Техпроцессы",
  tool_catalog: "Каталоги инструмента",
  documents: "Документы",
  invoices: "Счета",
  suppliers: "Поставщики",
  warehouse: "Склад",
  email: "Почта",
  procurement: "Закупки",
  payments: "Платежи",
  anomalies: "Аномалии",
  normalization: "Нормализация",
  workspace: "Рабочий стол",
  sheets: "Таблицы",
  search: "Поиск",
  memory: "Память",
  engineering: "Инжиниринг",
  analytics: "Аналитика",
  agent_control: "Задачи",
  image_studio: "Студия чертежей",
  cad_review: "Проверка чертежей",
  cad_editor: "CAD-редактор",
  procedures: "Регламенты",
  clarify: "Уточнение",
  vault: "Хранилище",
  workbench: "Расчёты",
  computer_use: "Браузер",
  mcp: "Внешний инструмент",
  todo: "План",
  tools: "Инструменты",
};

const CAPABILITY_NOUNS: Record<string, string> = {
  email: "в почте",
  invoices: "по счетам",
  documents: "по документам",
  suppliers: "по поставщикам",
  payments: "по платежам",
  anomalies: "по аномалиям",
  tool_catalog: "в каталогах",
  workspace: "на рабочем столе",
  memory: "в памяти",
  analytics: "в аналитике",
  tech: "в техпроцессах",
  warehouse: "на складе",
  procurement: "по закупкам",
  normalization: "в справочниках",
  sheets: "в таблицах",
  search: "в интернете",
  engineering: "в проектах",
  agent_control: "в задачах",
  image_studio: "в студии чертежей",
  cad_review: "по чертежу",
  cad_editor: "в CAD-редакторе",
  procedures: "в регламентах",
  computer_use: "в браузере",
  workbench: "в расчётах",
  vault: "в хранилище",
  mcp: "во внешнем сервисе",
};

const OPERATION_TYPE_GENITIVE: Record<string, string> = {
  turning: "токарной обработки",
  lathe: "токарной обработки",
  milling: "фрезерования",
  mill: "фрезерования",
  drilling: "сверления",
  drill: "сверления",
  grinding: "шлифования",
  grind: "шлифования",
  boring: "растачивания",
  welding: "сварки",
  weld: "сварки",
  heat_treatment: "термообработки",
  thermal: "термообработки",
  inspection: "технического контроля",
  control: "технического контроля",
  qc: "технического контроля",
  blank: "заготовительной резки",
  cutting: "заготовительной резки",
  sawing: "заготовительной резки",
  laser: "лазерной резки",
  bending: "гибки",
  assembly: "сборки",
  coating: "нанесения покрытия",
  painting: "окрашивания",
  edm: "электроэрозионной обработки",
  deburring: "слесарной обработки",
  bench: "слесарной обработки",
  threading: "нарезания резьбы",
  broaching: "протягивания",
  gear_cutting: "зубонарезания",
  washing: "промывки",
  marking: "маркировки",
  packaging: "упаковки",
};

type PhraseTuple = readonly [intent: string, active: string, done: string];

const EXACT_PHRASES: Record<string, PhraseTuple> = {
  // tech
  "tech.process_plan_list": [
    "посмотрю список техпроцессов",
    "Проверяю список техпроцессов",
    "Проверен список техпроцессов",
  ],
  "tech.process_plan_get": [
    "открою техпроцесс",
    "Открываю техпроцесс",
    "Открыт техпроцесс",
  ],
  "tech.process_plan_create": [
    "создам техпроцесс",
    "Создаю техпроцесс",
    "Создан техпроцесс",
  ],
  "tech.create_manual_tp": [
    "создам техпроцесс",
    "Создаю техпроцесс",
    "Создан техпроцесс",
  ],
  "tech.create_process": [
    "создам техпроцесс",
    "Создаю техпроцесс",
    "Создан техпроцесс",
  ],
  "tech.process_plan_validate": [
    "проведу нормоконтроль техпроцесса",
    "Проверяю техпроцесс (нормоконтроль ГОСТ)",
    "Проведён нормоконтроль техпроцесса",
  ],
  "tech.process_plan_approve": [
    "утвержу техпроцесс",
    "Утверждаю техпроцесс",
    "Техпроцесс утверждён",
  ],
  "tech.delete_process_plan": [
    "удалю техпроцесс",
    "Удаляю техпроцесс",
    "Техпроцесс удалён",
  ],
  "tech.operation_add": [
    "добавлю операцию в техпроцесс",
    "Добавляю операцию в техпроцесс",
    "Добавлена операция в техпроцесс",
  ],
  "tech.operation_update": [
    "обновлю операцию техпроцесса",
    "Обновляю операцию техпроцесса",
    "Обновлена операция техпроцесса",
  ],
  "tech.operation_template_list": [
    "посмотрю шаблоны операций",
    "Проверяю шаблоны операций",
    "Проверены шаблоны операций",
  ],
  "tech.operation_template_create": [
    "создам шаблон операции",
    "Создаю шаблон операции",
    "Создан шаблон операции",
  ],
  "tech.generate_cnc_programs": [
    "напишу управляющую программу (УП) для ЧПУ",
    "Пишу управляющую программу (УП) для ЧПУ",
    "Написана управляющая программа (УП)",
  ],
  "tech.generate_tp_from_drawing": [
    "разработаю техпроцесс по чертежу",
    "Разрабатываю техпроцесс по чертежу",
    "Разработан техпроцесс по чертежу",
  ],
  "tech.synthesize_tp_from_drawing": [
    "разработаю техпроцесс по чертежу",
    "Разрабатываю техпроцесс по чертежу",
    "Разработан техпроцесс по чертежу",
  ],
  "tech.process_plan_draft_from_document": [
    "подготовлю черновик техпроцесса по документу",
    "Готовлю черновик техпроцесса по документу",
    "Подготовлен черновик техпроцесса",
  ],
  "tech.generate_tp_from_bom": [
    "сформирую техпроцесс по спецификации",
    "Формирую техпроцесс по спецификации",
    "Сформирован техпроцесс по спецификации",
  ],
  "tech.analyze_drawing_document": [
    "проанализирую чертёж детали",
    "Анализирую чертёж детали",
    "Проанализирован чертёж детали",
  ],
  "tech.analyze_surfaces": [
    "проанализирую поверхности и допуски детали",
    "Анализирую поверхности и допуски детали",
    "Проанализированы поверхности детали",
  ],
  "tech.surface_specs_list": [
    "проверю список поверхностей детали",
    "Проверяю список поверхностей детали",
    "Проверен список поверхностей детали",
  ],
  "tech.blank_spec_set": [
    "задам параметры заготовки",
    "Задаю параметры заготовки",
    "Заданы параметры заготовки",
  ],
  "tech.auto_equip_tp": [
    "подберу оборудование, инструмент и оснастку",
    "Подбираю станки, инструмент и оснастку",
    "Подобраны станки, инструмент и оснастка",
  ],
  "tech.select_equipment_for_op": [
    "подберу оборудование для операции",
    "Подбираю оборудование для операции",
    "Подобрано оборудование для операции",
  ],
  "tech.match_equipment": [
    "подберу подходящие станки",
    "Подбираю подходящие станки",
    "Подобраны подходящие станки",
  ],
  "tech.list_equipment": [
    "проверю парк оборудования",
    "Проверяю парк оборудования",
    "Проверен парк оборудования",
  ],
  "tech.resource_list": [
    "проверю список станков и ресурсов",
    "Проверяю список станков и ресурсов",
    "Проверен список станков и ресурсов",
  ],
  "tech.resource_create": [
    "добавлю станок или ресурс в справочник",
    "Добавляю станок в справочник ресурсов",
    "Добавлен станок в справочник ресурсов",
  ],
  "tech.search_tooling": [
    "подберу режущий инструмент",
    "Подбираю режущий инструмент",
    "Подобран режущий инструмент",
  ],
  "tech.calculate_cutting_params": [
    "рассчитаю режимы резания",
    "Рассчитываю режимы резания",
    "Рассчитаны режимы резания",
  ],
  "tech.calculate_allowances": [
    "рассчитаю припуски на обработку",
    "Рассчитываю припуски на обработку",
    "Рассчитаны припуски на обработку",
  ],
  "tech.norm_estimate_suggest": [
    "рассчитаю нормы времени",
    "Рассчитываю нормы времени",
    "Рассчитаны нормы времени",
  ],
  "tech.norm_estimate_create": [
    "сохраню расчёт норм времени",
    "Сохраняю расчёт норм времени",
    "Сохранён расчёт норм времени",
  ],
  "tech.norm_estimate_approve": [
    "утвержу нормы времени",
    "Утверждаю нормы времени",
    "Утверждены нормы времени",
  ],
  "tech.recalculate_tp_cost": [
    "рассчитаю себестоимость техпроцесса",
    "Пересчитываю себестоимость техпроцесса",
    "Пересчитана себестоимость техпроцесса",
  ],
  "tech.export_estd_package": [
    "сформирую комплект карт ГОСТ ЕСТД",
    "Формирую комплект карт ГОСТ ЕСТД",
    "Сформирован комплект карт ГОСТ ЕСТД",
  ],
  "tech.export_gost_forms": [
    "сформирую карты ГОСТ ЕСТД (PDF)",
    "Формирую карты ГОСТ ЕСТД (PDF)",
    "Сформированы карты ГОСТ ЕСТД",
  ],
  "tech.normcontrol_check": [
    "проведу нормоконтроль техпроцесса",
    "Провожу нормоконтроль техпроцесса",
    "Проведён нормоконтроль техпроцесса",
  ],
  "tech.extended_normcontrol": [
    "проведу расширенный нормоконтроль",
    "Провожу расширенный нормоконтроль",
    "Проведён расширенный нормоконтроль",
  ],
  "tech.normcontrol_resolve": [
    "закрою замечание нормоконтроля",
    "Закрываю замечание нормоконтроля",
    "Закрыто замечание нормоконтроля",
  ],
  "tech.release_tp_batch": [
    "выпущу комплект техпроцессов",
    "Выпускаю комплект техпроцессов",
    "Выпущен комплект техпроцессов",
  ],
  "tech.create_tooling_deficit_request": [
    "создам заявку на недостающий инструмент",
    "Создаю заявку на недостающий инструмент",
    "Создана заявка на недостающий инструмент",
  ],
  "tech.bom_list": [
    "посмотрю список спецификаций",
    "Проверяю список спецификаций",
    "Проверен список спецификаций",
  ],
  "tech.bom_get": [
    "открою спецификацию",
    "Открываю спецификацию",
    "Открыта спецификация",
  ],
  "tech.bom_create": [
    "создам спецификацию",
    "Создаю спецификацию",
    "Создана спецификация",
  ],
  "tech.bom_update": [
    "обновлю спецификацию",
    "Обновляю спецификацию",
    "Обновлена спецификация",
  ],
  "tech.bom_approve": [
    "утвержу спецификацию",
    "Утверждаю спецификацию",
    "Спецификация утверждена",
  ],
  "tech.bom_stock_check": [
    "проверю наличие позиций по спецификации на складе",
    "Проверяю наличие по спецификации на складе",
    "Проверено наличие по спецификации на складе",
  ],
  "tech.bom_purchase_request": [
    "сформирую заявку на закупку по спецификации",
    "Формирую заявку на закупку по спецификации",
    "Сформирована заявка на закупку по спецификации",
  ],
  "tech.ntd_list": [
    "проверю нормативную документацию (НТД)",
    "Проверяю нормативную документацию (НТД)",
    "Проверена нормативная документация (НТД)",
  ],
  "tech.ntd_get": [
    "открою нормативный документ (НТД)",
    "Открываю нормативный документ (НТД)",
    "Открыт нормативный документ (НТД)",
  ],
  "tech.ntd_run_check": [
    "проверю соответствие нормативной документации",
    "Проверяю соответствие НТД и ГОСТ",
    "Проверено соответствие НТД и ГОСТ",
  ],
  "tech.ntd_findings": [
    "посмотрю замечания проверки НТД",
    "Проверяю замечания проверки НТД",
    "Проверены замечания проверки НТД",
  ],
  "tech.learning_suggest": [
    "подготовлю предложения по правилам технологии",
    "Готовлю предложения по правилам технологии",
    "Подготовлены предложения по правилам технологии",
  ],
  "tech.learning_rule_list": [
    "проверю правила технологии",
    "Проверяю правила технологии",
    "Проверены правила технологии",
  ],
  "tech.learning_rule_create": [
    "создам правило технологии",
    "Создаю правило технологии",
    "Создано правило технологии",
  ],
  "tech.learning_rule_activate": [
    "активирую правило технологии",
    "Активирую правило технологии",
    "Активировано правило технологии",
  ],
  "tech.learning_rule_reject": [
    "отклоню правило технологии",
    "Отклоняю правило технологии",
    "Отклонено правило технологии",
  ],
  "tech.correction_record": [
    "зафиксирую инженерную правку",
    "Фиксирую инженерную правку",
    "Зафиксирована инженерная правка",
  ],

  // search
  "search.web": [
    "поищу в интернете",
    "Ищу в интернете",
    "Выполнен поиск в интернете",
  ],
  "search.research": [
    "исследую источники в интернете",
    "Исследую источники в интернете",
    "Проверены источники в интернете",
  ],
  "search.plan": [
    "составлю план поиска",
    "Составляю план поиска",
    "Составлен план поиска",
  ],
  "search.browse": [
    "открою страницу в интернете",
    "Открываю страницу",
    "Прочитана страница",
  ],
  "search.read_source": [
    "прочитаю найденный источник",
    "Читаю источник",
    "Прочитан источник",
  ],
  "search.hybrid": [
    "поищу по базе предприятия",
    "Ищу по базе предприятия",
    "Выполнен поиск по базе предприятия",
  ],
  "search.nl": [
    "поищу по базе предприятия",
    "Ищу по базе предприятия",
    "Выполнен поиск по базе предприятия",
  ],
  "search.nl_to_query": [
    "сформирую поисковый запрос",
    "Формирую поисковый запрос",
    "Сформирован поисковый запрос",
  ],
  "search.similar": [
    "поищу похожие записи",
    "Ищу похожие записи",
    "Найдены похожие записи",
  ],
  "search.explain": [
    "проверю детали найденного результата",
    "Проверяю детали поиска",
    "Проверены детали поиска",
  ],
  "search.saved_queries": [
    "посмотрю сохранённые запросы",
    "Проверяю сохранённые запросы",
    "Проверены сохранённые запросы",
  ],

  // tool_catalog
  "tool_catalog.search_positions": [
    "поищу позиции в каталогах",
    "Ищу позиции в каталогах инструмента",
    "Выполнен поиск в каталогах инструмента",
  ],
  "tool_catalog.search_visual": [
    "поищу инструмент по изображению",
    "Ищу инструмент по изображению",
    "Выполнен поиск инструмента по изображению",
  ],
  "tool_catalog.select_for_surface": [
    "подберу инструмент под поверхность",
    "Подбираю инструмент под поверхность",
    "Подобран инструмент под поверхность",
  ],
  "tool_catalog.similar_positions": [
    "подберу аналоги инструмента в каталогах",
    "Подбираю аналоги инструмента",
    "Подобраны аналоги инструмента",
  ],
  "tool_catalog.list_catalogs": [
    "посмотрю список каталогов инструмента",
    "Проверяю список каталогов инструмента",
    "Проверен список каталогов инструмента",
  ],
  "tool_catalog.list_entries": [
    "посмотрю позиции каталога поставщика",
    "Проверяю позиции каталога поставщика",
    "Проверены позиции каталога поставщика",
  ],
  "tool_catalog.discover_catalogs": [
    "поищу каталоги поставщика в интернете",
    "Ищу каталоги поставщика",
    "Найдены каталоги поставщика",
  ],
  "tool_catalog.attach_web_catalog": [
    "подключу веб-каталог поставщика",
    "Подключаю веб-каталог поставщика",
    "Подключён веб-каталог поставщика",
  ],
  "tool_catalog.crawl_site": [
    "просканирую сайт поставщика",
    "Сканирую сайт поставщика",
    "Просканирован сайт поставщика",
  ],
  "tool_catalog.ingest_web_source": [
    "загружу каталог с сайта поставщика",
    "Загружаю каталог с сайта поставщика",
    "Загружен каталог с сайта поставщика",
  ],
  "tool_catalog.ingest_status": [
    "проверю статус загрузки каталога",
    "Проверяю статус загрузки каталога",
    "Проверен статус загрузки каталога",
  ],

  // computer_use
  "computer_use.browser_fetch": [
    "открою страницу в браузере",
    "Открываю страницу в браузере",
    "Прочитана страница в браузере",
  ],
  "computer_use.web_discover": [
    "поищу страницы на сайте",
    "Ищу страницы на сайте",
    "Найдены страницы на сайте",
  ],
  "computer_use.desktop_start": [
    "открою браузерную сессию",
    "Открываю браузерную сессию",
    "Открыта браузерная сессия",
  ],
  "computer_use.desktop_observe": [
    "осмотрю содержимое страницы",
    "Осматриваю содержимое страницы",
    "Проверено содержимое страницы",
  ],
  "computer_use.desktop_read": [
    "прочитаю текст страницы",
    "Читаю текст страницы",
    "Прочитан текст страницы",
  ],
  "computer_use.desktop_navigate": [
    "перейду на страницу в браузере",
    "Перехожу на страницу",
    "Открыта страница",
  ],
  "computer_use.desktop_open": [
    "перейду по элементу на странице",
    "Открываю элемент на странице",
    "Открыт элемент на странице",
  ],
  "computer_use.desktop_search": [
    "введу запрос в поиск на сайте",
    "Ищу на сайте",
    "Выполнен поиск на сайте",
  ],
  "computer_use.desktop_click": [
    "нажму кнопку на странице",
    "Нажимаю элемент на странице",
    "Выполнено нажатие на странице",
  ],
  "computer_use.desktop_type": [
    "заполню поле на странице",
    "Заполняю поле на странице",
    "Заполнено поле на странице",
  ],
  "computer_use.desktop_handoff": [
    "передам управление браузером вам",
    "Передаю управление браузером",
    "Управление браузером передано вам",
  ],
  "computer_use.desktop_snapshot": [
    "сделаю снимок экрана страницы",
    "Делаю снимок страницы",
    "Сделан снимок страницы",
  ],
  "computer_use.desktop_scroll": [
    "прокручу страницу",
    "Прокручиваю страницу",
    "Прокручена страница",
  ],
  "computer_use.desktop_close": [
    "закрою браузерную сессию",
    "Закрываю браузерную сессию",
    "Закрыта браузерная сессия",
  ],

  // workbench / workspace / sheets
  "workbench.run_python": [
    "выполню инженерный расчёт",
    "Выполняю инженерный расчёт",
    "Выполнен инженерный расчёт",
  ],
  "workbench.create_file": [
    "создам файл для скачивания",
    "Создаю файл",
    "Создан файл",
  ],
  "workspace.spec_table": [
    "соберу таблицу на рабочем столе",
    "Собираю таблицу на рабочем столе",
    "Таблица опубликована на рабочем столе",
  ],
  "workspace.spec_table_patch": [
    "обновлю таблицу на рабочем столе",
    "Обновляю таблицу на рабочем столе",
    "Обновлена таблица на рабочем столе",
  ],
  "workspace.spec_table_cell_edit": [
    "изменю ячейку таблицы на рабочем столе",
    "Изменяю ячейку таблицы",
    "Изменена ячейка таблицы",
  ],
  "workspace.sql_table": [
    "соберу выборку из базы на рабочем столе",
    "Выполняю выборку данных для таблицы",
    "Таблица опубликована на рабочем столе",
  ],
  "workspace.general": [
    "опубликую блок на рабочем столе",
    "Публикую блок на рабочем столе",
    "Опубликовано на рабочем столе",
  ],
  "sheets.create": [
    "создам электронную таблицу",
    "Создаю таблицу",
    "Создана таблица",
  ],
  "sheets.patch_cells": [
    "обновлю ячейки таблицы",
    "Обновляю ячейки таблицы",
    "Обновлены ячейки таблицы",
  ],
  "sheets.add_row": [
    "добавлю строку в таблицу",
    "Добавляю строку в таблицу",
    "Добавлена строка в таблицу",
  ],
  "sheets.add_column": [
    "добавлю столбец в таблицу",
    "Добавляю столбец в таблицу",
    "Добавлен столбец в таблицу",
  ],
  "sheets.set_formula": [
    "задам формулу в таблице",
    "Задаю формулу в таблице",
    "Задана формула в таблице",
  ],

  // procedures / clarify / vault / cad_review / image_studio / other
  "procedures.read": [
    "сверюсь с регламентом",
    "Читаю регламент",
    "Изучен регламент",
  ],
  "procedures.propose": [
    "предложу обновление регламента",
    "Готовлю предложение по регламенту",
    "Подготовлено предложение по регламенту",
  ],
  "clarify.ask": [
    "уточню детали у вас",
    "Готовлю уточняющий вопрос",
    "Задан уточняющий вопрос",
  ],
  "vault.": [
    "прочитаю дополнительные записи из хранилища",
    "Читаю данные из хранилища",
    "Прочитаны данные из хранилища",
  ],
  "cad_review.full_check": [
    "проведу полную проверку чертежа",
    "Проверяю чертёж (CAD-контроль)",
    "Проведена проверка чертежа",
  ],
  "cad_review.get_ir": [
    "прочитаю структуру чертежа",
    "Читаю геометрию и параметры чертежа",
    "Прочитана структура чертежа",
  ],
  "cad_editor.get_model_graph": [
    "прочитаю дерево построения 3D-модели",
    "Читаю дерево построения 3D-модели",
    "Прочитано дерево построения 3D-модели",
  ],
  "cad_editor.get_design_history": [
    "проверю историю ревизий модели",
    "Читаю историю ревизий 3D-модели",
    "Получена история ревизий 3D-модели",
  ],
  "cad_editor.add_feature": [
    "добавлю элемент в 3D-модель",
    "Добавляю операцию в 3D-модель",
    "Добавлена операция в 3D-модель",
  ],
  "cad_editor.update_feature": [
    "изменю параметры 3D-операции",
    "Обновляю параметры 3D-операции",
    "Обновлены параметры 3D-операции",
  ],
  "cad_editor.delete_feature": [
    "удалю операцию из 3D-модели",
    "Удаляю операцию из 3D-модели",
    "Удалена операция из 3D-модели",
  ],
  "cad_editor.pattern_feature": [
    "создам массив из 3D-операции",
    "Создаю массив операций в 3D-модели",
    "Создан массив операций в 3D-модели",
  ],
  "cad_editor.correct_assertions": [
    "уточню параметры модели по чертежу",
    "Сохраняю уточнения параметров модели",
    "Сохранены уточнения параметров модели",
  ],
  "cad_editor.restore_revision": [
    "откачу 3D-модель к выбранной ревизии",
    "Восстанавливаю ревизию 3D-модели",
    "Восстановлена ревизия 3D-модели",
  ],
  "cad_editor.rebuild": [
    "пересоберу 3D-модель и чертёж",
    "Пересобираю 3D-модель",
    "Запущена пересборка 3D-модели",
  ],
  "cad_editor.create_blank_part": [
    "создам новую 3D-деталь",
    "Создаю новую 3D-заготовку",
    "Создана новая 3D-деталь",
  ],
  "cad_editor.create_blank_sheet": [
    "создам новый 2D-лист чертежа",
    "Создаю новый 2D-лист ЕСКД",
    "Создан новый 2D-лист",
  ],
  "cad_editor.get_ir": [
    "прочитаю 2D-чертёж",
    "Читаю примитивы 2D-чертежа",
    "Прочитан 2D-чертёж",
  ],
  "cad_editor.patch_ir": [
    "отредактирую 2D-чертёж",
    "Применяю правки к 2D-чертежу",
    "Отредактирован 2D-чертёж",
  ],
  "cad_editor.revert_ir": [
    "откачу 2D-чертёж к предыдущей ревизии",
    "Откатываю ревизию 2D-чертежа",
    "Откачена ревизия 2D-чертежа",
  ],
  "cad_editor.solve_constraints": [
    "согласую геометрические ограничения эскиза",
    "Решаю ограничения 2D-чертежа",
    "Ограничения 2D-чертежа согласованы",
  ],
  "cad_editor.build_3d_from_ir": [
    "построю 3D-модель из векторного чертежа",
    "Строю 3D-модель из векторного чертежа",
    "Запущено построение 3D-модели из векторного чертежа",
  ],
  "cad_editor.evaluate_constraints": [
    "проверю ограничения 2D-чертежа",
    "Проверяю ограничения 2D-чертежа",
    "Проверены ограничения 2D-чертежа",
  ],
  "cad_editor.get_task_status": [
    "проверю статус пересборки модели",
    "Проверяю статус задачи пересборки",
    "Получен статус задачи пересборки",
  ],
  "image_studio.techdraw": [
    "подготовлю технический чертёж",
    "Готовлю технический чертёж",
    "Подготовлен технический чертёж",
  ],
  "image_studio.generate": [
    "сгенерирую изображение в студии",
    "Генерирую изображение в студии",
    "Сгенерировано изображение",
  ],
  "warehouse.list_inventory": [
    "проверю остатки на складе",
    "Проверяю остатки на складе",
    "Проверены остатки на складе",
  ],
  "warehouse.low_stock": [
    "проверю дефицитные позиции на складе",
    "Проверяю дефицит на складе",
    "Проверен дефицит на складе",
  ],
  "warehouse.issue_stock": [
    "выдам позиции со склада",
    "Оформляю выдачу со склада",
    "Оформлена выдача со склада",
  ],
  "procurement.send_rfq": [
    "разошлю запрос коммерческих предложений",
    "Рассылаю запрос КП поставщикам",
    "Разослан запрос КП поставщикам",
  ],
  "procurement.create_request": [
    "создам заявку на закупку",
    "Создаю заявку на закупку",
    "Создана заявка на закупку",
  ],
  "payments.overdue": [
    "проверю просроченные платежи",
    "Проверяю просроченные платежи",
    "Проверены просроченные платежи",
  ],
  "payments.upcoming": [
    "проверю предстоящие платежи",
    "Проверяю предстоящие платежи",
    "Проверены предстоящие платежи",
  ],
  "agent_control.task_propose": [
    "предложу фоновую задачу",
    "Предлагаю задачу",
    "Предложена задача",
  ],
  "agent_control.task_create": [
    "создам задачу",
    "Создаю задачу",
    "Создана задача",
  ],
  "engineering.material_list": [
    "проверю справочник материалов",
    "Проверяю справочник материалов",
    "Проверен справочник материалов",
  ],
  "engineering.assembly_validate": [
    "проверю сборку",
    "Проверяю сборку",
    "Проверена сборка",
  ],
  "engineering.analysis_case_run": [
    "запущу инженерный расчёт",
    "Запускаю инженерный расчёт",
    "Выполнен инженерный расчёт",
  ],
  "email.fetch_new": [
    "проверю новую почту",
    "Проверяю новую почту",
    "Проверена новая почта",
  ],
  "email.list_threads": [
    "посмотрю переписки в почте",
    "Проверяю переписки в почте",
    "Проверены переписки в почте",
  ],
  "email.get_thread": [
    "открою переписку в почте",
    "Открываю переписку в почте",
    "Открыта переписка в почте",
  ],
  "email.recognize_attachment": [
    "распознаю вложение из письма",
    "Распознаю вложение письма",
    "Распознано вложение письма",
  ],
  "invoices.compare_prices": [
    "сравню цены по счетам",
    "Сравниваю цены по счетам",
    "Сравнены цены по счетам",
  ],
  "invoices.catalog_price_check": [
    "сверю цены счёта с каталогом",
    "Сверяю цены счёта с каталогом",
    "Сверены цены счёта с каталогом",
  ],
  "suppliers.price_history": [
    "проверю историю цен поставщика",
    "Проверяю историю цен поставщика",
    "Проверена история цен поставщика",
  ],
  "suppliers.trust_score": [
    "проверю надёжность поставщика",
    "Проверяю надёжность поставщика",
    "Проверена надёжность поставщика",
  ],
  "suppliers.check_requisites": [
    "проверю реквизиты поставщика",
    "Проверяю реквизиты поставщика",
    "Проверены реквизиты поставщика",
  ],
};

const ACTION_PHRASES: Record<string, PhraseTuple> = {
  list: ["посмотрю список", "Проверяю список", "Проверен список"],
  search: ["поищу", "Ищу", "Выполнен поиск"],
  query: ["поищу", "Ищу", "Выполнен поиск"],
  get: ["открою", "Открываю", "Открыто"],
  read: ["прочитаю", "Читаю", "Прочитано"],
  draft: ["подготовлю черновик", "Готовлю черновик", "Подготовлен черновик"],
  compose: ["составлю письмо", "Составляю письмо", "Составлено письмо"],
  reply: ["подготовлю ответ", "Готовлю ответ", "Подготовлен ответ"],
  send: ["отправлю письмо", "Отправляю письмо", "Письмо отправлено"],
  risk_check: ["проверю риски", "Проверяю риски", "Проверены риски"],
  approve: ["утвержу", "Утверждаю", "Утверждено"],
  reject: ["отклоню", "Отклоняю", "Отклонено"],
  validate: ["проверю", "Проверяю", "Проверено"],
  extract: ["извлеку данные", "Извлекаю данные", "Извлечены данные"],
  classify: ["определю тип", "Определяю тип", "Определён тип"],
  summarize: ["подготовлю сводку", "Готовлю сводку", "Подготовлена сводка"],
  create: ["создам запись", "Создаю запись", "Создана запись"],
  update: ["обновлю данные", "Обновляю данные", "Обновлены данные"],
  delete: ["удалю", "Удаляю", "Удалено"],
  bulk_delete: ["удалю выбранные записи", "Удаляю выбранные записи", "Удалены выбранные записи"],
  bulk_approve: ["утвержу выбранные записи", "Утверждаю выбранные записи", "Утверждены выбранные записи"],
  bulk_reject: ["отклоню выбранные записи", "Отклоняю выбранные записи", "Отклонены выбранные записи"],
  export_excel: ["выгружу в Excel", "Выгружаю в Excel", "Выгружено в Excel"],
  export_1c: ["выгружу в 1С", "Выгружаю в 1С", "Выгружено в 1С"],
  spec_table: ["соберу таблицу", "Собираю таблицу", "Собрана таблица"],
  mark_paid: ["отмечу оплату", "Отмечаю оплату", "Оплата отмечена"],
  resolve: ["закрою замечание", "Закрываю замечание", "Замечание закрыто"],
  explain: ["подготовлю пояснение", "Готовлю пояснение", "Подготовлено пояснение"],
};

const PREFIX_SUFFIX_FALLBACKS: Array<[string[], PhraseTuple]> = [
  [["list"], ["посмотрю список", "Проверяю список", "Проверен список"]],
  [["search", "find", "lookup", "discover"], ["поищу", "Ищу", "Выполнен поиск"]],
  [["get", "read", "show"], ["открою", "Открываю", "Открыто"]],
  [["create", "add", "new", "generate", "synthesize"], ["создам", "Создаю", "Создано"]],
  [["update", "edit", "patch", "set", "rename"], ["обновлю", "Обновляю", "Обновлено"]],
  [["delete", "remove", "prune"], ["удалю", "Удаляю", "Удалено"]],
  [["approve", "confirm", "accept"], ["утвержу", "Утверждаю", "Утверждено"]],
  [["reject", "cancel"], ["отклоню", "Отклоняю", "Отклонено"]],
  [["validate", "check", "verify"], ["проверю", "Проверяю", "Проверено"]],
  [["export"], ["выгружу", "Выгружаю", "Выгружено"]],
  [["calc", "calculate", "estimate"], ["рассчитаю", "Рассчитываю", "Рассчитано"]],
  [["run", "execute"], ["запущу", "Запускаю", "Выполнено"]],
];

export function pluralRu(n: number, one: string, few: string, many: string): string {
  const abs = Math.abs(n) % 100;
  if (abs >= 11 && abs <= 19) return many;
  const last = abs % 10;
  if (last === 1) return one;
  if (last >= 2 && last <= 4) return few;
  return many;
}

function asRecord(val: unknown): Record<string, unknown> | null {
  return val && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

function isUuidOrHash(val: string): boolean {
  const s = val.trim();
  return UUID_RE.test(s) || HEX_HASH_RE.test(s);
}

function cleanSnippet(val: unknown, maxLen = 48): string | null {
  if (typeof val !== "string") return null;
  const s = val.replace(/\s+/g, " ").trim().replace(/^[«»"'`]+|[«»"'`]+$/g, "");
  if (!s || isUuidOrHash(s)) return null;
  if (s.length > maxLen) {
    return `${s.slice(0, maxLen - 1).trimEnd()}…`;
  }
  return s;
}

function extractNested(args: Record<string, unknown>, keys: string[]): unknown {
  const containers = [args, asRecord(args.body), asRecord(args.data), asRecord(args.params)];
  for (const container of containers) {
    if (!container) continue;
    for (const key of keys) {
      const val = container[key];
      if (val !== undefined && val !== null && val !== "") {
        return val;
      }
    }
  }
  return undefined;
}

function formatSeqNo(raw: unknown): string | null {
  if (typeof raw === "boolean" || raw === null || raw === undefined) return null;
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    const n = Math.trunc(raw);
    return n < 1000 ? String(n).padStart(3, "0") : String(n);
  }
  if (typeof raw === "string") {
    const s = raw.trim();
    if (!s || isUuidOrHash(s)) return null;
    if (/^\d+$/.test(s)) {
      const n = Number.parseInt(s, 10);
      return n > 0 && n < 1000 ? String(n).padStart(3, "0") : s;
    }
    return s.slice(0, 12);
  }
  return null;
}

function extractDomain(raw: unknown): string | null {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw.trim().includes("://") ? raw.trim() : `https://${raw.trim()}`);
    const host = parsed.hostname.replace(/^www\./, "").trim();
    return host.includes(".") ? host.slice(0, 40) : null;
  } catch {
    return null;
  }
}

export interface ResolvedToolAction {
  capability: string;
  action: string;
  effectiveArgs: Record<string, unknown>;
  technicalCode: string;
}

export function resolveToolAndAction(
  tool?: string,
  args?: Record<string, unknown>,
): ResolvedToolAction {
  const rawArgs = asRecord(args) ?? {};
  let normalized = (tool ?? "").replace(/__/g, ".").trim();
  let effectiveArgs = rawArgs;

  if (
    normalized === "tools" &&
    rawArgs.action === "call" &&
    typeof rawArgs.capability === "string" &&
    rawArgs.capability.trim()
  ) {
    normalized = rawArgs.capability.replace(/__/g, ".").trim();
    effectiveArgs = asRecord(rawArgs.arguments) ?? {};
  }

  const dotIdx = normalized.indexOf(".");
  const rawCap = (dotIdx === -1 ? normalized : normalized.slice(0, dotIdx)).trim();
  const implicitAction = dotIdx === -1 ? "" : normalized.slice(dotIdx + 1).trim();
  const capability = CAPABILITY_ALIASES[rawCap] ?? rawCap;
  const explicitAction =
    typeof effectiveArgs.action === "string" ? effectiveArgs.action.trim() : "";
  const action = explicitAction || implicitAction;
  const technicalCode = action ? `${capability}.${action}` : capability || "tool";

  return { capability, action, effectiveArgs, technicalCode };
}

export function formatCapabilityBadge(tool: string): string {
  const { capability } = resolveToolAndAction(tool);
  return CAPABILITY_BADGES[capability] ?? (capability ? "Инструмент" : "Действие");
}

export interface ToolResultStatus {
  isError: boolean;
  isWaiting: boolean;
  isUnknown: boolean;
  data: Record<string, unknown> | null;
}

export function isToolResultError(result: unknown): ToolResultStatus {
  const rec = asRecord(result);
  if (!rec) {
    return { isError: false, isWaiting: false, isUnknown: false, data: null };
  }
  const statusRaw = typeof rec.status === "string" ? rec.status.trim().toLowerCase() : "";
  if (statusRaw === "waiting_approval") {
    return { isError: false, isWaiting: true, isUnknown: false, data: null };
  }
  if (statusRaw === "outcome_unknown") {
    return { isError: false, isWaiting: false, isUnknown: true, data: null };
  }
  if (
    statusRaw === "error" ||
    statusRaw === "failed" ||
    Boolean(rec.error_code) ||
    Boolean(rec.error)
  ) {
    return { isError: true, isWaiting: false, isUnknown: false, data: null };
  }
  const innerData = asRecord(rec.data);
  return { isError: false, isWaiting: false, isUnknown: false, data: innerData ?? rec };
}

function formatOperationLabel(
  args: Record<string, unknown>,
  resultData: Record<string, unknown> | null,
): string | null {
  const seq =
    formatSeqNo(extractNested(args, ["sequence_no", "op_number", "operation_number", "number"])) ??
    (resultData
      ? formatSeqNo(extractNested(resultData, ["sequence_no", "op_number", "operation_number"]))
      : null);

  const opName =
    cleanSnippet(extractNested(args, ["name", "operation_name", "title"]), 40) ??
    (resultData
      ? cleanSnippet(extractNested(resultData, ["name", "operation_name", "title"]), 40)
      : null);

  const rawType =
    extractNested(args, ["operation_type", "type"]) ??
    (resultData ? extractNested(resultData, ["operation_type", "type"]) : undefined);
  const mappedType =
    typeof rawType === "string"
      ? OPERATION_TYPE_GENITIVE[rawType.trim().toLowerCase()] ?? null
      : null;

  if (seq && opName) return `${seq} «${opName}»`;
  if (opName) return `«${opName}»`;
  if (seq && mappedType) return `${seq} (${mappedType})`;
  if (mappedType) return mappedType;
  if (seq) return `№ ${seq}`;
  return null;
}

export function extractToolItemHint(
  tool?: string,
  args?: Record<string, unknown>,
  resultData?: Record<string, unknown> | null,
): string | null {
  const { capability, action, effectiveArgs } = resolveToolAndAction(tool, args);
  const data = resultData ?? null;

  if (capability === "tech" && (action === "operation_add" || action === "operation_update")) {
    return formatOperationLabel(effectiveArgs, data);
  }

  if (
    ["computer_use", "search", "tool_catalog"].includes(capability) &&
    [
      "browser_fetch",
      "desktop_navigate",
      "browse",
      "read_source",
      "crawl_site",
      "attach_web_catalog",
    ].includes(action)
  ) {
    const domain = extractDomain(extractNested(effectiveArgs, ["url", "target_url", "href"]));
    if (domain) return domain;
  }

  if (capability === "procedures") {
    const proc = cleanSnippet(
      extractNested(effectiveArgs, ["name", "slug", "procedure", "title"]),
      40,
    );
    if (proc) return `«${proc}»`;
  }

  if (["search", "tool_catalog", "memory"].includes(capability) || action.includes("search")) {
    const q = cleanSnippet(
      extractNested(effectiveArgs, [
        "query",
        "q",
        "question",
        "topic",
        "text",
        "search",
        "keyword",
      ]),
      44,
    );
    if (q) return `«${q}»`;
  }

  if (capability === "mcp" && action) {
    return `«${action}»`;
  }

  const target =
    cleanSnippet(
      extractNested(effectiveArgs, [
        "part_name",
        "drawing_number",
        "title",
        "name",
        "file_name",
        "filename",
        "subject",
        "sheet_name",
      ]),
      42,
    ) ??
    (data
      ? cleanSnippet(
          extractNested(data, ["part_name", "title", "name", "file_name", "filename"]),
          42,
        )
      : null);

  return target ? `«${target}»` : null;
}

function resolveBasePhrases(capability: string, action: string): PhraseTuple {
  const exact = EXACT_PHRASES[`${capability}.${action}`];
  if (exact) return exact;

  if (capability === "mcp") {
    return action
      ? [
          `вызову внешний инструмент «${action}»`,
          `Вызываю внешний инструмент «${action}»`,
          `Выполнен внешний инструмент «${action}»`,
        ]
      : [
          "вызову внешний инструмент",
          "Вызываю внешний инструмент",
          "Выполнен внешний инструмент",
        ];
  }

  const noun = CAPABILITY_NOUNS[capability];
  const badge = CAPABILITY_BADGES[capability];

  if (action && ACTION_PHRASES[action]) {
    const [intent, active, done] = ACTION_PHRASES[action];
    if (noun) return [`${intent} ${noun}`, `${active} ${noun}`, `${done} ${noun}`];
    return [intent, active, done];
  }

  if (action) {
    const tokens = new Set(action.toLowerCase().split(/[._-]+/));
    for (const [keywords, [intent, active, done]] of PREFIX_SUFFIX_FALLBACKS) {
      if (keywords.some((k) => tokens.has(k))) {
        if (noun) return [`${intent} ${noun}`, `${active} ${noun}`, `${done} ${noun}`];
        return [intent, active, done];
      }
    }
  }

  if (badge) {
    return [
      `выполню действие в разделе «${badge}»`,
      `Работаю с разделом «${badge}»`,
      `Выполнено действие в разделе «${badge}»`,
    ];
  }

  return ["выполню действие", "Выполняю действие", "Действие выполнено"];
}

function attachDetail(
  base: string,
  capability: string,
  action: string,
  hint: string | null,
  form: "intent" | "active" | "done",
): string {
  if (!hint) return base;

  if (capability === "tech" && action === "operation_add") {
    if (form === "intent") return `добавлю операцию ${hint}`;
    if (form === "active") return `Добавляю операцию ${hint}`;
    return `Добавлена операция ${hint}`;
  }
  if (capability === "tech" && action === "operation_update") {
    if (form === "intent") return `обновлю операцию ${hint}`;
    if (form === "active") return `Обновляю операцию ${hint}`;
    return `Обновлена операция ${hint}`;
  }
  if (["search", "tool_catalog", "memory"].includes(capability) || action.includes("search")) {
    return `${base}: ${hint}`;
  }
  if (capability === "computer_use" && !hint.startsWith("«")) {
    return `${base} (${hint})`;
  }
  if (capability === "mcp" && base.includes(hint)) {
    return base;
  }
  return `${base} ${hint}`;
}

export function formatToolMessageLabel(
  tool?: string,
  args?: Record<string, unknown>,
  status?: string,
  result?: unknown,
): string {
  const { capability, action } = resolveToolAndAction(tool, args);
  const [intent, active, done] = resolveBasePhrases(capability, action);

  if (status === "calling") {
    const hint = extractToolItemHint(tool, args, null);
    return attachDetail(active, capability, action, hint, "active");
  }

  const resStatus = isToolResultError(result);
  const hint = extractToolItemHint(tool, args, resStatus.data);
  const doneLabel = attachDetail(done, capability, action, hint, "done");

  if (resStatus.isWaiting) {
    return `Ожидает подтверждения: ${doneLabel.charAt(0).toLowerCase()}${doneLabel.slice(1)}`;
  }
  if (resStatus.isUnknown) {
    return `Требуется сверка: ${doneLabel.charAt(0).toLowerCase()}${doneLabel.slice(1)}`;
  }
  if (resStatus.isError) {
    const intentLabel = attachDetail(intent, capability, action, hint, "intent");
    return `Не удалось выполнить: ${intentLabel}`;
  }

  return doneLabel;
}

function formatExamples(hints: Array<string | null>, maxExamples = 3): string {
  const unique: string[] = [];
  const seen = new Set<string>();
  for (const h of hints) {
    if (h && !seen.has(h)) {
      seen.add(h);
      unique.push(h);
    }
  }
  if (unique.length === 0) return "";
  const shown = unique.slice(0, maxExamples);
  const remaining = unique.length - shown.length;
  return remaining > 0
    ? ` (${shown.join(", ")} и ещё ${remaining})`
    : ` (${shown.join(", ")})`;
}

export function formatToolBatchSummary(
  items: Array<{
    tool?: string;
    args?: Record<string, unknown>;
    status?: string;
    result?: unknown;
  }>,
): string {
  if (items.length === 0) return "";
  const first = items[0];
  const { capability, action } = resolveToolAndAction(first.tool, first.args);
  const n = items.length;
  const doneCount = items.filter((it) => it.status !== "calling").length;
  const anyCalling = doneCount < n;
  const hints = items.map((it) => {
    const resStatus = it.status === "calling" ? null : isToolResultError(it.result).data;
    return extractToolItemHint(it.tool, it.args, resStatus);
  });
  const examples = formatExamples(hints, 2);

  if (anyCalling) {
    const progress = `выполнено ${doneCount} из ${n}`;
    if (capability === "tech" && action === "operation_add") {
      return `Добавляю операции в техпроцесс (${progress})`;
    }
    if (capability === "tech" && action === "operation_update") {
      return `Обновляю операции техпроцесса (${progress})`;
    }
    if (capability === "search") {
      return `Ищу информацию (${progress})`;
    }
    if (capability === "tool_catalog") {
      return `Подбираю инструмент в каталогах (${progress})`;
    }
    const [, active] = resolveBasePhrases(capability, action);
    return `${active} (${progress})`;
  }

  if (capability === "tech" && action === "operation_add") {
    return `Добавлено ${n} ${pluralRu(n, "операция", "операции", "операций")} в техпроцесс${examples}`;
  }
  if (capability === "tech" && action === "operation_update") {
    return `Обновлено ${n} ${pluralRu(n, "операция", "операции", "операций")} техпроцесса${examples}`;
  }
  if (capability === "tech" && action === "calculate_cutting_params") {
    return `Рассчитаны режимы резания для ${n} ${pluralRu(n, "операции", "операций", "операций")}${examples}`;
  }
  if (capability === "search") {
    return `Выполнен поиск по ${n} ${pluralRu(n, "запросу", "запросам", "запросам")}${examples}`;
  }
  if (capability === "tool_catalog") {
    return `Выполнен подбор в каталогах (${n} ${pluralRu(n, "запрос", "запроса", "запросов")})${examples}`;
  }
  if (capability === "sheets" && ["patch_cells", "add_row", "set_formula", "add_column"].includes(action)) {
    return `Обновлена таблица (${n} ${pluralRu(n, "шаг", "шага", "шагов")})${examples}`;
  }
  if (capability === "documents") {
    return `Обработано ${n} ${pluralRu(n, "документ", "документа", "документов")}${examples}`;
  }

  const [, , done] = resolveBasePhrases(capability, action);
  return `${done} (${n} ${pluralRu(n, "шаг", "шага", "шагов")})${examples}`;
}

function humanizeLegacyPlanStepText(text: string): string {
  const trimmed = text.trim();
  const match = LEGACY_PLAN_CODE_RE.exec(trimmed);
  if (!match) return trimmed;
  const [, rawCap, rawAct] = match;
  const capability = CAPABILITY_ALIASES[rawCap.toLowerCase()] ?? rawCap.toLowerCase();
  const action =
    rawAct.toLowerCase() === rawCap.toLowerCase() || rawAct.toLowerCase() === capability
      ? ""
      : rawAct.trim();
  const [intent] = resolveBasePhrases(capability, action);
  return intent;
}

export function normalizeAndCompactPlanSteps(
  steps: Array<{ text?: string; irreversible?: boolean; tool?: string }>,
): Array<{ text: string; irreversible: boolean }> {
  const normalized = steps
    .map((st) => ({
      text: humanizeLegacyPlanStepText(String(st.text ?? "")),
      irreversible: Boolean(st.irreversible),
    }))
    .filter((st) => st.text.length > 0);

  const compacted: Array<{ text: string; irreversible: boolean }> = [];
  let idx = 0;
  while (idx < normalized.length) {
    const cur = normalized[idx];
    let end = idx + 1;
    while (
      end < normalized.length &&
      normalized[end].text === cur.text &&
      normalized[end].irreversible === cur.irreversible
    ) {
      end += 1;
    }
    const count = end - idx;
    if (count === 1) {
      compacted.push(cur);
    } else if (cur.text === "добавлю операцию в техпроцесс") {
      compacted.push({
        text: `добавлю ${count} ${pluralRu(count, "операцию", "операции", "операций")} в техпроцесс`,
        irreversible: cur.irreversible,
      });
    } else {
      compacted.push({
        text: `${cur.text} (${count} ${pluralRu(count, "шаг", "шага", "шагов")})`,
        irreversible: cur.irreversible,
      });
    }
    idx = end;
  }

  return compacted;
}
