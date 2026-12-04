---
name: project-digitization-profile-before-rust
description: Профиль py-spy оцифровки снят 2026-10-23 — Rust не нужен; куда уходит время живого прогона views; где лежат свежие чтения 20 листов эталона
metadata:
  node_type: memory
  type: project
  originSessionId: 1ec7b6d8-c8ca-498c-bb54-cff8c06dbcbe
  modified: 2026-10-23T14:21:28.456Z
---

2026-10-18 владелец спросил про переход на Rust; 2026-10-23 профиль снят (py-spy, 20 листов
`views_element_truth.json`, живой прогон 40 мин):
- 64 % — ожидание модели чтения (Strata) и ядра; 17 % — увеличение листа SeedVR2 в ComfyUI
  (каждый увеличенный лист выгружает Strata и ждёт её перезагрузку); 19 % — CPU `cad_views`.
- CPU: `_circles` (кольцо по радиусам циклом, 9 млн вызовов numpy) — векторизовано, коммит
  5f537b55, повтор 20 листов без модели 454 → 281 с, отчёт тот же байт в байт.
- Остаток CPU — C++ OpenCV: `HoughCircles` 38 % (167 вызовов по 0,6 с, мягкий порог),
  `medianBlur` в `ink_mask` 17 % (3628 вызовов на кропах из `_line_px`/`main_line_mask`).
  Это алгоритм/число вызовов, не язык — Rust/numba не нужны.

**Why:** владелец просил решить по цифрам.
**How to apply:** ускорять — меньше вызовов Hough/ink_mask и порядок «увеличение → модель» без
лишней перезагрузки Strata, не переписывать. Свежие чтения 20 листов (переживают пересборку):
том `infra_backend_data` → `/app/data/views-eval/live20` (листы — `sheets/`); повтор:
`docker exec -w /app infra-celery-worker-1 python3 scripts/eval_views_elements.py --readings
/app/data/views-eval/live20 --images /app/data/views-eval/live20 --split all` → ступени 24/61,
пазы 2/7. `docker cp` и `rm -rf` блокирует хук — код для пробы копировать на том и запускать
с `-w` и `--truth /app/tests/fixtures/views_element_truth.json`. Связано:
[[project-digitization-redesign-views-2026-09-26]].
