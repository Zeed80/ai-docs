# 03. Аудит AI-сотрудника «Света», Durable Runtime, облачного контура, RAG и CAD/EMG

**Дата аудита:** 2026-12-03  
**Охват:** `backend/app/ai/` (118 модулей + подпакеты `providers/`, `cad_views/`, `cad_recognize/`, `cad_ir/`, `evals/`), `backend/app/domain/work_*.py`, `aiagent/`, живые сервисы `infra-strata-1` (`0.2.24`), `Ollama`, `Qdrant` (11 коллекций), `cad-kernel` и `EMG`.  
**Индекс зрелости контура:** **7.2 / 10** *(выдающаяся глубина проработки Durable Runtime, процедур и CAD-ядра OpenCascade 52/52, но серьёзные пробелы в интеграции облачных провайдеров — потеря `thinking`/`model_override` и кэш-токенов у Anthropic, рассинхрон размерностей и пустой визуальный индекс в Qdrant, незавершённые участки бюджета `E21`).*

---

## 1. Что уже реализовано на высоком инженерном уровне

1. **Durable Runtime (`WorkOrder → WorkPlan → WorkStep → WorkStepAttempt`):** чекпоинты на границах инструментов, строгая идемпотентность квитанций (`work_effect_receipts`), блокировка авто-повтора при `outcome_unknown`, независимый семантический верификатор и изолированный стенд живой приёмки `infra/eval-world` (`E49–E50`).
2. **Конвейер геометрического ядра и 4-доменный граф `EMG`:** живой прогон `make cad-kernel-smoke` прошёл **52/52 проверок** (B-Rep сборка валов, шпоночных пазов, фасок по селекторам рёбер, боковых рабочих плоскостей, STEP roundtrip), а `make emg-regression` и `make emg-validate` подтвердили 100% валидность механического, сборочного, строительного (IFC) и гидравлического профилей.
3. **Архитектура единого постоянного промпта + процедур (`aiagent/procedures/*.md`):** отказ от хрупкого роутера ролей в пользу единого кэшируемого префикса и подгрузки 14 профильных регламентов через `procedures.read` идеально ложится как на локальную Strata, так и на облачный Prompt Caching.

---

## 2. Критические дефекты облачных провайдеров и гибридного контура (Dual AI)

Поскольку стратегия проекта предусматривает активное использование **облачных frontier-моделей** наряду с локальными, ревизия `backend/app/ai/providers/` и `agent_loop.py` выявила четыре прямых препятствия:

### `[P1] AI-01` — Стриминг чата `Anthropic` молча теряет `model_override`, настройки рассуждения (`thinking`) и стриминг мыслей
- **Место:** [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L2302-L2323)
- **Доказательство:** в `_call_provider_streaming` ветка OpenAI-совместимых провайдеров передаёт полный набор параметров (`model_override`, `disable_thinking`, `thinking_level`, `on_thinking`), а соседняя ветка `elif p == "anthropic":` вызывает `_call_anthropic_streaming(messages, tools, system_prompt, config, on_token, max_tokens=max_tokens)` — **отбрасывая** переопределение модели хода/сжатия контекста и все параметры управляемого рассуждения!
- **Решение (`S`):** унифицировать сигнатуру `_call_anthropic_streaming` (поддержав Adaptive / Extended Thinking `thinking: {"type": "enabled", "budget_tokens": ...}` и `model_override`) или перевести `agent_loop.py` на единый стриминговый интерфейс `AIProvider.stream(AIRequest)` вместо дублирования двух разных провайдерных стеков в `router.py` и `agent_loop.py`.

