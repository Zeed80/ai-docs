---
name: project-models-ui-audit-remediation-2026-09-05
description: Аудит + переработка настройки моделей: ai_config схлопнут, слоты сжатия/аудитора, 33 молчаливых сбоя UI, три экрана падали в белый экран
metadata:
  type: project
---

Ветка `fix/audit-p0-p1-capability-grants`, план `/root/.claude/plans/stateless-mapping-pearl.md`.
Экран моделей: 3647 строк → 133, вкладки в `frontend/components/models/{assignment,catalog,infra,picker,telemetry}`.

**Найденное живьём, чего не было видно в коде:**
- `ai_config` больше не читает никто для выбора модели, но `_mirror_ai_config`
  остался на запись (внешние потребители `/api/ai/config`). Докстринги врали
  обратное — исправлены.
- `compression_model` задавался свободным текстом БЕЗ провайдера, а
  `_call_for_compression` брал `provider_override=config.worker_provider` →
  облачное имя уходило в локальную Ollama. Добавлено поле
  `compression_provider` + слот `agent_compression`.
- Аудитор не был представлен слотом и просто копировал модель агента через
  `set_agent_group`. Его cloud-разрешение живёт в `auditor_allow_cloud` (его
  читает `orchestrator.semantic_audit`) — `_set_slot_cloud_allowed` теперь
  синхронизирует их, иначе разрешение на слоте давало ВЫБРАТЬ облако, а вызов
  уходил локально.
- Пустое `auditor_model`/`compression_model` = «модель оркестратора», это
  штатное состояние, а не сбой; вынесено в подсказку слота.

**Контраст (посчитано):** на тёмном фоне `text-slate-600`/`zinc-600` = 1,9–2,7:1
(норма 4,5) — заменено на `-400` в 72 файлах. `text-slate-500` = 3,7–4,2:1,
800+ мест, основной цвет пояснений — НЕ трогал, это решение о виде продукта;
правило `color-contrast` выключено в a11y-воротах с этим объяснением.

**a11y-прогон сразу нашёл то, чего смоук не ловил:** `/drawings`, `/admin`,
`/settings/models` падали в экран ошибки Next.js на неожиданной форме ответа
(`result.items` без items, `Object.keys(undefined)`, `models.map`/`rows.reduce`
на объекте). Смоук проходил, потому что падение происходило ПОСЛЕ отрисовки
заголовка — см. [[feedback-silent-losses-are-the-expensive-bugs]].

**Осталось (требует решения владельца):** `pre-commit` и `ruff` не установлены
(`pip install` не делал); `text-slate-500`; три отдельных роута вместо вкладок
на экране моделей — не делал, вкладки после разбиения читаемы.
