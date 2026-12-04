---
name: comfyui-ollama-vram-sharing
description: Эта машина (llm) делит RTX 3090 24GB между ComfyUI и Ollama — как настроена координация VRAM между ними
metadata: 
  node_type: memory
  type: project
  originSessionId: 76c21da6-291d-4c4e-abe4-1ef8329f7bab
  modified: 2026-08-14T06:41:20.528Z
---

На хосте `llm` один GPU (RTX 3090, 24 GB) используют два постоянных systemd-сервиса: `comfyui.service` (`/root/comfy/ComfyUI`, порт 8188) и `ollama.service` (модель `nemotron-3.5-lightning`, ~21 GB, запрашивается внешним сервисом 172.18.0.17 с `keep_alive: -1`, т.е. держится в VRAM "forever" пока её не выгрузить принудительно).

14.08.2026 это привело к падениям ComfyUI на узле `LTXVImgToVideoInplace` (LTX-Video VAE encode/decode) с OOM и производным от него RuntimeError "device mismatch" (баг новой системы async weight offloading в ComfyUI при нехватке VRAM — веса частично остаются на CPU).

**Как исправлено** (все правки уже применены и работают):
- `/etc/systemd/system/ollama.service.d/override.conf`: `OLLAMA_GPU_OVERHEAD=5368709120` (5 GB) — Ollama больше не может занять весь GPU, ComfyUI всегда гарантирован кусок VRAM.
- `/etc/systemd/system/comfyui.service`: флаги `--lowvram --use-sage-attention --bf16-vae --cache-ram --disable-async-offload` (было `--fp32-vae --cache-ram 0 --use-pytorch-cross-attention`, без disable-async-offload). SageAttention установлена в venv (`/home/comfyui/comfy-env/bin/pip install sageattention` — чистый Triton-пакет, JIT-компиляция кернелов при первом вызове, компиляторы не нужны). `--cache-ram` (дефолтные пороги) вместо `--cache-none` — кэш нод живёт в RAM (62 GB, свободно много), ускоряет повторные прогоны при итерации над workflow, на VRAM не влияет.
- `/usr/local/bin/comfyui-idle-free.sh` + `/etc/systemd/system/comfyui-idle-free.timer` (интервал 5с): пока ComfyUI активно считает промпт (`queue_running` не пусто) и свободной VRAM < 8192 MB, скрипт форсит `ollama stop <модель>`, освобождая память под тяжёлые LTX-Video/audio пайплайны (нужно 20+ GB). Ollama сама перезагрузится на следующий chat-запрос (~30-40 сек первый ответ).

Если снова появятся OOM/device-mismatch ошибки в ComfyUI на GPU-задачах — сначала проверить `nvidia-smi` и `ollama ps`, не подрос ли отпечаток Ollama снова (overhead в override.conf мог быть изменён), и жив ли `comfyui-idle-free.timer`.

**Отдельная workflow-level причина OOM** (не связана с Ollama/системными настройками): в LTX-2.5 image-to-video workflow пользователя (узел `VAEDecodeTiled`, обычно ближе к концу графа, в группе "Generate High Resolution") виджет `temporal_size` был выставлен в 4096 — это фактически отключает тайлирование по времени, decode пытается обработать всё видео за один проход и упирается в OOM на последнем шаге (~10 GB на один "тайл"), т.к. LTX-2.5 video decoder — итеративный диффузионный декодер (не простая conv-VAE), память растёт с числом кадров в тайле. Фикс: `temporal_size` 4096→64, `temporal_overlap` 32→8, `tile_size` 768→512 (опционально). Если у пользователя другой LTX/video workflow с похожей ошибкой — сразу проверять этот виджет в `VAEDecodeTiled`.

См. также [[ollama-nemotron-config]] если создастся отдельная память про сам Ollama-конфиг.
