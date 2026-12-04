---
name: project_studio_controlnet_experiment_2026_07_01
description: "ControlNet для диффузионного пути студии — механизм готов, эксперимент на живом ComfyUI дал отрицательный/нейтральный результат, не продвигать как рекомендуемый"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1894f979-fd1a-4337-bf23-7f3e40e6d7fa
---

В рамках доработки [[project_image_studio_2026_06_30]] подготовлен и **проверен на живом ComfyUI** (ptsai.ru, `host-gateway:8188`) механизм ControlNet для диффузионного пути (эскизы/cleanup, не techdraw).

**Механизм (код, оставлен в репозитории, опционален):**
- `MODEL_NODE_INPUTS["ControlNetLoader"] = ("control_net_name", "controlnet")` в `backend/app/ai/comfyui_models.py` — `auto_resolve_models` уже полностью generic, категория заработала без других правок.
- `canny_edge_map()` в `backend/app/ai/drawing_preprocessor.py` — препроцессинг на бэкенде (не в ComfyUI-графе), т.к. custom-ноды `comfyui_controlnet_aux` на сервере не гарантированы.
- `backend/app/tasks/image_generation.py` — если `"controlnet_image" in wf.inject_map` и есть source-изображение, считает canny и заливает как доп. conditioning-картинку; `controlnet_strength` из `params`.
- Новый **отдельный** builtin-воркфлоу `aiagent/config/comfyui_workflows/edit_qwen_image_edit_controlnet.json` (копия edit_qwen_image_edit + `ControlNetLoader`→`ControlNetApplyAdvanced` между conditioning и KSampler) — не трогает 4 существующих воркфлоу.
- `GET /api/comfyui-admin/models/search?q=` — полнотекстовый поиск по каталогу ComfyUI-Manager (538 моделей), а не только 4 recommended.

**КРИТИЧНО — обнаружен скрытый баг при подготовке эксперимента:** `opencv-python-headless` вообще не был установлен НИ В ОДНОМ контейнере деплоя (backend, оба celery-worker) — существующий `_detect_skew_angle` (deskew сканов чертежей) молча не работал весь это время (ловится в `except Exception: return 0.0`). Добавлена зависимость `opencv-python-headless>=4.10,<5` в `backend/pyproject.toml` (headless-вариант ставится чисто на уже имеющихся системных либах Dockerfile — libglib2.0-0 и т.п., без доп. apt-пакетов). **Требуется ребилд Docker-образов backend + оба celery-worker**, чтобы это реально попало в прод (в текущей сессии cv2 доустановлен вручную через pip только для теста в работающем backend-контейнере — временно, до ребилда).

**Живой поиск кандидата:** обычные SD1.5/SDXL/FLUX ControlNet (canny/mlsd/lineart) в каталоге есть, но архитектурно несовместимы с нашим бэкендом (Qwen-Image/Qwen-Image-Edit). Нашлась нативная нода `QwenImageDiffsynthControlnet` (comfy_extras.nodes_model_patch, требует `ModelPatchLoader` с типом MODEL_PATCH), но подходящих весов для неё в каталоге НЕТ. Единственный реальный Qwen-Image-совместимый кандидат — **"Qwen-Image InstantX ControlNet Union"** (2.54GB, `Comfy-Org/Qwen-Image-InstantX-ControlNets`, работает через стандартные `ControlNetLoader`+`ControlNetApplyAdvanced`, оба нативно есть в ComfyUI 0.26.2). Установлен через `/manager/queue/install_model`+`/manager/queue/start`.

**Результат эксперимента (2 сценария, strength=0.6, тот же seed, реальный live-прогон, не симуляция):**
1. **Смена ракурса** (edit "3D perspective engineering illustration..." по 2D-чертежу вала) — ControlNet **вреден**: жёстко зафиксировал исходную 2D-компоновку (тот же контур+штриховка+размерные линии+текст), диффузия просто "закрасила" контур металлическим шейдингом вместо реальной 3D-перекомпоновки. Baseline (без ControlNet) дал более осмысленную (хоть и неточную) 3D-иллюстрацию.
2. **Cleanup** (photo-like деградированный вход → "clean technical line drawing", как в существующем `cleanup_to_drawing.json`) — результат с ControlNet **пиксельно почти идентичен** baseline без него: тот же (плохой) результат, тот же гарблинг текста ("Ø45h6"→"045Аб", "Сталь 45 ГОСТ 1050-2013"→"Ceaте 69 ГОСТ 1090-3013" и т.п.). ControlNet(canny, strength 0.6) не дал измеримой пользы поверх уже сильной структурной точности, которую даёт Lightning-4steps LoRA + img2img denoise=1.0 на этой модели.

**Вывод:** искажение текста в диффузии — фундаментальное свойство модели, ControlNet его не лечит ни при какой геометрии (ожидаемо — ControlNet кондиционирует по линиям/краям, не по семантике текста). Для точных подписей/размеров остаётся только `techdraw.py` (детерминированный рендер) — это ещё раз подтверждено, аналогично более раннему выводу про CAD-LoRA cadfael.

**Решение: НЕ добавлять в `_STUDIO_RECOMMENDED`, не делать этот воркфлоу дефолтным.** Он остаётся доступен как отдельный опциональный builtin-воркфлоу в библиотеке `/studio` → Воркфлоу (пользователь может выбрать вручную и подобрать другую силу/сценарий), но реальной пользы в двух протестированных реалистичных сценариях не показал. Механизм (код) полезен сам по себе — при появлении лучшей Qwen-совместимой ControlNet-модели в будущем тот же путь заработает без правок кода, только новый JSON-шаблон.

Связано: [[project_image_studio_2026_06_30]] (диффузия даже с CAD-LoRA cadfael не даёт точных чертежей → появился techdraw.py).
