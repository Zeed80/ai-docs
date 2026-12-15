# Memory Index

## Агент: план цифрового сотрудника (ОТЛОЖЕН, 2026-10-06) — AGENT_EMPLOYEE_DELIVERY_ROADMAP.md
- [ТОЧКА ВОЗВРАТА: план сотрудника (обновлено 2026-10-16)](project_agent_employee_plan_checkpoint_2026_10_06.md) — E52 №4 90,5%, 100/120, files 84,5%, атаки 2 без эффекта; решение о выпуске за владельцем; E43 отменён; mailcow удалён 2026-10-16; T7–T9 сделаны; ВЫПУЩЕН 2026-10-16

## Оцифровка: переделка «от видов листа» (ACTIVE, 2026-09-26) — CAD_DIGITIZATION_AUDIT.md
- [CAD API аудит + нативный движок cad_native / cad-freecad-runner (2026-12-15)](project_cad_native_freecad_runner_2026_12_15.md) — cad_api 13/13 cov 65.6%; cad_native 13/13 cov 69.5%, лучше на корпусах; brep_ref в MinIO, не инлайн; runsc работает; план доработок — docs/audit-2026-12/10-cad-native-next-steps.md
- [Профиль py-spy оцифровки: Rust не нужен (2026-10-23)](project_digitization_profile_before_rust.md) — 64 % модель, 17 % увеличение, 19 % CPU; _circles векторизован 454→281 с; чтения 20 листов на томе
- [FLUX 3 Klein: очистка да, слои нет, текст портит (2026-10-23)](project_flux3_klein_drawing_prep_2026_10_23.md) — views 24→26/61 на геометрии Klein; тихий сдвиг до 8 px; только гибрид со сторожем
- [Провалы views на 20 листах: разброс чтений, 24→27/61 (2026-10-23)](project_views_failures_breakdown_2026_10_23.md) — 35→24 дали чтения, не код; остаток по причинам; гейт IoU потерян
- [Метод views параллельно spec; корпус real-web; живой гейт](project_digitization_redesign_views_2026_09_26.md) — на реальных листах spec собирал 3/165; частные правила не наращивать
- [Views: выдавливание, надписи на теле, номиналы (2026-09-27)](project_digitization_redesign_views_2026_09_27b.md) — эталон 8/1/0; толщины по гистограмме листа; Хаф с мягким порогом = минуты
- [Views: IoU со STEP по классам; виды ядра зеркальные (2026-09-28)](project_views_prismatic_iou_2026_09_28.md) — корпуса 0,984, многоосевые 0,992, простые 0,990 (2026-09-29); надписи элементов вне цепочки ступеней; сторожа z4-r4/p018/part_02
- [Лист продукта в истинной ориентации, храповик v11 (2026-09-29)](project_true_orientation_h1_2026_09_29.md) — всё «подобранное пробой ядра» зависит от ориентации: сварные ложились основанием вверх
- [IoU в FreeCAD: микросдвиг ломает булево пересечение (2026-10-03)](feedback_iou_occ_microshift.md) — shaft-2 0,971 при честных 0,993; «ухудшение» проверять срезами

