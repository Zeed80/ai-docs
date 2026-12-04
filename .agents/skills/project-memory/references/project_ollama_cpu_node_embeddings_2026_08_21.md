---
name: project-ollama-cpu-node-embeddings-2026-08-21
description: CPU-узел Ollama для эмбеддингов/реранка, выбор узла в GUI, миграция коллекций на 2560 измерений
metadata:
  type: project
---

2026-08-21. Эмбеддинги переведены на отдельный CPU-узел Ollama (контейнер `ollama-cpu` в
docker-compose: без device reservation, `CUDA_VISIBLE_DEVICES=""`, общий с хостом каталог
моделей `/home/ollama-models/gpu/models`). Причина: у хостовой Ollama `OLLAMA_MAX_LOADED_MODELS=1`,
поэтому любой `/api/embed` требовал выгрузить 27B-reasoning и **висел даже при простаивающей GPU**
(curl: `/api/tags` 0.7 мс, `/api/chat` 0.47 с, `/api/embed` — молчит 90 с).

Модели: embedding — `qwen3-embedding:4b-q8_0` (2560 изм., 154 мс/текст на Zen 5; Q4_K_M давал
130 мс, но векторы Q4 и Q8 расходятся на косинус 0.973-0.983 — на близких артикулах это может
переставить соседей), 
rerank — `dengcao/Qwen3-Reranker-4B:Q8_0` (0.996 / 0.025 / 0.0 на живой проверке).
**ГОЧА:** `dengcao/Qwen3-Embedding-4B:Q8_0` НЕ годится — `ollama show` даёт
`Capabilities: tools, completion` без `embedding`, llama-server стартует без `--embeddings`,
`/api/embed` → 501. Официальная сборка из библиотеки Ollama работает.

Многоузловой режим бэкенд умел и раньше (`provider_instances`, `select_instance`,
`PATCH /api/providers/models/{key}/preferred-instance`) — не хватало UI: добавлен селектор
«Узел: авто / ollama (default) / ollama-cpu» на карточке модели в `/settings/models`.

**Why:** GPU (RTX 3090 24 ГБ) занята 27B-моделью на 21.3 ГБ; встроенная графика Ryzen 9 9900X
(Granite Ridge, 2 CU) для инференса бесполезна — ~1 TFLOPS против ~35, та же системная память,
ROCm/Ollama её штатно не поддерживают. CPU с AVX-512 быстрее и без возни.

**ГОЧА 2:** имя коллекции = model_key + размерность, БЕЗ квантования. Подмена сборки (Q4→Q8) при том
же model_key молча смешивает несравнимые векторы в одном пространстве — после смены квантования
переиндексация обязательна.

**How to apply:** смена embedding-модели меняет размерность и ломает векторные хранилища молча.
Одна операция чинит всё: `POST /api/ai/vector-reindex` (документы, tool_catalog,
триггеры рецептов и коннекторов). Коллекции с именем модели создаются заново автоматически;
`tool_catalog`/`drawings`/`drawing_features` — фиксированные имена, пересоздаются только при
`recreate_on_mismatch=True`. Живая миграция: каталог 1046 записей на 2560 изм. за 261 с,
память документов — 472 точки. См. [[feedback-silent-losses-are-the-expensive-bugs]].
