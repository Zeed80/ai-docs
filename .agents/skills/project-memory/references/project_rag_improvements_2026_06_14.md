---
name: rag-improvements-rrf-contextual
description: "RAG-апгрейд retrieval памяти: RRF fusion, ts_rank_cd, retrieval gate, Contextual Retrieval"
metadata: 
  node_type: memory
  type: project
  originSessionId: 94ab274e-0310-4dbb-809c-085fb4c968ac
---

Улучшение hybrid-retrieval агента (2026-06-14). 4 изменения, все на живом проде.

**Why:** Старый fusion складывал сырые скоры несовместимых шкал (cosine vs term-overlap); лексика считалась примитивным term-overlap; RAG звался на каждом ходе включая structured-вопросы; чанки теряли контекст документа при тысячах файлов.

## 1. RRF fusion (`backend/app/api/memory.py`)
- `_rrf_fuse()` заменил `_rank_memory_hits`/`_rank_memory_hit` (weighted sum удалён)
- Reciprocal Rank Fusion: score = Σ weight/(k+rank) по веткам text/vector/graph
- k=60 (`MEMORY_RRF_K`), веса text=1.0/vector=1.0/graph=0.5 (env `MEMORY_RRF_*_WEIGHT`)
- Нормализация max→1.0 для совместимости с reranker (0-1) и boost'ами
- Удалены `_TEXT_WEIGHT/_VECTOR_WEIGHT/_GRAPH_WEIGHT`

## 2. ts_rank_cd вместо term-overlap (`memory.py`)
- `_fts_rank(column, query)` — настоящий лексический ранг Postgres (вернёт None на SQLite → fallback `_simple_score`)
- `_search_sql_memory` (chunk/evidence/chat) и `_search_graph_nodes` ранжируют по ts_rank_cd
- Для RRF важен только порядок, не абсолют

## 3. Retrieval gate (скорость + чистота контекста)
- `routes.yml`: новая секция `retrieval_content_markers` (о чём, напомни, найди похож, почему…)
- `route_table.needs_document_retrieval(text)`: workspace/flow без content-маркеров → skip RAG; content-маркеры всегда форсят retrieve
- `agent_loop._append_memory_context` зовёт gate перед memory.search → экономит vector+reranker round-trip на structured-вопросах

## 4. Contextual Retrieval (recall на тысячах документов)
- Новое поле `DocumentChunk.context_prefix` (TEXT, nullable; ALTER TABLE на проде сделан)
- `memory_builder.build_chunk_context(document, *, text, extra_meta)` — ДЕТЕРМИНИРОВАННЫЙ префикс (тип+поставщик+№+дата+сумма / для писем тема / fallback имя файла). БЕЗ LLM-вызова на чанк → реиндекс тысяч документов дёшев
- Билдеры (`build_document_memory_async/sync`) принимают `context_meta`; `extraction.py:2080` передаёт поля из Invoice (supplier.name/number/date/total)
- Эмбеддинг (`tasks/embedding.py` + `memory._embedding_record_text`): вектор по `f"{prefix}\n\n{text}"`, лексический FTS — по `text` (префикс не зашумляет)
- Backfill сделан: 304 чанка/153 документа получили prefix + реиндекс векторов (qwen3_embedding_8b)

## Результат
- memory.search теперь даёт хиты `sql+vector+rerank` (все 3 ветки сливаются через RRF)
- recall вырос (~40 → 84 на запросе по поставщику)
- 33 passed/3 skipped (test_memory_api, test_graph_memory, test_text_search, test_capability_router)
- test_graph_memory: `test_memory_rrf_fusion_favours_multi_branch_agreement` заменил weighted-sum тест

Связано с [[context-architecture-thin-fat]] (тонкий контекст).