## Оцифровка: гипотеза → проверка (ACTIVE, 2026-09-10) — план: /root/.claude/plans/temporal-napping-mango.md
- [Утверждённый план «гипотеза модели → точечная проверка» для всех типов (2026-09-10)](project_verify_roadmap_2026_09_10.md) — 2 дорожки (проверка + выразимость), 17 экспериментов, эталон генерируем сами, строго локально
- [Проверка по листу сначала подтверждает гипотезу модели (2026-09-18)](feedback_verify_confirms_reading_first.md) — замер «по надписям» принял 44×44×27 при верно прочитанных 80×80: нужных надписей ридер не выписал
- [У3: лыски/радиальные отверстия по сечениям вала (2026-09-25)](project_u3_section_outline_2026_09_25.md) — мелкие сечения ищутся при известном радиусе; Ø по стенкам канала, хорда изнутри; грубее 250 dpi — через SeedVR2
- [Грубее 250 dpi — только через увеличение SeedVR2 (2026-09-25)](feedback_coarse_sheets_through_upscale.md) — лестницу мерить продуктовым путём; напрямую по грубому растру прятались 3 дефекта
- [E29: нормализация толщины линий измерена и НЕ внедряется (2026-09-25)](project_stroke_normalization_e29_2026_09_25.md) — расплывание прибавляет толщину, слитое не разводится; полезна адаптивная граница основная/тонкая
- [E30: генеративная перерисовка (Qwen-Image 2.1) — геометрия хуже исходника; очистка Студии на 2511 сломана (2026-09-25)](project_generative_redraw_e30_2026_09_25.md) — Qwen выбрасывает грани; FLUX.2 dev точнее, слипшееся разводит в 2 из 4, дрейф ±3,5 px — только точечная гипотеза
- [У6: ридер читает лыски/радиальные отверстия по сечениям (2026-09-26)](project_u6_reader_sections_2026_09_26.md) — 6 живых дефектов; проверять сквозь read_spec_best_effort, не прямым вызовом
- [Храповик держит «не хуже базы», а не качество (2026-09-26)](feedback_ratchet_hides_absolute_quality.md) — паз v10 был 15/31 при зелёном гейте; метрика находок не сравнивала «сквозное» (11/42 неверно)
- [Трассировку отдельно НЕ развиваем](feedback_no_standalone_tracing.md)
- [Правка листа → перепроверка на СВЕЖЕМ корпусе (2026-09-19)](feedback_sheet_change_reverify_fresh_corpus.md) — разрез под планом тихо сломал проверку граней, гейт на старом корпусе был зелёным
- [Отверстия пластины по листу, plate-1 собран целиком (2026-09-25)](project_plate_holes_sheet_chain_2026_09_25.md) — координаты первыми, «гл.» из надписи целиком, path вердиктов общий
- [Строительные и схемы на реальных листах (2026-09-25)](project_construction_walls_measured_2026_09_25.md) — стены/проёмы замером; масштаб — большинство от всех попыток; system_reader: 0 связей из-за «среды с параметром»
- [Листовые/сварные/сборки/строительные в /cad живьём (2026-09-18)](project_x3_x5_live_2026_09_18.md) — сверка тела, номер тела в графе, null-толщина стены, рендер DXF 500 px — всё нашлось только на стенде; отметки E10 27/29 — постоянные детектора масштабировать под размер растра

## Слияние веток / целостность ветки
- [Все ветки слиты в main; f9b1e7dd вырезал работающий код (2026-09-23)](project_branch_merge_f9b1e7dd_gutting_2026_09_23.md) — «ужесточение» оставило заглушки `return False` в recipes/skill_evolver/acting и убрало 219 строк быстрых путей оркестратора и вызов группировки spec-таблиц; ищется AST-обходом и поиском невызываемых методов
- [Падения ветки сверять с базовой линией main, а не считать](feedback_compare_branch_failures_against_main_baseline.md) — «55 failed» ничего не значит: 20 падают всегда; разность наборов дала 27 настоящих регрессий

## Инфра / модели
- [Сессия обрывалась каждый час → продление refresh-токеном (2026-10-06)](project_session_refresh_2026_10_06.md) — offline_access, /api/auth/refresh, SessionKeeper; перед apply_blueprint сверять секрет
- [Вкладка «Назначение» 165 с: проба уровней в GET (2026-10-06)](project_assignment_tab_slow_probe_2026_10_06.md) — отказ шаблона «Unexpected reasoning effort» считался сбоем и не кэшировался
- [Strata: GPU Ollama⇄Strata, IQ3_S установлен (2026-10-06)](project_strata_provider_2026_10_06.md) — 125B MoE на 3090+59 ГБ в low-RAM; замок gpu_runtime; слот ocr_large не сохранялся в БД
- [Strata: жизненный цикл; с 2026-10-20 — 0.2.1 из ghcr, strata launch (2026-10-17)](project_strata_lifecycle_2026_10_17.md) — готовый образ вместо сборки; права тома только install/Strata-data; нет curl; INSTALL_ONLY/запас ОЗУ вживую не проверены
- [TypeSafe/Jev проверен и НЕ внедряется (2026-09-20)](project_typesafe_experiments_2026_09_20.md) — решение владельца; дефекты самих эвристик остались: 5 молча неверных правок таблицы из 30, поправки ловятся в 35% случаев
- [Ollama 0.32.9 + muse-glimmer:30b НЕ принята для cad_spec_read (2026-08-11)](project_muse_glimmer_evaluation_2026_08_11.md) — реальная модель чтения чертежей qwen3-vl:30b-a3b (не qwen3.6); muse-glimmer хуже везде

