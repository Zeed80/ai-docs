---
name: knowledge-search
description: "Поиск по базе знаний: память, граф связей (поставщик↔счёт↔аномалия), похожие документы, источники, обслуживание индексов"
---
# Поиск по базе знаний

## Порядок выбора инструмента
1. **`memory` `action=query`** — основной гибридный RAG (вектор + FTS + реранкер + граф): возвращает `evidence_pack`, факты `session`/`project`/`global` и связи (`include_graph=true`). Параметры: `query`, `session_id`, `scope`, `document_id`, `node_types`, `limit`.
2. **`documents` `action=search`** — точный поиск по имени файла, чанкам и извлечённым/исправленным полям (`query`, `filters: {doc_type, status, date_from, date_to}`).
3. **`search` `action=hybrid`** — гибридный (RRF вектор + FTS) поиск по документам; **`search` `action=similar`** — похожие документы/счета по вектору.
4. **Детали и чтение конкретного документа**:
   - `documents` `action=get` — извлечённые поля, уверенности и ссылки.
   - `documents` `action=read` — чтение исходного текста (поддерживает `filters: {page, page_from, page_to, offset, limit}` и `query` для быстрого перехода к нужному фрагменту в длинном PDF).
   - `documents` `action=processing_status` — статус шагов пайплайна и точная причина, почему документ стоит на проверке (`low_confidence_significant`, `auto_verify_reason`).
5. **Граф связей (документ ↔ счёт ↔ поставщик ↔ договор ↔ аномалия ↔ чертёж)**:
   - По конкретному документу: `documents` `action=dependencies` (`document_id`, `filters: {depth, edge_type}`).
   - По произвольной сущности: сначала `memory` `action=find_nodes` (`q` или `entity_type`+`entity_id`) → получить `node_id`, затем `memory` `action=neighborhood` (`node_id`, `depth`, `edge_type`) или `memory` `action=path` (`source_node_id`, `target_node_id`).
6. **`memory` `action=source_list`/`source_discover`/`source_propose`** — реестр веб-источников.
7. **Если во внутренней базе знаний и документах сведений нет**, а вопрос касается характеристик оборудования, ГОСТов, производителей, аналогов или рыночных цен — переходи к поиску в интернете (`procedures.read("web-research")`).

Связи ищи сами, не спрашивая разрешения. Больше 2–3 узлов или связей — таблицей
на Рабочий стол (`workspace` `action=general`), в чате — итог.

## Правила
- Мало результатов — ещё одна формулировка или другой инструмент; после двух
  попыток — «не найдено».
- У каждого факта — источник (документ, счёт, сущность); у старых фактов — дата.
- Уверенность факта ниже 0,8 — назови её.

## Обслуживание
- `memory` `action=reindex` — перестроить граф документа.
- `memory` `action=embeddings_stats` — состояние векторных индексов.
- `memory` `action=promote` — предложить факт в project-память; утверждает человек.
