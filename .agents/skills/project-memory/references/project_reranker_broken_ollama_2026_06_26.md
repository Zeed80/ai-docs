---
name: project_reranker_broken_ollama_2026_06_26
description: Reranker qwen3-reranker-8b на Ollama 0.30.6 нерабочий (нули/нет generate); reranking теперь skip-on-degenerate
metadata: 
  node_type: memory
  type: project
  originSessionId: c3a8ff08-49ae-47e7-964f-1045b1302f59
---

Live-проверка на проде (2026-06-26): **рабочего reranker на Ollama 0.30.6 здесь нет**.
- `Krakekai/qwen3-reranker-8b` → `/api/generate` отвечает `"does not support generate"` (capabilities `['tools','thinking','embedding']`, нет `completion`); `/api/embed` возвращает **4096 нулей** на любой вход → bi-encoder косинус давал 0.5 на всё.
- `qllama/bge-reranker-v2-m3:f16` (capability `completion`) крашит llama-server: `GGML_ASSERT(n_outputs_max <= cparams.n_outputs_max)`.

Последствие старого кода: дефолтный `reranker_model=local_reranker_ollama` + `max(rrf_score, 0.5)` в `_try_rerank_hits` (memory.py) **портил** ранжирование — поднимал все топ-30 хитов до ≥0.5, схлопывая порядок RRF.

Фикс (этот коммит):
- `backend/app/ai/providers/ollama.py::rerank` — capability-детект через `/api/show` (cache `_GENERATE_CAP_CACHE`): generate-путь (Qwen3-Reranker yes/no template + logprobs softmax, `_score_from_logprobs`) только если модель умеет `completion`; иначе embed. `_rerank_via_embed` возвращает `[]` при нулевом query-векторе (`_has_signal`).
- `backend/app/api/memory.py::_try_rerank_hits` — guard: пропускать пустые/вырожденные (max-min<1e-6) скоры, не трогая RRF.

**Решение (та же сессия):** reranker = **LLM-as-reranker** на `gemma4_e2b_ollama` через generate+logprobs yes/no (Ollama 0.30.6 отдаёт logprobs на /api/generate; P(yes) rel=0.9999 vs irr=1e-7, ~0.3с прогретая, 3.5GB co-resident с worker). `_rerank_via_generate` теперь универсальный промпт релевантности (raw=false, think=false, bounded concurrency 8), не Qwen3-ChatML. Дефолт `reranker_model=gemma4_e2b_ollama` (ai_settings.py), route `reranking` → text-модальность, fallback gemma→qwen3.5:9b.

**Чистка vector-индекса (P1-B):** активная коллекция `documents__qwen3_embedding_8b_ollama__4096_cosine` была засорена — 1578 из 2038 точек (77%) сироты от переобработок (удалённые доки/чанки → memory.search мог их выдавать). Очищено точечно (payload doc_id/content_id ∉ БД) → 460 валидных (308 чанков + 152 doc-level). Эмбеддинг-апгрейд на 4096 уже был проиндексирован, отдельный реиндекс не нужен.

Live rerank scores [1,0,0], hits помечены `+rerank`. Чтобы вернуть dedicated cross-encoder — нужен рабочий GGUF/рантайм (llama.cpp `--reranking`). См. [[project_rag_improvements_2026_06_14]].

**Аудит памяти (та же сессия), ещё поломки:**
- **Evidence-спаны не индексировались**: 155 `MemoryEmbeddingRecord(evidence_span)` висели `queued`, 0 в Qdrant, хотя `_search_vector_memory` ищет content_type `evidence_span`. + 204 chunk-записи помечены queued, хотя реально в Qdrant (embed_document индексирует напрямую, не трогая record.status). Запустил `index_active_memory_embeddings(statuses=[queued,stale],limit=1000)` → 359 indexed, 0 failed. Итог Qdrant: 152 doc-level + 308 chunk + 155 evidence_span = 615, все записи `indexed`.

**Spec-таблицы (коммит `ea7efca`), 2 поломки desktop-флоу, найдены live:**
1. `group_by` только кластеризовал, не агрегировал → добавлен `_execute_grouped` (одна строка на группу: string_agg(distinct) для текста, sum для чисел; `_base_stmt(select_cols=)`; `_AGG_SKIP_COLUMNS` invoices.items_list/items_count → fallback в кластер).
2. «добавь X» (contains) к существующему `smart`-фильтру давал AND→0 строк. Фикс: smart-условия кладутся в OR-bucket `primary_text_field` вместе с contains → union (фрезы OR резцы). См. [[project_spec_tables]].

Прод-стек: образы пересобраны, `infra/` compose, prod-оверлей. Юнит: 43 passed.
