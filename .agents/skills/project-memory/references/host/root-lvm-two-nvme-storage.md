---
name: root-lvm-two-nvme-storage
description: Корневая ФС `/` (1.82 TiB) возвращена на один WD Black 2TB; проблемный Netac 1TB выведен из LVM 2026-12-05
metadata:
  node_type: memory
  type: project
  originSessionId: ddcb77e9-b94e-4272-a01a-b0efbcca39b1
  modified: 2026-12-05T08:25:00.000Z
---

2026-11-27 Netac NVMe SSD 1TB временно добавлялся в `ubuntu-vg`, но 2026-12-05 **полностью и безопасно выведен из LVM** (см. ниже):
- Актуальный PV: **только `WD_BLACK SN7100 2TB`** (`PARTUUID=92617aac-0fc8-4de6-bf5e-7776c9df5288`, `476 150` экстентов, `<1.82 TiB`).
- LV: `/dev/ubuntu-vg/ubuntu-lv`, ext4 (`487 577 600` блоков), смонтирован в `/` (`df -h /`: 1.8T всего, 1.1T занято, 641G свободно, 64%).
- `Netac NV7000 1TB` (InnoGrit IG5236, fw `3.S.F.9`) не участвует в `ubuntu-vg` (`vgreduce` + `pvremove` выполнены, не смонтирован) и может быть физически извлечён из слота M.2.
- Все пути моделей и Docker остались прежними; `/mnt/ssd2tb` — каталог на корневой ФС, не отдельный диск.

## Инцидент и эвакуация 2026-12-05 (отвал Netac NV7000 IG5236)
- **Симптом:** при активной работе Strata и фоновой закачке/склейке `ling-3.2-air` (71 ГБ на экстентах Netac) сыпались ошибки `ext4`, ОС вставала, а Netac (`0000:0f:00.0`, InnoGrit IG5236, fw `3.S.F.9`) пропадал с шины PCIe до полного обесточивания. SMART Netac: `media_errors=222`, `err_log_entries=19` за 346 ч (против `0` у WD Black за 605 ч).
- **Причина:** `pcie_aspm=force` в `/etc/default/grub` + NVMe APST (`default_ps_max_latency_us=100000`, сон в PS3/PS4) приводили к 30-секундным QID timeout → `reset controller` → отвал контроллера IG5236. ОЗУ/VRAM при этом хватало.
- **Исправлено:**
  1. Отключены APST, ASPM L1 и runtime PM (`pcie_aspm.policy=performance nvme_core.default_ps_max_latency_us=0` в `/etc/default/grub` с сохранением `iomem=relaxed gpu_unlock.targets=all`, `/etc/modprobe.d/nvme-no-apst.conf` с `io_timeout=120`, `/etc/udev/rules.d/99-nvme-no-powersave.rules`). **Важно:** `pcie_aspm=off` в Linux отключает сам драйвер ASPM (`_OSC: not requesting OS control`) и оставляет BIOS-флаг `ASPM L1 Enabled` на мосту AMD `00:02.2`, поэтому правильный параметр — `pcie_aspm.policy=performance`.
  2. Выполнена чистка дублей/кэшей (~550 ГБ освобождено) и одноразовая офлайн-эвакуация в `initramfs` (`e2fsck` → `resize2fs` с запасом → `lvreduce -l 476150` с `issue_discards=0` → `vgreduce` + `pvremove` Netac → `resize2fs` на весь WD Black → `vgcfgbackup` и чистый `initramfs`; лог сохранён в `/boot/evacuate-netac.log`).

## Финальный вердикт по Netac NV7000 и архитектура второго диска (`/mnt/scratch-nvme`)
- **Аппаратный сбой Netac (`MN-5236` 2G panic):** на отдельном 8-ГБ стресс-тесте записи диск (`1f40:5236`, fw `3.S.F.9`, `media_errors=222`) повис на 33-й секунде (`QID 21 timeout`, `reset failure: -19`), а после PCIe Secondary Bus Reset на Gen3 вернулся в аварийном ROM-режиме **`MN-5236` (2G, `temp1_input=-273150`)**. Диск извлекается владельцем для попытки прошивки под Windows или замены.
- **Точка монтирования второго диска под модели:** `/mnt/scratch-nvme` (проброшена в `backend`, `strata`, `llama-server`, `vllm-server`; в ComfyUI настроены `scratch_nvme` в `/root/comfy/ComfyUI/extra_model_paths.yaml` и симлинк `/root/comfy/ComfyUI/models/_extra_disk -> /mnt/scratch-nvme/comfyui/models`).
- **Fail-closed детекция (`backend/app/ai/storage_disks.py`):** проверяется `st_dev(/mnt/scratch-nvme) != st_dev(primary)`. Пока второй диск не смонтирован, UI аккуратно показывает его неактивным («Дополнительный диск не смонтирован») и не позволяет писать на `/`. После установки исправного NVMe достаточно отформатировать его в `ext4`, раскомментировать строку в `/etc/fstab` с его `UUID` (`defaults,nofail,errors=remount-ro 0 0`), смонтировать `/mnt/scratch-nvme` и перезапустить `backend`/`strata` — выбор диска и перенос моделей Strata/Maya заработают автоматически.
- **Температуры SSD в верхней панели агента (`GpuStatusBar`):** `gpu_manager.read_ssd_telemetry()` читает `/sys/class/hwmon` (`nvme`/`drivetemp`), отсеивает битые датчики (`<= -50°C` и `MN-5236`) и отдаёт список `ssds` в `GET /api/local-models/gpu-telemetry`.
