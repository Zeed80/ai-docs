---
name: gpu-vram-arbitration-ollama-comfyui
description: Как устроено разделение VRAM RTX 3090 между Ollama и ComfyUI на этой машине
metadata: 
  node_type: memory
  type: project
  originSessionId: 8298e745-bf95-40ba-ad31-7fbd731f7189
  modified: 2026-08-17T15:43:17.623Z
---

На сервере одна RTX 3090 (24 ГБ), которую делят Ollama (чат/агенты) и ComfyUI
(генерация изображений/видео, включая тяжёлые пайплайны вроде LTX-Video).
Настроена автоматическая арбитраж-система VRAM:

- **Ollama**: `systemctl cat ollama` → override в
  `/etc/systemd/system/ollama.service.d/override.conf`.
  - `OLLAMA_KEEP_ALIVE=5m` — модель выгружается сама через 5 минут простоя
    (было 10m, снижено 2026-08-17 по просьбе пользователя).
  - `OLLAMA_GPU_OVERHEAD=5GB` — резерв под ComfyUI (история: было 2GB → OOM
    на LTX-Video VAE, потом 6GB, сейчас 5GB).
  - `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`.

- **Принудительная выгрузка по требованию ComfyUI**: `/usr/local/bin/comfyui-idle-free.sh`,
  запускается таймером `comfyui-idle-free.timer` каждые 5 секунд. Логика:
  1. Если ComfyUI busy (queue_running непуст) И свободной VRAM < 8192 МБ И
     у Ollama **нет активного запроса** (проверка через `ss` — установленное
     TCP-соединение на порт 11434) → `ollama stop <model>` для всех
     загруженных моделей. Проверка активности Ollama добавлена 2026-08-17,
     чтобы не рвать реальную генерацию ответа.
  2. Если ComfyUI простаивает ≥60с (queue_running и queue_pending пусты) →
     POST на `http://127.0.0.1:8188/free` с `unload_models+free_memory`,
     выгружает модели ComfyUI.

- **Исходники в `/root/`**: `/root/comfyui-idle-free.{sh,service,timer}` — это
  черновики от 8 апреля, с которых был первый деплой в
  `/etc/systemd/system/` и `/usr/local/bin/`. Они расходились с продакшеном
  (продакшн-версия правилась на месте без обратной синхронизации). 2026-08-17
  синхронизированы — теперь идентичны деплою. **При будущих правках менять
  сразу оба места** (или впредь редактировать только деплой и копировать
  назад в `/root`), иначе снова разъедутся.

- Отдельно `ollama-gpu-watchdog.service/timer` (раз в минуту) чинит nvidia
  device/перезапускает ollama при сбоях GPU — не связан с арбитражем VRAM,
  это просто health-check.

См. также [[comfyui-idle-free-script]] если появится отдельная заметка про сам скрипт.

## Strata (с 2026-10-06)

Третий участник — Strata (docker `infra-strata-1`, :8090, ~23.6 ГБ VRAM в загруженном виде, сама выгружается
через 300 с простоя; её before_load освобождает ComfyUI, min_free_vram_mib=12000 с ожиданием 15 с).
Конфиг Strata пересобирает backend проекта `/home/project/document-invoices-ai_codex` (strata_manager.py) —
**не править его в обход**, арбитраж сделан со стороны хоста:
- `/etc/gpu-arbiter.env` (600): STRATA_URL, STRATA_API_KEY, STRATA_CONTAINER.
- `strata-load-hook.service` → `/usr/local/bin/strata-load-hook.sh`: `docker logs -f` контейнера, на строку
  `[strata] before loading:` выгружает модели Ollama (ждёт до 10 с, если Ollama отвечает на запрос).
- `comfyui-idle-free.sh`: при занятом ComfyUI и VRAM < 8192 МиБ ещё и `POST /v1/unload` Strata, если
  `/v1/status` loaded и activity.in_flight == 0 (API сам отвечает busy при запросе в работе).
- Ollama при загруженной Strata намеренно не освобождаем (без пинг-понга) — Ollama временно уйдёт на CPU.
- **Баг, исправлен 2026-10-06:** CLI `ollama` под systemd паникует ($HOME не задан) → старая выгрузка Ollama в
  comfyui-idle-free.sh молча не работала. Теперь оба скрипта используют HTTP API (/api/ps, keep_alive:0).
- Копии в /root: comfyui-idle-free.sh, strata-load-hook.sh, strata-load-hook.service (синхронизированы).
- Тесты 2026-10-06: ThinkingCap 18 ГБ + запрос в Strata → хук выгрузил Ollama, Strata загрузилась (190 с холодный
  старт); принудительно «ComfyUI занят» → Strata выгружена, VRAM 417 → 23861 МиБ свободно.

## Автозапуск Strata после перезагрузки (2026-10-08)
В compose проекта у strata `restart: "no"` + profile `strata`; при старте backend `reconcile_owner()` делает
owner=ollama, если контейнер не запущен → после ребута Hermes оставался без модели. Добавлено:
`strata-autostart.service` (oneshot, enabled) → `/usr/local/bin/strata-autostart.sh`: ждёт healthy `infra-backend-1`
(до 10 мин), затем `docker exec infra-backend-1 python -c "...strata_manager.start_strata()"` — штатный путь проекта
(owner=strata, выгрузка Ollama, apply_runtime_keys, старт контейнера). Не `docker start` напрямую! Копии в /root.
Проверено: stop_strata → служба → Strata up, owner=strata.
