---
name: project-neural-vectorizer-pivot-2026-07-11
description: Найдено архитектурное расхождение с ТЗ (Drawing2CAD — не тот инструмент для растр→вектор); zero-shot spike с Deep Vectorization of Technical Drawings дал решительный выигрыш recall на 3/3 живых файлах
metadata: 
  node_type: memory
  type: project
  originSessionId: 1abae998-8261-499d-a6b8-2fedec501819
---

Пользователь пожаловался, что оцифровка «работает как обычная трассировка» и нейросеть не используется. Расследование дало 2 находки:

1. **Инфраструктурный разрыв** (исправлено): `cad-vectorizer` требует `--profile cad-vectorizer`, ни одна команда деплоя за сессию его не передавала — сервис физически не запускался, чекпойнт `best.pt` (обучен Ф3.3, лежит в `cad-dataset-out/checkpoints/`) не был в volume. Поднят вручную.

2. **Архитектурное расхождение с ТЗ** (главная находка): текущая модель Ф3 (`infra/cad-vectorizer`) скопировала **Drawing2CAD** — а тот принимает ВЕКТОРНЫЙ вход (SVG) и генерирует CAD-последовательности, это инструмент для «уже оцифрованный чертёж → семантика», не для «фото → вектор». Сам `deep-research-report.md` (исходный ресёрч этого плана) для задачи «оцифровка сканов» прямо рекомендует другой класс архитектур: **Deep Vectorization of Technical Drawings, Deep Line Drawing Vectorization** (детекция примитивов + топологическая реконструкция, НЕ seq2seq). Это объясняет и катастрофический провал обобщения кастомной модели на реальных фото (recall 0.0003, Ф3.5) — она в принципе не та архитектура для этой задачи, плюс обучена ТОЛЬКО на синтетике (ноль реальных фото в трейне).

**Проверка (WebSearch+gh api, 2026-07-11)**: вопреки более ранним записям в плане ("весов нет"), у Deep Vectorization of Technical Drawings ЕСТЬ официальный код (github.com/Vahe1994/Deep-Vectorization-of-Technical-Drawings, MPL-2.0) И готовые предобученные веса (line+curve, на Yandex Disk — гугл-диск зеркало форка не резолвилось). Deep Sketch Vectorization (MIT, HuggingFace веса) — тоже реальный кандидат, не тестировался (spike на первом кандидате уже решительно успешен).

**Zero-shot spike (без дообучения) — решительный результат**, [[project_vectorize_quality_fixes_2026_07_11]] тот же `score_coverage`, те же живые файлы:
- `detal_126.png`: CV recall 0.7433/prec 0.9917 → **neural recall 0.9787/prec 0.9579**
- `IMG20250602114212.jpg`: CV 0.8206/1.0 → **neural 0.8947/0.9360**
- `IMG_8339.JPG` (специально "ужасный"): CV 0.8516/1.0 → **neural 0.8900/0.9243**

Выигрыш recall +3.8…+23.5 пунктов на ВСЕХ 3 файлах разной сложности, ценой умеренной просадки precision (−4…−6 пунктов). ~4с инференс на RTX 3090. Модель patch-based (64×64, ResNet18+Transformer, DETR-style fixed-slot detection, НЕ автогрессивная) — архитектурно принципиально другая от кастомной seq2seq.

**Why**: пользователь прямо связал «плохие результаты» с «нейросеть не используется» и потребовал разобраться, где отошли от ТЗ — находка подтвердила подозрение эмпирически, не просто теоретически.

**Curve-модель проверена и осознанно НЕ включена**: предсказывает квадратичные Безье, попутно дублирует прямые линии (не только окружности) — комбинированный результат (line+curve) ХУЖЕ по порогу `.ok`, чем одна line-модель (precision 0.79 vs 0.96). Окружности/дуги остаются на CV.

**Этап 2а (интеграция) ЗАВЕРШЁН (2026-07-11)**: `infra/technical-vectorizer` (вендорит `Deep-vectorization-PR` под `vendor/`, LICENSE сохранён, свой `serve.py`, свой Dockerfile на `pytorch/pytorch:1.7.1-cuda11.0-cudnn8-devel`), новый клиент `backend/app/ai/cad_recognize/technical_vectorizer.py`, `NeuralRecognizer`→`TechnicalVectorizerRecognizer` в `cad_trace.py`+`eval_vectorize.py`, docker-compose профиль `technical-vectorizer`, volume `technical_vectorizer_models`. 5 новых тестов зелёные.

**Финальный живой прогон через РЕАЛЬНЫЙ production-путь** (`cad_trace._run()`, реальная БД/MinIO/DXF-рендер, owner_sub="livecheck", 5 генераций оставлены в БД для визуальной проверки в Studio UI):

| Файл | recall/precision | recognizer_used |
|---|---|---|
| IMG20250602111842.jpg | 0.936/0.924 | neural+cv (расхождение) |
| IMG20250602114212.jpg | 0.895/0.934 | neural |
| IMG_8339.JPG | 0.891/0.922 | neural+cv |
| detal_126.png | 0.979/0.946 | neural |
| План на отм. 0.000.png | 0.873/0.869 | neural+cv |

**Все 5/5 файлов проходят порог качества** (было 2/5 полных отказов в начале сессии → 3/5 после CV-фиксов этого же дня → 5/5 сейчас). `neural+cv` на 3 файлах — арбитраж честно флагует расхождение (`RECOGNIZER_DISCREPANCY`), не выбирает молча.

**How to apply**: ссылки на чекпойнты — `infra/technical-vectorizer/README-checkpoint.md` (line: `https://disk.yandex.ru/d/FKJuMvNJuy-K9g`). Docker-сборка: обязательно `rm -f /etc/apt/sources.list.d/cuda*.list` перед apt-get (просроченный GPG-ключ образа nvidia/cuda 2020 года), `numpy==1.21.6` явно (иначе ABI-конфликт с scipy/scikit-image), chamferdist НЕ нужен для инференса (только training loss). Старый `infra/cad-vectorizer`/`neural.py` НЕ удалены — код рабочий, просто больше не используется в арбитраже; кандидат на списание в будущем.

**Регрессия `tests/ai+api+scripts` подтверждена чистой**: 691 passed/21 skipped/16 failed → 1 новый нашёлся и исправлен (`test_cad_trace_run_end_to_end` жёстко ожидал `recognizer_used=="cv"`, не мокая сеть — раньше "случайно" получал CV т.к. старая модель проваливала coverage даже на синтетике, теперь настоящий сервис реально конкурирует; тест теперь явно мокает `TechnicalVectorizerRecognizer.recognize→None`, детерминированно проверяя исходное намерение — CV-плюмбинг). Остальные 15 падений — те же самые известные несвязанные (agent_role_dispatch/builtin_agent_config/router/secretary_flow/spec_table_fastpath/agent_max_steps/lora_training gate). Не закоммичено на момент записи — ждёт явного запроса пользователя.