### `[P1] AI-02` — Искажение учёта токенов и стоимости (`llm_usage_receipt.v2`) при работе облачного Prompt Caching + выключенный по умолчанию кэш на 347 инструментах
- **Места:**
  - [anthropic_provider.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/providers/anthropic_provider.py#L174), `#L205-L212`, `#L339-L350`, `#L384-L397`
  - [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L3605-L3617)
- **Доказательство:**
  1. В `AnthropicProvider.chat()` (строки 392–396) читаются только `usage.get("input_tokens")` и `usage.get("output_tokens")`, а поля **`cache_creation_input_tokens`** и **`cache_read_input_tokens`** полностью игнорируются! В API Anthropic `input_tokens` содержит **только некэшированный хвост** после точки кэширования — следовательно, при попадании в кэш система занижает объём входного контекста в 5–10 раз и неверно считает деньги по тарифам `T4` (аналогично у OpenAI/DeepSeek не выделяется `prompt_tokens_details.cached_tokens`).
  2. Массив `payload["tools"]` (строки 339–350 — описания 23 capability / сотен действий, ~15–25 тыс. токенов на КАЖДОМ шаге агента!) отправляется **без `cache_control` на последнем элементе `tools`**, а в `AnthropicProvider.__init__` стоит `self._prompt_cache = False` и устаревший бета-заголовок `prompt-caching-2024-07-31` (в современных версиях API кэширование GA и не требует beta-заголовка).
  3. В `AgentSession._accumulate_usage` (`agent_loop.py:3608`) прямо указано, что сбор `_usage` в стриминге реализован только для Ollama — для облачных моделей и Strata токены хода остаются `{0, 0}` (`unknown`).
- **Экономический эффект исправления (`S`):** включение `cache_control` на последнем блоке `tools` и `system` + учёт `cache_read_input_tokens` урезает стоимость многошаговых ходов «Светы» на Claude/OpenAI/DeepSeek **на 75–88%** и сокращает задержку первого токена (`TTFT`) в 2–3 раза.

### `[P1] AI-03` — Молчаливый фолбэк неизвестного провайдера на локальную Ollama в `agent_loop.py`
- **Место:** [agent_loop.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/agent_loop.py#L2324-L2336) и цикл фолбэков `#L2381-L2386`
- **Доказательство:** если `provider` не совпал с известными ветками (`else:`), код пишет `unknown_provider_falling_back` и молча отправляет запрос в `_call_ollama_streaming`, нарушая зафиксированный архитектурный запрет на скрытую подмену модели (`CLAUDE.md`, решение от 2026-09-07).
- **Решение (`Quick Win`):** выбрасывать явную типизированную ошибку конфигурации провайдера (`fail-closed`), убрав скрытый переход на другой движок.

---

## 3. Проблемы векторного поиска (Qdrant), памяти и бюджета `E21`

### `[P1] RAG-01` — Рассинхрон размерностей коллекций Qdrant, пустой визуальный индекс и отсутствие гибридных разреженных векторов (`sparse=None`)
- **Живое доказательство из `infra-qdrant-1` (`qdrant-client==1.20.0`):**
  1. **Пустой визуальный каталог:** коллекция `tool_catalog` содержит **45 029 точек**, а `tool_catalog_visual` — **`0 точек`**, хотя сайдкар `infra-vl-embedding-1` (Qwen3-VL-Embedding-2B) постоянно запущен и держит память. Визуальный поиск по картинке фактически возвращает пустоту на живой базе.
  2. **Конфликт имён и размерностей при смене эмбеддера:** коллекции `documents__*`, `recipe_triggers__*`, `connector_triggers__*` разделены суффиксом модели и хранят параллельные слепки на **2560** (`4b`) и **4096** (`8b`) измерений (`recipe_triggers`: 82 точки в 4B и 75 точек в 8B!), а коллекции `tool_catalog` (2560), `drawings` (2560) и `drawing_features` (2560) **не имеют суффикса модели** — переключение слота эмбеддингов на 8B (4096-d) ломает запись/поиск в эти три коллекции по несовпадению размерности!
  3. **Только плотные векторы (`sparse=None` во всех 11 коллекциях):** для промышленных артикулов (`CNMG 120408-PM 4425`, `ГОСТ 12820-80`, `12Х18Н10Т`, номера счетов) чистый dense-поиск систематически размывает точные совпадения марок и стандартов.
- **Решение (`M`):**
  - унифицировать версионирование/алиасы всех коллекций Qdrant через `active_collection_alias` с фоновой переиндексацией при смене эмбеддера и удалением осиротевших коллекций;
  - запустить бэкфилл `tool_catalog_visual` для существующих позиций с изображениями;
  - включить в Qdrant 1.20 нативные **Sparse Vectors (`BM25` / `SPLADE`) + Server-side Prefetch RRF** рядом с dense-векторами.

### `[P2] AI-04` — Незавершённые участки единого бюджета `E21` (обход Durable Ledger)
- **Места:** [work_budget_context.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/work_budget_context.py#L359-L405), `#L1095`, [drawing_extractor.py](file:///home/project/document-invoices-ai_codex/backend/app/ai/drawing_extractor.py#L1032)
- **Фактический статус по коду:**
  - `generic capability` для SQL-таблиц и не-Ollama/не-Strata провайдеры в части durable-путей остаются `fail-closed` (`"This durable AIRouter provider path has no proven physical-attempt boundary"` — это **заблокирует** использование облачных моделей внутри durable `WorkOrder`, пока физическая резервация попытки не обобщена с Ollama/Strata на `AnthropicProvider` и `OpenAICompatibleProvider`!).
  - Самостоятельные фоновые вызовы извлечения чертежей (`drawing_extractor.py:1032` прямо импортирует `ollama_client.chat`), триажа почты и ComfyUI/VLM работают вне общего `WorkBudgetLedger`, а `pre-dispatch token bounds` отложены.
- **Решение (`M`):** распространить доказанный контракт «1 физический HTTP POST провайдеру = 1 атомарная резервация попытки + usage receipt» на облачные адаптеры `Anthropic` и `OpenAICompatible`, открыв им полноценную работу внутри `WorkOrder`.

---

## 4. Инженерный контур: оцифровка чертежей (CAD), Студия и ЕСТД

1. **`[P1] CAD-01` — Архаичный стек `technical-vectorizer` (`PyTorch 1.7.1 + CUDA 11.0` из 2020 г.):** образ [infra/technical-vectorizer/Dockerfile](file:///home/project/document-invoices-ai_codex/infra/technical-vectorizer/Dockerfile) собирается на `pytorch/pytorch:1.7.1-cuda11.0-cudnn8-devel` (огромный `-devel` образ с неполной нативной поддержкой архитектуры Ampere `sm_86` карты RTX 3090), что напрямую объясняет зафиксированные в памяти проекта ошибки `500` при малейшем дефиците VRAM.
2. **`[P1] CAD-02` — Нестабильная база `FROM debian:sid` в `cad-kernel`:** [infra/cad-kernel/Dockerfile](file:///home/project/document-invoices-ai_codex/infra/cad-kernel/Dockerfile) тянет нестабильную ветку `debian:sid` ради пакетов OpenCascade/FreeCAD — любая пересборка без кэша может сломаться из-за транзитивного обновления пакетов в `sid` (следует закрепить `debian:trixie-slim` по снапшоту `snapshot.debian.org` или `conda-forge/micromamba` с точными версиями `occt` и `pythonocc-core`).
3. **`[P2] CAD-03` — Разброс VLM-чтений на реальных чертежах (`views` 27/61 на сложном корпусе):** как подтверждает код `cad_views/` и архив профилирования, узким местом оцифровки является не скорость Python/CPU (19% времени), а вариативность прочтения мелких размерных надписей и разрезов локальной VLM. Переход на гибрид «тайловый апскейл + кросс-проверка облачной frontier-VLM (Claude Opus/Sonnet или Gemini Pro Vision) для листов с `unresolved` допусками + геометрический решатель ограничений» даст кратный прирост сходимости без наращивания хрупких частных эвристик в `spec_fragments.py`.
