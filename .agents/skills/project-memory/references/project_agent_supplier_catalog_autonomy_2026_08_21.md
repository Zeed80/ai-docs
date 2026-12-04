---
name: project-agent-supplier-catalog-autonomy-2026-08-21
description: Почему агент не мог «найти каталоги поставщика и прикрепить» и что для этого построено (discover→attach в фоне→отчёт со ссылками)
metadata:
  type: project
---

2026-08-21. Разбор живой сессии «Поиск каталогов для Мир Станочника»: агент не ленился — у него не было пути.
Четыре независимые причины, все исправлены: (1) capability `tool_catalog` не входила ни в один role-allowlist
`gateway.yml`, а `_tools_for_turn` фильтрует по роли → инструмент был невидим; (2) `ingest_web_source` требовал
`ToolSupplier.id`, которого в чате взяться неоткуда (пользователь оперирует `Party`); (3) `_plan_turn` превращал
любое упоминание имени поставщика в «таблицу товаров» (`agent:invoice-items`); (4) аудит считал ход успешным,
если что-то опубликовано на Рабочий стол.

Построено: `discover-catalogs` (веб-поиск + обход сайта, потребовалось добавить `include_links`/`links` в
`infra/web-browser/server.py` — сайдкар отдавал только текст), `attach-web-catalog` (список `urls`, разбор в
Celery-очереди `gpu`, ответ сразу `status=queued`), `ingest-status` (прогресс из Redis-стора
`app/domain/catalog_ingest_status.py`), готовый блок `report` с колонкой `type: "link"` (грид рендерит `<a>`).
Плюс структурный фикс `AgentSession.set_recommended_capabilities()` и `AuditCode.ACTION_NOT_PERFORMED`.

**Why:** каждая из четырёх причин по отдельности выглядела «моделью, которая не догадалась» — а это была
недостижимость инструмента, подмена задачи планировщиком и слепой аудит. См. [[feedback-agent-action-not-report]].

**How to apply:** при жалобе «агент не сделал X, а показал что-то похожее» — сначала проверить, видит ли роль
нужную capability (`gateway.yml` + `_tools_for_turn`), достижим ли объект по тем данным, что есть в чате (имя, не
UUID), и не переписал ли `_plan_turn` задачу в табличную. Живая сессия читается из Postgres:
`select role, content, metadata from chat_messages where session_id=… order by created_at`.
Гочи: (а) первые 20-24k символов PDF-каталога — обложка и оглавление, извлечение надо вести по фрагментам,
ранжированным по плотности артикулов/размеров/цен, иначе честный ноль; (б) локальный Ollama обслуживает один
слот — «параллельные» чанки лишь выжигают свой таймаут в очереди; (в) `drawing_analysis.*` идут в очередь `gpu`,
при добавлении задачи надо пересобрать и `celery-worker-gpu` (иначе `Received unregistered task`);
(г) модель разбора берётся из назначения STRUCTURED_EXTRACTION (`get_verify_model`), а не из reasoning-слота.
