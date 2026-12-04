---
name: root-lvm-two-nvme-storage
description: Корневая ФС расширена через LVM на WD Black 2TB и Netac 1TB; оба диска критичны
metadata:
  node_type: memory
  type: project
  originSessionId: ddcb77e9-b94e-4272-a01a-b0efbcca39b1
  modified: 2026-11-27T16:31:23.901Z
---

2026-11-27 новый Netac NVMe SSD 1TB добавлен в существующую группу `ubuntu-vg` без переноса или удаления данных:
- PV: `/dev/nvme0n1p3` (WD Black 2TB) и `/dev/nvme1n1p1` (Netac 1TB).
- LV: `/dev/ubuntu-vg/ubuntu-lv`, ext4, смонтирован в `/`, размер `<2.73 TiB`.
- После расширения `df -h /`: 2.7T всего, 1.4T занято, 1.3T свободно, 54%.
- Все пути моделей и Docker остались прежними; `/mnt/ssd2tb` — каталог на корневой ФС, не отдельный диск.
- Ollama, Docker и Strata проверены после расширения: активны/healthy.

**Why:** корневая ФС распределена между двумя NVMe, поэтому отказ любого PV может повредить всю ФС; это не резервирование.

**How to apply:** при работе с дисками учитывать оба PV, не форматировать и не извлекать один из них; сохранять прежние пути Ollama/ComfyUI/Strata/Docker. См. также [[gpu-vram-arbitration-ollama-comfyui]] и [[hermes-agent-setup]].
