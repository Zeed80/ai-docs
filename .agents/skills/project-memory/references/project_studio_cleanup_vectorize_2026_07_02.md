---
name: project-studio-cleanup-vectorize
description: Переработка cleanup-режима студии — векторная реконструкция линий (drawing_vectorize.py) + dewarp перспективы + чистовая вставка текста
metadata: 
  node_type: memory
  type: project
  originSessionId: 35b79ffb-b38d-4817-9d47-27a1504d40f7
---

Переработка cleanup «Очистить чертёж» (2026-07-02). Вместо тюнинга diffusion (LoRA под чертежи не существует — см. [[project_studio_specialized_models_research_2026_07_01]]) — детерминированная векторная реконструкция ПОСЛЕ diffusion: `backend/app/ai/drawing_vectorize.py`.

Пайплайн: dewarp перспективы (saturation-маска листа → convex hull → epsilon-ladder до 4 углов → warpPerspective) + deskew/CLAHE → diffusion (Qwen-Image-Edit) → binarize (БЕЗ medianBlur — он стирал 1px линии) → скелетонизация (ximgproc или numpy Zhang-Suen) → трассировка путей → прямые распрямляются (snap к 0/45/90/135° при <4°), окружности/дуги — Kåsa-fit, кривые — полилинии 1:1, заливки (стрелки) — raster as-is → 2 класса толщины ЕСКД → самоверификация recall/precision ≥0.85 с dilate 3-5px (масштаб от диагонали), при провале — fallback на бинаризацию. Ключевое отличие от провалившегося snap_lines: ЗАМЕНА штрихов 1:1 по скелету, не рисование поверх Hough-фрагментов.

Грабли, найденные живьём:
- **OCR для text_preserve обязан идти по enhanced-источнику** (dewarp меняет геометрию — боксы по оригиналу лягут мимо); в task сохраняется `enhanced_source`.
- **binarize_ink=True** (вставка текста на cleanup): альфа по локальному Otsu кропа, НЕ по абсолютному порогу 235 — фон фото ~190 давал полупрозрачную чёрную вуаль на весь бокс.
- **Size-gate вставок** (h>8% листа или площадь>5% — отбрасывать): OCR на фото выдаёт гигантские ложные «строки» (двери/окна), вставлявшие куски сырого фото.
- Прозрачные PNG: convert("RGB") даёт чёрный фон → ink fraction 1.0; нужен `_open_on_white`.
- Вертикальный ЕСКД-текст (⌀46, рамка): tesseract слеп к нему; добавлен 2-й OCR-проход ROTATE_270 (текст снизу-вверх) с обратным маппингом боксов.
- pyproject: opencv → opencv-contrib (ximgproc.thinning); в коде есть numpy-fallback, работает без ребилда.

Верифицировано: 12/13 test-drawings векторизованы (precision/recall ~1.0), shaded-рендер корректно отклонён; живой e2e на фото из [[project-cleanup-test-files]] через ComfyUI. Тестовый прогон tests/ai на хосте: 10 падений agent/spec-table и 6 в test_image_studio (techdraw) — ПРЕДСУЩЕСТВУЮЩИЕ (env), воспроизводятся на чистом дереве.
