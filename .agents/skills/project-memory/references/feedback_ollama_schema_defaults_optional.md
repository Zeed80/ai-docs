---
name: feedback-ollama-schema-defaults-optional
description: Pydantic-схема с полями по умолчанию не даёт required — грамматика Ollama позволяет модели отдать 2–3 поля; turn router неделями работал на confidence=0.0 и пустых рекомендациях
metadata:
  type: feedback
---

`Model.model_json_schema()` не включает в `required` поля со значениями по
умолчанию. Ollama `format=<schema>` строит грамматику по схеме, и локальная
модель законно останавливается после первых полей; Pydantic молча заполняет
остальное умолчаниями. Живьём 2026-10-05: каждое решение turn router —
`{"intent","role","workspace_canvas_id"}`, `confidence=0.0`, `recommended=[]`,
роль почти случайна, `specialist` → «Модель планирования недоступна».
Исправлено `839f0ed4` (`strictify_schema(inline_schema_defs(...))` через
`metadata["json_schema"]` только для router).

**Why:** дефект не виден ни в unit-тестах (фейковые ответы полные), ни в логах
(валидация проходит) — только по распределению значений в живых решениях.

**How to apply:** для структурного вывода локальной модели, где важны все поля,
передавать строгую схему; при подозрении — сравнить сырой ответ с обычной и
строгой схемой на 3 живых запросах. Глобально для всех Ollama-вызовов НЕ
включено (CAD-чтение со своими гейтами); у `OrchestratorPlan` тот же изъян.
Связано: [[project-partial-migration-0003-2026-10-05]], [[feedback-silent-losses-are-the-expensive-bugs]].
