---
name: project_vectorizer_finetune_b7_2026_07_17
description: "B7: инфраструктура fine-tune векторизатора готова; первый кандидат ЧЕСТНО отклонён гейтом (val-loss своей синтетики НЕ коррелирует с реальным качеством)"
metadata:
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

B7 (2026-07-17): `tools/vectorizer-finetune/` — полный воспроизводимый цикл дообучения line-модели Deep Vectorization (вся команда в README).

**Ключевые факты об устройстве модели/сервиса** (infra/technical-vectorizer):
- Патчи 64×64, шаг 64; вход 3 канала: инвертированный ink, xs*mask, ys*mask (`serve._preprocess_patches`); выход [N,10,6] = (x1,y1,x2,y2,width,confidence)/64 (инференс умножает на 64).
- Таргет-формат обучения: PreprocessedDataset (meta.pkl + float32 LE storage images [N,3,64,64] + targets [N,10,6]); PT_LINE repr_len=5+1.
- Vendored train_vectorization.py требует SESYD-layout — НЕ использовать; finetune.py = свой компактный loop (greedy-matched L1 по ближайшему реальному таргету с обоими порядками концов + BCE на confidence).
- **CUDA в контейнере недоступна**: torch 1.7.1/cu110 не поддерживает sm_86 (RTX 3090) — инференс и обучение на CPU; модель компактная: 3 эпохи × 8.7k патчей ≈ 3 мин.
- Чекпоинт: named volume technical_vectorizer_models:/models:ro; ключи state_dict мигрируются (hidden.transformer → hidden.decoder.transformer).
- dwg2dxf SORTENTSTABLE (код 331) валит ezdxf — стрип как в eval_vectorize.

**Гейт-процедура** (обязательна): кандидат-сервис `docker run --network infra_app -v <dir>:/models:ro -e TECHNICAL_VECTORIZER_CHECKPOINT=... infra-technical-vectorizer:latest` + `docker exec -e TECHNICAL_VECTORIZER_URL=http://vectorizer-candidate:8091 infra-backend-1 ... eval_vectorize.py --recognizer neural`.

**РЕЗУЛЬТАТ ЭКСПЕРИМЕНТА — ОТКЛОНЁН**: датасет 8684 патча из 10 DWG ×4 деградации; val-loss своей синтетики 6.54→0.76, НО реальный корпус: photos recall 0.863→0.836, precision 0.933→0.915, coverage_ok 0.737→0.526, fragmentation 1.63→2.16, duplicates ×4.6. Катастрофическое забывание (узкий корпус арх. чертежей + суррогатный loss). **УРОК: val-loss на своей же синтетике НЕ коррелирует с реальным качеством — ранняя остановка только ПО ГЕЙТУ.** Прод-чекпоинт сохранён.

**Следующие шаги по отдаче**: (1) реальные пары из принятых правок B5 (реальный ink с фото + человеческая геометрия) — устраняет разрыв домена; (2) replay-микс со старым распределением 1:3; (3) lr 1e-6/меньше шагов; (4) шире вариативность деградации. [[project_neural_vectorizer_pivot_2026_07_11]] [[project_vectorize_real_usability_2026_07_13]]
