---
name: project-gpu-telemetry-bar
description: "GPU+CPU телеметрия над окном агента — privileged sidecar gpu-temp-helper (NVML + gddr6 mmap + procfs/sysfs), /api/local-models/gpu-telemetry, GpuStatusBar"
metadata: 
  node_type: memory
  type: project
  originSessionId: cb6e9db9-ed20-4203-89ab-dc1ca43d0a21
---

GPU-телеметрия в UI (2026-06-12): компактная строка (util, t° чипа, t° памяти junction, VRAM, мощность) над шапкой «Света онлайн» в sveta-panel и chat-widget.

- **Sidecar** `infra/gpu-temp-helper/` (privileged, runtime nvidia, порт 9966 только во внутренней сети): pynvml + junction-температура GDDR6X через mmap PCIe BAR0 (метод olealgoritme/gddr6, RTX 3090 device 0x2204 → offset 0xE2A8, формула `(reg & 0xFFF) // 0x20`). nvidia-smi/NVML на GeForce junction temp НЕ отдают — только этот хак.
- **Backend**: `gpu_manager.get_gpu_telemetry()` — sidecar → fallback nvidia-smi (local/docker-exec); кэш 3 s + asyncio.Lock (single-flight). Endpoint `GET /api/local-models/gpu-telemetry`. Prometheus: `aiworkspace_gpu_*` gauges.
- **Важно**: GPU-контейнеров в compose на проде нет (Ollama на хосте через host-gateway), поэтому без sidecar fallback docker-exec ничего не находит → `available:false`. Sidecar — единственный источник, держать его up (restart: unless-stopped в prod-оверлее).
- **Frontend**: `frontend/components/gpu-status-bar.tsx` — polling 5 s только при видимой вкладке; тумблер в /settings → Система (localStorage `gpu_status_bar_enabled`, событие `gpu-statusbar-changed`); graceful hide после 3 ошибок с авто-возвратом.
- Сервисная авторизация для проверок API: заголовок `X-API-Key: $AGENT_SERVICE_KEY` (внутри backend-контейнера).
- **Управление лимитом мощности**: клик по сегменту `…W` → поповер (пресеты Тихий/Баланс/Максимум от заводского лимита, пользовательские пресеты в localStorage `gpu_power_presets`, ползунок+ввод с debounce 400 мс). Цепочка: UI → `POST /api/local-models/gpu-power-limit` → sidecar `POST /power-limit` (nvmlDeviceSetPowerManagementLimit, clamp к NVML constraints). RTX 3090: min 100 / max 375 / default 350; на хосте выставлено 280 Вт. Лимит персистентен: sidecar пишет его в /data/state.json (volume gpu_temp_state) и сам восстанавливает при каждом старте с ретраями (коммит 833d3f1).
- **CPU-строка** (коммит c83ffef): хост — Ryzen 9 9900X; сидекар отдаёт load (/proc/stat delta), Tctl (k10temp), частоту (scaling_cur_freq avg), мощность (RAPL intel-rapl:0 energy delta). **PPT на десктопных Ryzen из ОС не ставится** — управление = лимит частоты (scaling_max_freq все ядра) + Turbo Boost через cpufreq; драйвер amd-pstate-epp: cpuinfo_max_freq ЗАВИСИТ от буста (выкл → 4400 вместо 5662), readback scaling_max_freq ленивый. POST /api/local-models/cpu-limit (admin) → sidecar /cpu-limit (тот же X-Power-Limit-Token из AGENT_SERVICE_KEY, добавлен коммитом 0c9afaa). CPU-лимит тоже в state.json.
