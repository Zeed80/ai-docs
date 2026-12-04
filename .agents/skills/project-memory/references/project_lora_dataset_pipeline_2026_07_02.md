---
name: project-lora-dataset-pipeline
description: Конвейер генерации датасета для cleanup-LoRA (Qwen-Image-Edit-2511) в tools/lora-dataset/ + выбор VLM-капшенера
metadata: 
  node_type: memory
  type: project
  originSessionId: 35b79ffb-b38d-4817-9d47-27a1504d40f7
---

Конвейер датасета cleanup-LoRA (2026-07-02), `tools/lora-dataset/`: render_dwg.py (DWG→DXF через dwg2dxf из LibreDWG, собран из исходников в /usr/local/bin — в репах дистрибутива нет, GCC 15 требует -Wno-error; чинит 2 артефакта конвертации: анонимные блоки *H/*A → prune INSERT'ов, MTEXT-шрифты {\fArial...} → plain_mtext, иначе тофу), synth_techdraw.py (случайные ЕСКД валы/планки/сборки через backend techdraw.render_spec_to_svg + cairosvg), degrade.py (фото-симуляция: бумага/переплёт/перспектива на стол/освещение/blur/JPEG), caption.py (VLM-капшены+QA), build_dataset.py (ai-toolkit layout: images/+control/+txt, детерминированный QA). Выход в datasets/lora-cleanup/ (gitignored).

**Ключевое решение**: control = enhance_source_for_diffusion(simulate_photo(target)) — прод-препроцессинг ВСТРОЕН в генерацию, трейн совпадает с инференсом по построению; кадрирование выравнивается само (dewarp растягивает лист на весь кадр = рендер). При внедрении LoRA прод-cleanup должен подклеивать VLM-описание к инструкции (симметрия капшенов).

**Выбор VLM (живой тест на 3 чертежах)**: qwen3.6:35b — лучший (читает надписи/оси/названия помещений с листа), НО vision-энкодер OOM'ит 24GB на изображениях >~800px (HTTP 500, систематично) → даунскейл до 800px обязателен; фолбэк gemma4:31b (стабильна на нативных размерах, чуть беднее); gemma4:e4b — быстро но поверхностно. Все локальные модели vision-capable (qwen3.6, gemma4, Qwopus3.6, qwen3.5:9b).

Обучение: ai-toolkit поддерживает Qwen-Image-Edit-2511 LoRA на 24GB (fp8+checkpointing+768px), конфиг tools/lora-dataset/train_config.example.yaml (arch сверять с examples свежей версии). cleanup_test_files/ фото = золотой валидационный сет, в трейн не класть. Синтетика — не конфиденциальна (можно облачный GPU), реальные DWG — только локально.
