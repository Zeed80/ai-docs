---
name: project-lora-studio-feature
description: "Вкладка «Обучение LoRA» в студии — датасеты, approval-gated тренировки в контейнере, мягкий GPU-lock"
metadata: 
  node_type: memory
  type: project
  originSessionId: 35b79ffb-b38d-4817-9d47-27a1504d40f7
---

Фича «Обучение LoRA» (2026-07-03), продукт из наработок [[project-lora-dataset-pipeline]]. Решения пользователя: контейнер-тренер (не host-runner), мягкий GPU-lock (не остановка сервисов), запуск через approval gate.

**Backend**: модели LoraDataset/LoraTrainingRun (миграция 20260703_0001, enum approvalactiontype + lora_train), ядро `app/ai/lora_dataset.py` + `lora_degrade.py` (v2-контракт: control = unwarp по ground-truth углам, aspect-QA 0.95-1.05) + `lora_synth_specs.py`; API `/api/lora/*`; Celery `lora.prepare_dataset` (рендер+синтетика+капшены qwen3.6:35b@800px+QA+превью в MinIO) и `lora.run_training` (docker SDK → контейнер `infra-lora-trainer`, парсинг прогресса из логов каждые 20с, авто-конфиг ai-toolkit со всеми хардвон-параметрами uint3/ARA/neg:""/cosine). tools/lora-dataset/ остаётся research-CLI.

**GPU-lock** (`app/ai/gpu_lock.py`): Redis `gpu:training_lock` (TTL 15м, refresh из тренировки), выгрузка Ollama (keep_alive=0)/ComfyUI (/free) по API; AIRouter._enforce_policy бросает AIGpuBusyError для локальных маршрутов при лок-е (fail-fast вместо OOM тренировки), Redis-сбой не ломает роутинг.

**Инфра**: volume `infra_lora_data` (worker+trainer), `infra_hf_cache` = bind на /root/.cache/huggingface (54GB модель не перекачивается), bind /root/comfy/ComfyUI/models/loras:/comfyui-loras (deploy чекпойнтов). Образ тренера 7.5GB (python3.11-slim + ai-toolkit + torchaudio), собран.

**Фронт**: вкладка в /studio (LoraTrainingPanel.tsx + lib/lora-api.ts + i18n ru/en): датасеты (файлы/синтетика/выбор VLM), превью пар, запуски с прогресс-баром (шаг/loss/ETA/фаза из progress json), сэмплы, чекпойнты → кнопка «На узел ComfyUI».

Тесты: 8 API + 8 ядра зелёные. Задеплоено (миграция прошла, volume проверены). НЕ сделано: браузерный смоук (Playwright обязателен — [[feedback_browser_verify_iframe_csp]]); DWG в контейнере требует dwg2dxf в образе backend (пока graceful skip с сообщением).

**Доработки v2 фичи (2026-07-04)**: пресеты drawing_cleanup/drawing_edit (edit = пары правок из мутаций параметрических спеков mutate_spec: фаски/резьбы/отверстия, инструкция = промпт, фильтр видимости правки); wrap_in_eskd_sheet (рамка+штамп для DWG-рендеров); деградация v3 post_unwarp_defects (перегиб/складка/остаточная трапеция — то, что прод-dewarp НЕ убирает, локальность проверена тестом); история loss в progress.history + push при завершении; make-workflow endpoint (клон builtin с LoRA-нодой, для cleanup зашивается рабочая точка cfg=1.0/25 шагов/Lightning off); фронт: селект пресета, sparkline loss, подписи шагов на сэмплах, кнопка «Воркфлоу с LoRA», селект кастомных воркфлоу в StudioComposer (workflow_id + удаление quality-пресета чтобы не переопределял тюнинг).

**Пакет доработок 2 (2026-07-04, по замечаниям пользователя)**: (1) размерное согласование — FluxKontextImageScale меняет аспект выхода (+4.3% замерено), теперь выход ресайзится к enhanced-входу до постобработки (cleanup/edit/inpaint); (2) режимы постобработки postprocess=full/text_only/none — дефолты параметров берутся из params_schema воркфлоу (generic-механизм!), LoRA-клоны получают text_only (autocontrast вместо бинаризации/векторизации: пользователь подтвердил, что сырой ComfyUI-выход LoRA v2 лучше бинаризованного прод-пресета), вставка текста в text_only — мягкая (binarize_ink=False); (3) GPU-lock закрыт для ComfyUI-генераций (image_generation task) и капшенов датасета; (4) DELETE датасетов/ранов с зачисткой volume+MinIO (delete_prefix в storage), кнопки ✕ в UI; (5) авто-сэмплы тренировки = первые 2 control датасета с их промптами; (6) rank/lr/resolution в форме запуска; (7) /api/lora/caption-models — локальные vision-модели из каталога (без admin-прав); (8) dwg2dxf уже был в Dockerfile backend (multistage libredwg 0.13.4). НЕ сделано: Playwright-смоук вкладки; пресеты generate/style; resume обучения; edit-LoRA не обкатана обучением.

**E2E фичи пройден (мини-ран 10 шагов done, чекпойнт сохранён)** после трёх живых багов: (1) миграция без server_default на таймстампах (ORM-mixin полагается на него); (2) Celery+Redis visibility_timeout=1ч перевыдаёт длинную задачу → второй тренер-контейнер дерётся за GPU → фикс: Redis-heartbeat (lora:run_heartbeat:, TTL 180с, из потока-рефрешера) + guard при старте + reaping stale-контейнеров по label; тот же поток чинит GPU-lock TTL (refresh был привязан к потоку логов, а квантование молчит ~10 мин); (3) docker /dev/shm 64MB по умолчанию роняет torch DataLoader → shm_size="8g". Прод-воркфлоу «Очистка + LoRA „Чертежи v2"» (key=lora_v2_cleanup) создан в БД со всей рабочей точкой.
