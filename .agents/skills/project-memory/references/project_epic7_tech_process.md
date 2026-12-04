---
name: epic7-tech-process
description: Эпик 7 полностью реализован — agent-driven ТП (технологический процесс) по ГОСТ ЕСТД. Все 8 задач завершены.
metadata: 
  node_type: memory
  type: project
  originSessionId: e231b3ed-aa73-4fdd-a7b0-c0cdf179e928
---

Эпик 7 «Agent-Driven Технологический Процесс» завершён (коммит после 7ec5331).

**Why:** Система разработки ТП (маршрутный + операционный по ГОСТ ЕСТД) с агентом «Света».

**Что реализовано:**

### Backend
- `backend/app/db/models.py` — 5 новых моделей: `DrawingTPLink`, `SurfaceMachiningSpec`, `BlankSpec`, `GostFormData`, `NormControlCheck`; расширены `ManufacturingProcessPlan` (tp_type, drawing_id, normcontrol_status, total_norm_minutes) и `ManufacturingOperation` (нормы времени, ГОСТ-коды)
- `backend/migrations/versions/20260520_0001_epic7_tech_process.py` — миграция Alembic
- `backend/app/ai/tp_generator.py` — полный pipeline: extract_tp_features → save_surface_specs → recommend_blank → draft_operations_from_surfaces → select_equipment → calculate_cutting_parameters → calculate_time_norms → generate_process_plan_from_drawing
- `backend/app/ai/normcontrol_agent.py` — 5 ГОСТ-чеккеров: 3.1102 (ESTD_GEN_*), 3.1118 (ESTD_MK_*), 3.1404 (ESTD_OK_*), 3.1107 (ESTD_RA_*), 3.1127 (ESTD_NC_*)
- `backend/app/tasks/tp_generation.py` — 9-шаговый Celery pipeline
- `backend/app/api/technology.py` — 9 новых endpoints: generate-from-drawing, analyze-surfaces, select-equipment, calculate-cutting-params, normcontrol, normcontrol/{id}/resolve, blank-spec, surface-specs, export-gost
- `backend/app/services/gost_forms.py` — GostFormRenderer: МК (ГОСТ 3.1118) + ОК (ГОСТ 3.1404) + full package XLSX
- `backend/app/ai/orchestrator.py` — роль "technologist" + routing по ключевым словам

### AiAgent
- `aiagent/skills/_registry.yml` — 10 новых tech.* skills
- `aiagent/scenarios/tp_from_drawing.yml` — Сценарий 9 (7 шагов + approval gate)

### Frontend
- `frontend/app/technology/page.tsx` — кнопка «Создать из чертежа», колонка НК
- `frontend/app/technology/[id]/page.tsx` — 5 вкладок (Маршрут/Операции/Поверхности/Нормоконтроль/Формы ГОСТ)
- `frontend/app/technology/[id]/review/page.tsx` — двухпанельный редактор ТП с polling генерации
- `frontend/app/technology/new/page.tsx` — мастер создания ТП (3 шага), поддержка ?drawing_id=
- Компоненты: TechProcessEditor, NormControlPanel, BlankSpecCard, SurfaceSpecTable, GostFormsExporter
- `frontend/components/drawings/DrawingWorkspace.tsx` — кнопка «Создать ТП» (только для analyzed)

### Tests (63 теста, все проходят)
- `test_tp_generator.py` — 22 теста (material_group, surface_to_method, cutting_params, time_norms, recommend_blank)
- `test_normcontrol_agent.py` — 22 теста (по одному на каждый check_code ESTD_*)
- `test_gost_forms.py` — 9 тестов (МК/ОК XLSX, full package)
- `test_scenario_tp_from_drawing.py` — 8 тестов (YAML структура, happy path, normcontrol failure)

**Исправленный баг:** `_material_group("сталь 20")` ошибочно возвращал "aluminum" из-за подстроки "ал" в "сталь". Исправлено: используются более специфичные паттерны ("алюм", "ад3", "амг" вместо "ал").

**How to apply:** При продолжении работы с ТП — все новые endpoints находятся в `technology.py`, AI-логика в `tp_generator.py` и `normcontrol_agent.py`. Сценарий 9 требует AIAGENT_ROOT env var для корректной загрузки в тестах.
