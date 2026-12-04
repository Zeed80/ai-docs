---
name: e2e-drawing-pipeline
description: "E2E тест пайплайна чертёж→ТП на живом стэке — 14/14 passed, фиксы feature extraction (2026-05-24)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 3aa9189a-0625-42ac-93cd-76ca06d4a879
---

E2E тест `backend/tests/test_e2e_drawing_to_tp.py` — 14 passed (~8 min) на живом Docker стэке.

**Зафиксированные баги и фиксы (сессия 1 — коммиты 12f5d7a, 6cc04cc):**

1. **ImportError `get_text_embedding`** — в `drawing_analysis.py` и `tool_catalog.py` была опечатка в импорте.
2. **Celery soft time limit 300s** — увеличено до `soft_time_limit=720, time_limit=780`.
3. **SVG экспорт ezdxf** — API изменился: `SVGBackend(out)` → `SVGBackend() + get_string(page=Page(420, 297, Units.mm))`.
4. **DXF парсинг** — генерировать через `ezdxf.new('R2010')` API.
5. **DELETE drawing FK violation** — `manufacturing_process_plans.drawing_id` FK блокировала удаление. Fix: `UPDATE ... SET drawing_id=NULL` перед DELETE.
6. **Excel export MergedCell** — Fix: `get_column_letter(i)` из openpyxl.utils.
7. **API ключ `metadata` vs `metadata_`** — API plan возвращает `metadata`.

**Зафиксированные баги и фиксы (сессия 2 — коммит b7d0b27): Feature Extraction**

8. **VLM возвращал 0 features** — root cause: системный промпт (JSON-схема) не передавался в AIRequest. Без него модель не знала формат вывода.
   Fix: добавить `ChatMessage(role="system", content=DRAWING_ANALYSIS_SYSTEM_PROMPT)` в `_extract_via_router()`.

9. **Ollama `format="json"` вызывает пустой ответ** — qwen3.6:35b возвращает `"response": ""` при `format="json"` в `/api/generate`. JSON контролируется через system prompt.
   Fix: убрать `format="json"` из `vision()` в ollama.py.

10. **qwen3.6:35b через `/api/chat` возвращает пустой ответ** — модель работает только через `/api/generate` для изображений.
    Fix: оставить `/api/generate` но добавить `system` поле.

11. **`<think>...</think>` теги qwen3** — модель выводит thinking-блоки перед JSON. `_parse_json_response` не очищал их → JSON парсинг падал.
    Fix: `re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)`.

12. **`is_internal` не поле модели SurfaceMachiningSpec** → `tp_generator.py` строка 263 падала при сохранении. Fix: белый список колонок в `save_surface_specs()`.

13. **`surface_machining_specs.drawing_feature_id` FK NO ACTION** — блокировала DELETE drawing. Fix: `UPDATE surface_machining_specs SET drawing_feature_id=NULL WHERE ...` перед DELETE.

14. **Добавлено детерминированное rule-based извлечение** из DXF-текстов (`extract_features_from_dxf_entities`):
    - Ø50h6 → hole, Ø12H7 → hole, Ra1.6 → surface, 8P9 → key_slot (проверяется ДО диаметра!)
    - M12×1.5-6H → thread, 2×45° → chamfer, R2 → radius
    - Работает как fallback если VLM вернул 0 features.

**Итоги:**
- DXF: VLM извлекает 4-6 признаков (отверстие, паз, резьба, контур), при неудаче rule-based даёт 11
- PNG с текстом (Ø50h6 и т.п.): VLM читает текст с изображения → 4 признака
- ТП генерирует 5 операций (заготовительная, расточная, токарная, фрезерная, ТК)

**Паттерны E2E тестов на живом стэке:**
- Создавать API ключ через `docker exec psql` (SHA-256 hash), поля: id, key_hash, name, user_sub, scopes, is_active
- Заголовок аутентификации: `X-Api-Key` (не `X-API-Key`)
- Upload возвращает 201, body = `{"drawing_id": "...", "task_id": "..."}`
- DXF генерировать через `ezdxf.new("R2010")` API, write через `io.StringIO()`, затем `.encode("utf-8")`
- ANALYSIS_TIMEOUT=600s (VLM медленный), POLL_INTERVAL=10s
- При rebuild: собирать и `backend` и `celery-worker` отдельно
- При тесте PNG: использовать PIL для текстовых аннотаций (assert features > 0 только с текстом на PNG)

**Why:** Пайплайн чертёж→ТП должен работать на живом стэке с qwen3.6:35b через Ollama.
**How to apply:** При отладке анализа чертежей: проверять system prompt в AIRequest, Celery time limits, qwen3 think tags, DB FK constraints, rule-based fallback.
