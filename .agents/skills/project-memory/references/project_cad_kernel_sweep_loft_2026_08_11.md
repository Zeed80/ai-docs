---
name: project_cad_kernel_sweep_loft_2026_08_11
description: "Фаза 2.4 (real sweep + general mixed-section loft) закрыта, 2 реальных бага в OCC-обёртках найдены и починены живьём"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T03:40:37.952Z
---

Продолжение [[project_cad_kernel_multibody_sketch_2026_08_11]]. Фаза 2.4 роадмапа [[project_cad_universal_geometry_roadmap_2026_08_10]] закрыта 2026-08-11, коммит 28d19ae → main, backend+celery+cad-kernel пересобраны/передеплоены.

**Что сделано**: `_loft_base` обобщён — секция теперь `{z, diameter_mm}` (было) ИЛИ `{z, sketch_profile}` (переиспользует Ф2.2 line/arc чейн — круг-в-квадрат переход теперь ОДНА фича). Новый base kind `sweep` — профиль (circle/sketch) выдавлен вдоль реального 3D-пути (`Part.Wire.makePipeShell`). Отрефакторено `_sketch_wire`/`_sketch_face` (чистые, переиспользуются base/tool/loft-секцией/sweep-профилем).

**2 реальных бага пойманы живой проверкой** (эфемерная копия cad-kernel, порт 18092, НЕ прод):
1. `zip(points, points[1:], strict=True)` — `strict=True` на намеренно смещённой consecutive-pairs паре ВСЕГДА кидает ValueError → 500 вместо чистого 422. Убрал strict.
2. `makePipeShell`'s дефолт `transition=0` ("Transformed") молча ТЕРЯЕТ целую ногу материала на резком изгибе пути — прямая+90°-поворот труба измерила ТОЧНО объём одной ноги, не обеих. `transition=1` (mitered corners) даёт точное совпадение через изгиб. Это НЕОЧЕВИДНЫЙ баг FreeCAD/OCC — стоит помнить при любом будущем использовании makePipeShell.

**ГОЧА**: sweep needs `z_from_material_end` — ОТДЕЛЬНЫЙ флаг от `axis_centred`/`footprint_axis_centred` (материал sweep кончается где кончается путь, не 0..depth_mm как extrude; но footprint — bounding-circle-от-bbox-углов как у sketch, не symmetric-about-origin как у revolve/loft).

**Осознанный scope cut**: НЕТ backend/cad_solid.py ридер-интеграции для loft/sweep (в отличие от 2.1-2.3, где я переиспользовал УЖЕ читаемые, но отбрасываемые поля спеки) — путь/секции для sweep/loft НЕТ НИГДЕ в EngineeringDrawingSpec, придумывать новую поверхность спеки без реального ридера/VLM-промпта было бы спекуляцией. Ядро готово и живо-проверено; ридер — будущая работа (тот же паттерн что features_shown в Фазе 1).

Дальше: 2.5 (паттерны/draft/rib), 2.6 (перенос источника фич-дерева на EMG-граф), 2.7 (листовой металл), затем Фаза 3 (3D-редактор).
