---
name: drawing-vlm-upgrade
description: "Эпик 9 «Апгрейд распознавания чертежей» — ПОЛНОСТЬЮ ВЫПОЛНЕН (2026-05-23)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 3aa9189a-0625-42ac-93cd-76ca06d4a879
---

## Эпик 9 — Drawing VLM Upgrade: ВЫПОЛНЕН (2026-05-23)

Коммиты: `20ef045` (Sprints 1–4), `f258460` (Sprint 5 + STEP + frontend + DEVPLAN)

**Why:** Пайплайн обходил AIRouter (нет policy enforcement), обрабатывал 1 страницу PDF, не поддерживал мультивидовой анализ. Производственные чертежи конфиденциальны.

### Sprints

**Sprint 1** ✅ — Foundation (AIRouter, VLM registry, DB models, 3 new endpoints)
- `schemas.py`: `AITask.DRAWING_ANALYSIS_VLM`, `ModelCapability.supports_multi_image`
- `model_registry.yaml`: 7 VLM (qwen3-vl:32b/8b, qwen3.5:27b, internvl3.5-76b, glm4.5v, gemma3:27b, gemini-2.5-pro), маршрут `drawing_analysis_vlm`
- `drawing_extractor.py`: AIRouter, 4 промпта (DETAIL/ASSEMBLY/SECTION/WELD), `_merge_multiview_results()`, мультивидовой анализ
- `db/models.py`: `Drawing.is_confidential`, новые enum, DrawingViewSection + DrawingAssemblyBOM таблицы
- Migration: `20260524_0002_drawing_multiview_vlm.py`

**Sprint 2** ✅ — Препроцессор
- `drawing_preprocessor.py`: CLAHE/deskew/view segmentation, multi-page PDF, ViewCrop/PreprocessedDrawing
- `drawing_analysis.py`: препроцессор интегрирован, allow_cloud/max_views/force_drawing_type
- 23 теста: `test_drawing_preprocessor.py`

**Sprint 3** ✅ — STEP/IGES + Assembly BOM
- `step_extractor.py`: pythonocc primary (BBox/faces/cylinders/volume), CARTESIAN_POINT fallback, shaft/plate/block, recommend_blank_from_geometry() с КИМ
- `assembly_extractor.py`: OpenCV BOM-детекция (ГОСТ 2.106), VLM, cv2.HoughCircles + pytesseract
- `scripts/step_to_views.py`: FreeCAD headless fallback
- `drawing_analysis.py`: extract_step_geometry() заменяет _parse_step_to_info_svg(), bounding_box_mm → Drawing.bounding_box

**Sprint 4** ✅ — Валидация + ТП-интеграция
- `drawing_validator.py`: entity coverage, dimension chains, Ra ГОСТ 2789 (R10), GD&T, auto-fix (Ra 1.5→1.6 etc.), confidence_score < 0.6 → needs_review
- `tp_generator.py`: `_is_internal_feature()`, internal-first scheduling, `recommend_blank(bounding_box_mm=...)`
- 20 тестов: `test_drawing_validator.py`
- Итого: 67 тестов drawing+technology, 0 регрессий

**Sprint 5** ✅ — VLM Eval script
- `scripts/eval_drawing_vlm.py`: precision/recall/F1, EVAL_MODELS=[qwen3-vl:8b, qwen3.5:27b, qwen3.6:35b], `--smoke` режим, PIL-синтетика

**Frontend** ✅
- `DrawingWorkspace.tsx`: 4 вкладки (Элементы/Виды/Спецификация/Валидация), диалог анализа, confidential badge
- `drawings-api.ts`: DrawingViewSection/AssemblyBOMItem/DrawingValidationReport, getViews/getAssemblyBOM/getValidation

### Топ VLM (май 2026) для чертежей
- Local: qwen3-vl:32b (DocVQA 96.5%) → qwen3.5:27b → qwen3.6:35b (в проекте)
- Cloud: claude-sonnet-4-6 (74% CAD accuracy), gemini-2.5-pro (1M ctx)

[[project_epic7_tech_process]]
