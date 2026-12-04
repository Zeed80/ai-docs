---
name: project_lora_hardening_flux2_2026_07_05
description: Доработка режима обучения LoRA по 3 раундам критики + FLUX.2 + снятие approval gate (2026-07-05)
metadata: 
  node_type: memory
  type: project
  originSessionId: caeb5321-af86-4582-81e8-227346ef1732
---

Крупная доработка вкладки «Обучение LoRA» (план linear-wibbling-hinton), 2026-07-05. Связано с [[project_lora_studio_feature_2026_07_03]], [[project_lora_v2_and_align_2026_07_03]], [[project_lora_dataset_pipeline_2026_07_02]].

**Снят approval gate `lora.train`** (решение пользователя): `POST /api/lora/runs` сразу ставит run в `queued` + `send_task`; подтверждение — модальный диалог в панели (`ConfirmDialog`). Ветка `lora_train` удалена из `_execute_approved_action`, но enum `ApprovalActionType.lora_train`/`LoraRunStatus.pending_approval` оставлены для старых строк.

**FLUX.2**: новый `backend/app/ai/lora_base_models.py` (`LORA_BASE_MODELS`: qwen_image_edit_2511 + flux2_klein_9b/4b + flux2_dev). ai-toolkit `arch:"flux2"` поддерживает control-изображения (`ctrl_img_1..3`), поэтому edit-training переносится. klein-9B/4B влезают в 24GB (qfloat8), dev-32B помечен `fits_24gb=False` (vram_note ≥80GB) — предупреждение в UI, но не блок. `_build_train_config` ветвится по family; `LoraTrainingRun.base_family`/`ComfyWorkflow.base_family` (guarded-миграция `20260705_0001`); `make_workflow` матчит builtin по operation И family. **HF_TOKEN** прокинут в тренер (flux2-dev — gated repo). НЕ ПРОВЕРЕНО живьём — Dockerfile тренера всё ещё `AI_TOOLKIT_REF=main`, нужен ребилд + smoke на klein-4B (qtype может не влезть → uint4/uint3).

**Критфиксы**: gpu_lock теперь `SET NX` + ownership на refresh/release (GET+сравнение, без Lua); owner-scoping на всех `/api/lora/*` (`_can_access`, admin/agent-service видят всё); санитизация имени в deploy (path traversal через `run.name` на bind-mount); source_paths только `uploads/{sub}/`; стоп queued→revoke+cancelled, стоп в тихой фазе через Redis-флаг `lora:stop:{id}` в refresher-треде; Pydantic `RunConfig`/`DatasetParams` с границами и whitelist base_model; лимит upload 200MB.

**Надёжность**: выделенная очередь `lora` + сервис `celery-worker-lora -c1` (compose+prod); резюмируемость `_prepare` (skip existing render/caption/pair — критично для многочасового капшенинга при 4h soft-limit); heartbeat+watchdog против вечного preparing/queued; seed через `zlib.crc32` (был `hash()` — солёный per-process).

**Качество датасета**: `spec_caption()` для синтетики (детерминированно из спеки, VLM только для реальных загрузок); PDF-нормализация клампится (gain≤1.3, перцентиль по рамке — не выжигать линии) + фильтр не-чертёжных страниц; гейт чистоты PNG (`looks_like_clean_drawing` — отсекает фото); TTF-штамп (DejaVuSans из matplotlib) вместо нечитаемого bitmap; honest holdout 1/10 (`_pick_sample_controls` берёт из holdout — сэмплы показывают генерализацию, не запоминание); порог edit-diff линейный `max(60, 0.08*long_side)` (тонкие линии растут линейно, не площадно).

**UI**: активные запуски первыми, формы сворачиваемые; сетка эволюции сэмплов образец×шаг с лайтбоксом (+control-исходник, `control_paths`); loss с EMA+тренд; «обновлено N назад» из `progress.ts` + абс. время завершения; чекпойнты «шаг N»; confirm стопа; GPU-баннер в studio/page из `/gpu-status` для всех.

Тесты: 48 LoRA-тестов зелёные (`test_lora_training.py` переписан, `test_lora_dataset.py` дополнен, NX-lock через мини-fake-redis). 6 падений techdraw в test_image_studio — предсуществующие (MinIO не поднят в среде), не связаны с правками.

**ЖИВОЙ СМОУК ПРОЙДЕН (2026-07-05, prod-стек RTX 3090):** пересобрал стек, миграция применилась, worker-lora на очереди. Подтверждено: подготовка датасета (spec-капшены без VLM, holdout-сплит), qwen полный прогон 100 шагов → done + чекпойнты/сэмплы, NX-lock + выгрузка Ollama/ComfyUI, путь остановки (Redis-флаг→cancelled→снятие lock→удаление тренера). **FLUX.2 klein-4B работает: влезает в 24ГБ с qfloat8 (OOM НЕТ, запасной uint4/uint3 не нужен), ~3.5с/шаг, полный прогон за 12 мин, loss 0.065→0.034.** make-workflow для flux2 корректно 409 (нет builtin-воркфлоу на узле). Образ тренера f63221e (2026-07-01) уже содержит flux2 — ребилд НЕ нужен.

**2 бага, невидимых юнит-тестам, найдены и исправлены живьём:**
1. tqdm-прогресс (`\r` без `\n`) НЕ стримился через `container.logs(stream=True,follow=True)` — docker буферит `\r`-строку до newline; step/loss/eta/история стояли на 0 весь прогон (фазы со своим `\n` обновлялись). `tty=True` сделал хуже. ФИКС: опрос `container.logs(tail=400)` каждые 15с (в сохранённом json-логе `\r`-updates ЕСТЬ), история монотонна по шагу против re-read дублей. Проверено: 63 живые точки.
2. Каталог ставил `arch:"flux2"` всем flux2-моделям — klein регистрируется как `flux2_klein_4b`/`flux2_klein_9b` (свои TE Qwen3-4B/8B), `flux2` = только dev-32B. ФИКС в lora_base_models.py.

**Gated-модели HF**: klein-9B и dev-32B — закрытые репозитории (klein-9B подтверждён живьём: 401 GatedRepoError без токена; klein-4B открыт). Каталог помечает `gated: True`; `create_run` делает преждевременную проверку (400 с инструкцией «примите лицензию + HF_TOKEN в infra/.env» вместо падения через 10 мин скачивания); `_friendly_error()` в тренере ловит GatedRepoError/OOM и заменяет сырой traceback понятным текстом; UI показывает 🔒-подсказку. Для обучения на klein-9B/dev нужен `HF_TOKEN` в infra/.env (по умолчанию пуст). 18 API-тестов зелёные (+gated-префлайт).

Осталось непроверенным: браузерный прогон панели (Playwright) — данные UI-контрактов подтверждены через API, tsc+eslint чисты.
