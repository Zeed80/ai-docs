---
name: project-vectorize-topology-b0b1b3-2026-07-12
description: B0+B1+B3 плана DXF CAD выполнены — topology-консолидация фрагментов + честный fragmentation-guard дали 29/29 файлов выше порога (recall 0.72→0.95); отказы заменены review-черновиком RECOGNITION_EMPTY
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнен первый блок очередности DXF_CAD_DEVELOPMENT_PLAN.md (коммиты a507dc6 план, 38820c6 код, 2026-07-12).

**Корневые причины «мусора» (B0, docs/vectorize-b0-diagnosis-2026-07-12.md):**
1. Оба распознавателя фрагментируют (медиана сегмента 6–14 px): нейросеть — по границам 64px-патчей, CV — на каждом узле скелета.
2. Fragmentation-guard в `arbitrate_recognition` сравнивал количества сущностей и выбирал CV с recall 0.62 вместо neural 0.98 — «фрагментация» путалась с «бо́льшим покрытием». Neural выбирался 4/29.
3. DWG-часть eval была мертва: dwg2dxf пишет слой 0 с цветом −7 (=off) → ezdxf рендерит пустоту; SORTENTSTABLE (код 331) валит и strict, и recover ezdxf 1.4.4. Фиксы в eval_vectorize.py: strip SORTENTSTABLE, thaw+abs(color), `draw_entities` вместо `draw_layout` (reorder крашится на битом redraw-order).

**Решение (B3):** `backend/app/ai/cad_recognize/topology.py` — consolidate_entities: слияние коллинеарных прогонов (union-find по spatial hash AABB, зазор ≤6px НЕ сваривает штриховые), пере-фиттинг цепочек коротких сегментов в дуги/окружности (Kåsa + проверка середин рёбер — прямоугольник на своей описанной окружности отсекается), слияние ко-циркулярных дуг (угловые интервалы с wraparound). Применяется к ОБОИМ выходам в arbitrate ДО скоринга. Guard теперь: только при `cv_score.ok` (полный порог), ratio по СОБСТВЕННЫМ сущностям neural до supplement.

**Результат на корпусах** (eval арбитражным путём): 29/29 проходят порог 0.85/0.85 (было 5/19 фото, 0/10 DWG); фото recall 0.72→0.95, DWG →0.95; neural выбирается 24/29. Артефакты: test-results/eval_vectorize_arbitrate_{tvf,cleanup}_20260712.json + vectorize-report-*-20260712/ (gitignored, side-by-side src/vec/diff PNG + index.html).

**B1:** каскад бинаризации + Sauvola (ximgproc) как последняя ступень; пустой арбитраж → НЕ отказ, а review-черновик: raster passthrough + рамка/текст + issue `RECOGNITION_EMPTY` (error — блокирует приёмку, исчезает при следующей revalidation после правок). Жёсткий отказ только при ink=0 или >0.85.

**Попутные находки:**
- `validate_ir` затирал pipeline-issues (NEURAL_UNAVAILABLE/RECOGNIZER_DISCREPANCY) — они добавлялись ДО validate_ir; перенесены ПОСЛЕ (их жизненный цикл — только revision 0, осознанно).
- `test_cad_assurance` был застарелым: пин schema_version==2 против SCHEMA_VERSION=3 (бамп CAD IR v3) — исправлен на сравнение с SCHEMA_VERSION.
- `test_to_drawing` флакает в ПОЛНОМ прогоне tests/ai (интерференция от agent-тестов, порядко-зависимая) — изолированно и в CAD-подмножестве стабильно зелёный, к vectorize-коду отношения не имеет.

**How to apply:** pytest в prod-образе нет — `docker exec infra-backend-1 pip install pytest pytest-asyncio` перед прогоном. Известные преэкзистирующие падения tests/ai (14): agent_role_dispatch×5, builtin_agent_config×2, router×3, secretary_flow, spec_table_fastpath×2, agent_max_steps. ВАЖНО: код в контейнеры копировался docker cp (эфемерно) — для продакшена нужен rebuild backend+celery-worker образов; на момент записи rebuild НЕ делался. Остаток B3: окружности с сильным джиттером хорд частично остаются дуговыми фрагментами (кандидат: curve-модель / Deep Sketch Vectorization). Следующий шаг плана — I1-I3 (самодостаточный /cad). [[project-neural-vectorizer-pivot-2026-07-11]] [[project-vectorize-quality-fixes-2026-07-11]]
