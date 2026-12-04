---
name: project_vectorize_semantics_b2_b6_2026_07_13
description: "B2 (семантика чертежа — типы линий, размеры) + B6 (review UX) плана DXF CAD выполнены, задеплоены на прод, проверены живьём"
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнены B2 и B6 из DXF_CAD_DEVELOPMENT_PLAN.md (коммиты 71996e0 код, 0326b59 план; 2026-07-13). Продолжение [[project_vectorize_topology_b0b1b3_2026_07_12]] и [[project_cad_section_i1_i3_2026_07_12]].

**B2 — семантика:**
- Классификация типов линий: `topology._recognize_dash_patterns` — второй проход после консолидации фрагментов, распознаёт РЕГУЛЯРНЫЕ ряды коллинеарных штрихов (gap-tolerance 22px vs 6px у обычного слияния, чтобы не сваривать штриховые) → `hidden` (штриховая, равномерные штрихи) / `axis` (штрихпунктирная, чередование длинных и коротких без двух коротких подряд). Нерегулярный разрыв (проём в стене) остаётся отдельными контурами (guard: max(gaps) > 3*median → не паттерн). Merge в один Segment с корректным line_class — паттерн живёт в line_class, рендер/DXF рисуют сами.
- Реконструкция размеров: новый `backend/app/ai/cad_recognize/dimensions.py`. Числовая OCR-метка (regex + guard `alphas <= digits+1` отсекает мусор типа `Fa3pa0`; Ø/R/M-префиксы → kind diameter/radial) паруется с размерной линией по ПЕРПЕНДИКУЛЯРНОЙ дистанции точка-отрезок + проекция в пролёт (не по midpoint). ВАЖНО: нейросеть маркирует ВСЕ сегменты width_class="main", поэтому фильтр не по width — короткие (<0.3*min_side) main-сегменты тоже кандидаты, длинные контуры никогда не поглощаются. Расхождение value_mm vs измеренная длина (при известном масштабе) → conf 0.4 (review), совпадение → 0.85. Всё inferred → в очередь review. Вызывается в `cad_trace._run` Stage 5.4 перед сборкой IR; coverage-рескор использует geometry вместо arbitration.entities.
- Живой прогон detal_126 через реальный воркер: 4 размера построены и в DXF (entity types dimension:4), покрытие 0.98 без регрессии.

**B6 — review UX:**
- Слайдер прозрачности исходного растра (`sourceOpacity` state, `<image opacity>`), проверено живьём — виден рядом с «показать исходник».
- `set_sheet_format` PATCH-op (image_generation.py): вычисляет мм/px из ГОСТ-формата и pixel-span рамки `ir.sheet.frame_px` (новое поле SheetInfo, заполняется в cad_trace через cv2.boundingRect(frame_quad)); fallback на полный лист. Кнопки A4..A0 в шапке редактора, показываются ТОЛЬКО при неизвестном масштабе. origin="review".

**Тесты:** 135 CAD-тестов зелёные (test_cad_topology +dash, test_cad_dimensions новый 18, test_cad_ir_api +set_sheet_format, обновлён test_cad_neural_arbitration — discrepancy-тест теперь через дубли окружностей, т.к. dash-recognition съедал прежние dash-сегменты).

**Гоча:** livecheck-харнесс создаёт gen с owner_sub="livecheck" — НЕ виден claude@test.com в браузере (404 "Не найдено"); для браузерной проверки открывать claude-owned drawings из /cad. `cad_ir_store.load_ir(revision)` — 1 аргумент (ревизия), не (db, gen, rev).

**Осталось по разделу B:** B2 хвост (стрелки/выnoсные как примитивы, штриховка как паттерн угол/шаг, symbols); B6 хвост (bulk confirm/delete рамкой в review); B4 (entity-level метрики), B5/B7 (active learning + дообучение), B1 хвост (dewarp/DPI). Следующее по очередности плана: E2 (UI проекций инженерной ревизии — backend готов) или C2-C4 (ЕСКД-профиль/штамп/аннотации).