## Архив по темам (закрытые разделы, по одной ссылке)
- [DXF CAD roadmap, CAD-редактор, EMG, оцифровка 2026-07..08 — 56 заметок](index_cad_roadmap_2026_07_08.md) — план starry-mapping-hippo; Ф0–Ф10 редактора, 5 фаз «100% геометрии», 3D-first, «Цифровое КБ»
- [Студия / LoRA / диффузия / мобиль 2026-06..07 — 18 заметок](index_studio_lora_2026_06_07.md) — ComfyUI, cleanup-LoRA, ControlNet-негатив, Android
- [Агент / RAG / модели и документы / счета 2026-05..06 — 39 заметок](index_agent_docs_2026_05_06.md) — рецепты, spec-таблицы, извлечение счетов, рефакторы агента

## Агент: автономия / exploratory roadmap (ЗАКРЫТ, 2026-08-20) — план: /root/.claude/plans/keen-tinkering-music.md, трекер: AGENT_AUTONOMY_ROADMAP.md
- [Roadmap Ф0-Ф7 все закрыты, commit e57b87f (2026-08-20)](project_agent_autonomy_roadmap.md) — ветка feature/agent-autonomy-phase0-memory-scope-feedback, регрессия побайтово = базовой линии
- [Exploratory-агент должен хотеть выполнить задачу, не сдаваться (2026-08-20)](feedback_exploratory_agent_must_persist_not_concede.md) — «честный blocked» не цель; убрать «gap = success» из промпта, поднять max_replans для exploratory

## Агент: исполнительность и каталоги поставщиков (2026-08-21)
- [Веб-поиск/браузер «как сотрудник»: план W0–W7 ЗАВЕРШЁН, в main af187907 (2026-11-22), 5/5 web-кейсов, 0 failed; обрыв ответа лечится _finish_reason + продолжением; SQLAlchemy<2.1 в constraints](project_web_search_employee_plan_2026_10_28.md) — Chrome в окне + профили + прокси; чтение свободно; deep-research с цитатами [n]; eval-сайты в infra/eval-world/sites; data/ игнорируется git, yaml через add -f
- [Эвристики сняты, набор таблиц 6/10→19/20, 4 дефекта движка, настройки агента терялись (2026-10-16)](project_heuristics_removed_table_set_2026_10_16.md) — OR диапазона, contains, выброшенный фильтр, sum+avg=500; E52 №5 78,2% (40 шагов без остановки), №6 55/84 на 28 кейсах; search без прав видимости
- [Память агента: 0.6B F16; регрессия №9 = system_prompt из старого тест-предложения (2026-10-23)](project_memory_reranker_cpu_2026_10_20.md) — MRR 0,52→0,82; откат 2026-10-23, 881b86af; E52 №10
- [Поиск по картинке в каталогах: сайдкар VL-эмбеддингов (2026-08-23)](project_catalog_visual_search_2026_08_23.md) — Ollama молча игнорирует images в /api/embed; реранкер измерен и выключен (14/25 против 14/25, но 5.5 с против 0.1 с)
- [Назначение модели терялось при рестарте; qwen3.5:9b вместо 27b (2026-08-23)](project_model_assignment_lost_on_restart_2026_08_23.md) — save_task_routing писал только в Redis, а старт восстанавливает ключ из Postgres; у qwen3.5:9b размышление съедало весь бюджет токенов
- [Постраничный конвейер каталогов: картинки, просмотрщик, поиск (2026-08-22)](project_catalog_pages_pipeline_2026_08_22.md) — артикул собран из ячеек, поэтому bbox-сопоставление дало 1/68; 948 миниатюр = 429 от рейт-лимитера; concat_ws не годится в GIN-индекс
- [Web-каталоги: 8 причин, почему «найди и загрузи» не работало (2026-08-22)](project_supplier_catalog_web_discovery_2026_08_22.md) — пустой website при известном хосте; промпт отвергал измерительный инструмент; PDF без ToUnicode; OCR брать равномерно по документу
- [Каталоги: конвейер, архивы, краул; 3 дефекта только с живого стенда (2026-08-21)](project_supplier_catalog_pipeline_2026_08_21.md) — CSV с «;» ронял парсер и терял строки через LLM-фолбэк; «1 200,00» → None; повторная доставка задачи задваивала каталог
- [Каталоги поставщика: discover→attach в фоне→отчёт со ссылками (2026-08-21)](project_agent_supplier_catalog_autonomy_2026_08_21.md) — 4 причины, почему агент «не догадался»: невидимая роль-allowlist'ом capability, недостижимый объект (UUID vs имя), подмена задачи планировщиком, слепой аудит
- [Действие ≠ отчёт; непонятно — уточняй](feedback_agent_action_not_report.md) — закреплено AuditCode.ACTION_NOT_PERFORMED и промптами
- [CPU-узел Ollama для эмбеддингов/реранка + выбор узла в GUI (2026-08-21)](project_ollama_cpu_node_embeddings_2026_08_21.md) — OLLAMA_MAX_LOADED_MODELS=1 подвешивал /api/embed даже при простое GPU; dengcao-сборка эмбеддера не годится (нет capability embedding)
- [Молчаливые потери — самый дорогой класс дефектов](feedback_silent_losses_are_the_expensive_bugs.md) — отброшенный параметр, невидимая capability, задвоенная запись, чужая размерность; защита — тест-контракт на семейство

