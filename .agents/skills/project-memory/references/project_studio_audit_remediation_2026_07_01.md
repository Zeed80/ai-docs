---
name: project_studio_audit_remediation_2026_07_01
description: "Доработка графической студии по итогам аудита: справочники ГОСТ, сборки/разрезы в techdraw, маршрутизация, approval gate, FK на документооборот, i18n, graceful degradation"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1894f979-fd1a-4337-bf23-7f3e40e6d7fa
---

Полная доработка [[project_image_studio_2026_06_30]] по итогам критического аудита (изоляция от документооборота, отсутствие approval gate, невалидируемая LLM-спецификация чертежа, диффузия без справочного контекста). План `sorted-brewing-jellyfish`, реализовано 2026-07-01, все шаги проверены живыми тестами в контейнере `infra-backend-1` + живым ComfyUI.

**B — справочники (`backend/app/ai/techdraw_reference.py`, новый модуль, без ORM-зависимостей):** `STANDARD_RA_SERIES` (вынесена из `normcontrol_agent.py`, там теперь алиас-импорт), `TOLERANCE_TABLE`-логика через IT-грейды + fundamental deviations (ISO 286/ГОСТ 25347-82, посчитано формулой а не захардкожено построчно — сверено с эталонными H7/k6/m6/n6/p6 на 18-30мм), `MATERIAL_CATALOG`+`classify_material` (переиспользует `tp_generator.material_group`, публичная теперь), `METRIC_THREAD_TABLE` (ГОСТ 8724-2002), `SHEET_FORMATS`+`choose_sheet_format` (эскалация листа А4→А3→А2 предпочитает масштаб не хуже 1:2 вместо 1:5). **Найден и исправлен баг**: `classify_material` изначально всегда возвращал материал (fallback `steel_carbon` из `material_group` срабатывал даже без упоминания материала в тексте) — добавлена проверка корня "стал"/"steel".

**C — `techdraw.py` расширен:** `AssemblySpec`/`ComponentPlacement`/`BomRow` (сборки из shaft/plate компонентов + компактная таблица позиций на листе, ≤10 строк), `view=section|half_section` (штриховка ГОСТ 2.306 через `_hatch_rect`, диагональный свип, металлы — один символ, отличие только в угле/шаге между смежными деталями), реальная резьба (линии минорного диаметра вместо текстовой метки + опциональный торцевой ¾-вид), полная форма 1 ГОСТ 2.104 (Лит./Масса/Лист/Листов/Пров./Н.контр./Утв.), автоформат листа. DXF: `add_hatch(pattern_name="ANSI31")` для сборки. Визуально проверено (PNG глазами) — 2 итерации, первая имела наложение текста в штампе и пересечение выносок позиций в сборке, обе исправлены.

**D — `techdraw_context.py`:** детерминированная (regex/keyword, БЕЗ доп. LLM-вызова) экстракция материала/резьбы/допуска из текста запроса → подмешивается в system-промпт `_nl_to_spec` как «справочный контекст, используй точные значения».

**E — `techdraw_validate.py`:** `validate_spec`/`blocking` по паттерну `_CHECKS_META` (Ra не в стандартном ряду, допуск не в диапазоне, резьба неизвестна, расточка больше вала, отверстие/делительная окружность больше габарита). Repair-цикл в `/api/image-gen/techdraw`: 1 повтор LLM с точным перечнем ошибок, иначе 422 с причиной. Валидация применяется и к напрямую переданному `spec` (не только LLM-пути).

**A — маршрутизация:** `routes.yml` блок `image_studio_techdraw` (part_nouns/precision_markers/standalone_markers, AND-семантика как у `is_supplier_grouping_request`) + `route_table.is_techdraw_request()`. `orchestrator._plan_turn()` переключает `recommended_skills` на `["image_studio.techdraw", ...]` при точном запросе. Добавлены keywords "начерти"/"вычерти" в сам intent `image_studio` (иначе `match_route` вообще не срабатывал на "начерти вал...").

**G.1 — approval gate:** `accept_techdraw` — ОТДЕЛЬНЫЙ REST-путь `/accept-techdraw` (не тот же что `accept`!), т.к. approval-заголовки из `_enforce_capability_policy` не прокидываются через `_proxy()` до REST-эндпоинта — гейтинг по имени action на дispatch-уровне работает только если пути физически разные. Плюс защита в `accept_generation()`: `X-API-Key` от агента + `operation=="techdraw"` → 423 (человек через Studio UI не задет, у него нет этого заголовка).

**G.2 — recipes:** `non_recipeable_actions` — новая ось в `CapabilityDefinition` (не про approval, про воспроизводимость), `image_studio: [generate, iterate, accept, accept_techdraw]` исключены из self-learning рецептов (`recipes.py::_non_recipeable_actions_map`).

**G.3 — FK:** `image_generations.source_document_id/case_id` (nullable, FK на documents/work_cases), миграция `20260701_0001` (guarded, применена живьём поверх `20260630_0001` без проблем), API + фронтенд (StudioComposer «прикрепить к делу/документу», GenerationDetail бейджи).

**G.4 — graceful degradation:** `ComfyUITransientError` (health-check fail / сетевые ошибки) vs обычный `ComfyUIError` (не хватает моделей — не ретраится). Celery retry: `max_retries=3`, экспоненциальный backoff+jitter, проверено РЕАЛЬНЫМ `.apply()` (не мок self) — 1 попытка + 3 ретрая = 4 вызова, затем `_mark_failed` ровно один раз.

**G.5 — i18n:** namespace `studio.*` в `messages/{ru,en}.json` (composer/gallery/status/detail/workflow/models/mask), все 7 studio-компонентов переведены на `useTranslations`. Примечание: i18n в проекте в целом внедрён слабо (`useTranslations` использовался всего в 4 местах во всём фронтенде до этой доработки) — studio теперь образцовый пример, не общесистемный фикс.

**Тесты:** 15 новых/расширенных файлов, ~150+ новых тестов, всё зелёное (проверялось прогонами внутри `infra-backend-1` с `POSTGRES_HOST=postgres` для теста с реальным Postgres — `aiworkspace_test` БД создана вручную). 14 непройденных тестов в широком прогоне `tests/ai/` (test_agent_max_steps, test_router, test_secretary_flow и др.) — подтверждено сравнением с чистым HEAD, что это ПРЕДСУЩЕСТВУЮЩАЯ проблема окружения контейнера (Redis-клиент, `AttributeError: 'str' object has no attribute 'decode'`), не регрессия.

Отдельная запись: [[project_studio_controlnet_experiment_2026_07_01]] (workstream F).

**Важно для следующей сессии:** тестовый прогон делался копированием файлов в живой prod-контейнер (`docker cp`) — контейнер один раз перезапустился в процессе и «забыл» часть скопированных файлов; если тесты внезапно падают на ImportError по несуществующим символам — сначала проверить `docker cp` актуальных версий, не чинить код. `opencv-python-headless` добавлен в `pyproject.toml`, но реально встанет в образы только после ребилда — сейчас доустановлен вручную в контейнер (временно).