## Инфра / рабочие приёмы
- [Найденные дефекты — исправлять сразу, дорогие — в план](feedback_fix_found_defects.md) — не спрашивать «исправить?»; правило пользователя 2026-10-07
- [Регрессия прогона — сначала setup_digest и system_prompt боя](feedback_check_live_config_first_on_regression.md) — мир E52 переносит настройку из боя; 2 дня проб искали в коде
- [Регресс векторизации — сначала выгрузить модель Ollama (2026-09-19)](feedback_gpu_contention_vectorizer.md) — 21 ГБ модели чтения → technical-vectorizer 500, прогон молча деградирует
- [Правку графа EMG проверять сборкой ЦЕЛОГО графа (2026-09-16)](feedback_emg_changes_validate_whole_graph.md) — ребро с незарегистрированным extension прошло тест кусков и уронило живой прогон целиком
- [`git stash pop` — только своего и только после успешного push (2026-09-15)](feedback_git_stash_pop_only_own.md) — безусловный pop после упавшей цепочки достал чужой стэш почты (43 файла) с конфликтами; старый код для сравнения — `git show HEAD:…`
- [Мост «геометрия измерением, надписи чтением» построен (2026-09-10)](project_local_dimension_measurement_2026_09_10.md) — замер чернил у рамки VLM вместо Hough; трассировка листа не понадобилась
- [Осевой локализатор: 3 причины отказов, замерены (2026-09-08)](project_axial_localizer_rework_2026_09_08.md) — tesseract не читает листы с цифрой 10 px, подготовка изображения не помогает; зазор «число↔линия» с высотой текста НЕ растёт
- [Проверять на корпусе, а не на одном образце (2026-09-08)](feedback_verify_on_a_corpus_not_one_artifact.md) — свип по 7 чертежам нашёл 4 дефекта, которых 6 прогонов на одном листе не показали; идеально прочитанный фланец помечался ошибочным
- [Фронт: vitest + e2e мобильной раскладки (2026-09-06)](project_frontend_vitest_and_mobile_layout_2026_09_06.md) — мобильное приложение = WebView поверх сайта, «совместимость» проверяется на 320/412 px; причина всех дефектов раскладки — flex без wrap и min-w-0
- [«Зависит от порядка» — обычно sys.modules или общая БД (2026-09-05)](feedback_test_isolation_sys_modules_and_shared_db.md) — заглушка модуля ломает три чужих файла необратимо; проверять до пометки «нестабильный»
- [Аудит + переработка настройки моделей (2026-09-05)](project_models_ui_audit_remediation_2026_09_05.md) — ai_config схлопнут, слоты сжатия/аудитора, 33 молчаливых сбоя UI; a11y-прогон нашёл три экрана, падавших в белый экран там, где смоук проходил
- [Тесты пишут в боевые конфиги стенда — изолировать сразу (2026-09-05)](feedback_tests_must_isolate_shared_stores.md) — TEST_DATABASE_URL касается только Postgres; с f98aa3f5 Redis тестов в памяти, localhost:6379 на хосте — чужой стек
- [Агент↔почта: 12 исправлений после аудита (2026-09-02)](project_email_agent_gate_hardening_2026_09_02.md) — гейт отправки выдавался по фразе «отправь», expected_digest был необязателен и его никто не подставлял; риск-проверки жили в трёх расходящихся копиях
- [На localhost:5432 чужой postgres — не использовать (2026-08-31)](project_foreign_postgres_on_5432.md) — там china_key_learning; наш стек порты не публикует; тестам нужны И TEST_DATABASE_URL, И POSTGRES_* на базу aiworkspace_test, иначе запись в продакшен
- [Почтовый клиент: рефакторинг P0-P5 (2026-08-28)](project_email_client_refactor_2026_08_28.md) — СМЕРЖЕНО в main (PR #10), развёрнуто; корень «не настроена» = хардкод 3 имён в beat; 3-панельный клиент, реальная SMTP-отправка, фильтры, агентская помощь с доступом к данным, адресная книга, подписи, авто-отправка, триграммы
- [Пересобирать и перезапускать образы — всегда самому (2026-08-28)](feedback_always_rebuild_restart_images.md) — код живёт внутри образа, bind-mount только aiagent/docs/data; celery-образы собирать отдельно
- [После пересборки — чистить образы и кэш сборки (2026-08-27)](feedback_docker_cleanup_after_rebuild.md) — 365 висячих образов накопилось; `prune -a` и `volume prune` НЕЛЬЗЯ, остановленные контейнеры стэка не удалять
- [Управление вентиляторами GPU/CPU: что железо реально позволяет (2026-08-24)](project_fan_control_2026_08_24.md) — os.access(W_OK) под root всегда True; nct6683 отдаёт pwm только на чтение; NVML-режим переживает смерть процесса
- [Дубль-юзер + redirect-loop на логине (2026-08-20)](project_duplicate_user_login_loop_2026_08_20.md) — admin.create_user плейсхолдер (sub=authentik:N) никогда не усыновлялся upsert_user; deactivated-403 глотался в callback → бесконечный SSO-редирект до rate-limit
- [Postgres shared-memory OOM ронял всю БД на 3.5ч (2026-08-20)](project_postgres_shared_memory_oom_2026_08_20.md) — max_locks_per_transaction 64→256 + restart + pool_pre_ping; «Ошибка: {}» в UI = 500 без JSON тела, не баг конкретной кнопки
- [Mailcow УДАЛЁН 2026-10-16; приватность личных ящиков (2026-07-24)](project_mailserver_remediation_2026_07_24.md) — сервер, интеграция и архивы удалены
- [Фикс sub-кодирования /admin/users + Authentik upgrade (2026-07-24)](project_user_edit_encoding_and_authentik_update_2026_07_24.md)
- [Фикс зависания бэкапа (2026-07-24)](project_backup_nonblocking_fix_2026_07_24.md)
- [Per-user раздел-доступ (2026-07-24)](project_section_access_2026_07_24.md)
- [Self-hosted web-поиск (2026-07-24)](project_web_search_selfhosted_2026_07_24.md)
- [Локальные модели: verify + reuse (2026-07-23)](project_local_model_mgmt_verify_2026_07_23.md)
- [Prod Deployment Mode](project_deployment_mode.md) — всегда `-f docker-compose.prod.yml`
- [Playwright обязателен для CSP/iframe](feedback_browser_verify_iframe_csp.md)
- [Тестировать на реальных счетах](feedback_testing_use_real_invoices.md) — example-invoices/ (152 файла)
- [Example Invoices Path](project_example_invoices.md) — 6 JPG + 146 PDF
- [Установщик/ops/бэкап (2026-06-14)](project_installer_ops_2026_06_14.md)
- [Полный тестпрогон с хоста (2026-06-12, дополнено 2026-09-23)](project_full_test_run_host.md) — порты стэка не публикуются: «не поднят» и «не опубликован» с хоста неотличимы; нужен рецепт с MinIO/Qdrant(+API-ключ)/POSTGRES_* на aiworkspace_test, иначе ~30 ложных падений
- [ToolResult v1: читатели total/items с верхнего уровня молча дают 0 (2026-10-05)](feedback_toolresult_envelope_readers.md) — сначала развернуть конверт; сбой = неизвестно, не 0
- [Ollama-схема: поля по умолчанию необязательны → router на confidence 0.0 (2026-10-05)](feedback_ollama_schema_defaults_optional.md) — строгая схема для структурного вывода, где важны все поля
- [Чат лежал неделю: 4 барьера, видимые только живым смоуком (2026-10-05)](project_partial_migration_0003_2026_10_05.md) — head ≠ схема; fail-closed бюджет стопил embedding; после среза durable runtime — живой ход в чате
- [Идемпотентность миграций (2026-06-20)](project_migration_baseline_idempotency.md)
- [Авторизация: роль из БД + bootstrap-админ (2026-06-20)](project_auth_db_role_bootstrap.md)
- [Правила для модели можно, эвристики в коде — нет (2026-10-17)](feedback_model_rules_ok_heuristics_not.md) — модельный провал закрывать промптом/описанием инструмента
- [E52: Flash-Next против Swift 1.5 на IQ3_XXS (план 2026-10-18)](project_e52_flash_next_vs_swift_plan.md) — одинаковый код, 23 кейса ×3 + полный; качество и время
- [hermes-agent: всё сделано, план ЗАКРЫТ (2026-10-20)](project_hermes_takeaways_2026_10_18.md) — один сотрудник, clarify, @, процедуры от агента, отложенные инструменты; E52 №7 349/360; автопредложения процедур включены 23.10, разбор ~30.10
