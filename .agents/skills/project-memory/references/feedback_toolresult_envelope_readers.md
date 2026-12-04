---
name: feedback-toolresult-envelope-readers
description: Результаты инструментов теперь в конверте ToolResult v1 ({version,status,data}); код, читающий total/items с верхнего уровня, молча отдаёт 0 — так врали подсчёт и vault
metadata:
  type: feedback
---

После перехода на ToolResult v1 (`{"version": 1, "status", "data": {...}}`)
любой читатель, ищущий `total`/`items` на верхнем уровне, тихо получает 0:
2026-10-05 подсчёт ответил «Всего поставщиков: 0» при 39, а vault сжал 13 КБ
`suppliers.list` в «[0 записей…]» — агент сказал пользователю, что справочник
пуст. Исправлено `e0e17096`, `21f5e11f`.

2026-10-07 — ещё три места того же класса, все найдены живым ходом: быстрый
путь публикации (`_terminal_publish_reply`) искал `status == "published"`
сверху и не срабатывал → модель пересказывала таблицу сочинённой; аудит хода
(`_send_from_executor` → `_trace.tool_results`) не видел публикацию SQL-таблицы
→ `workspace_not_published` и повтор хода; `_has_not_found_tool_result` тоже.
Исправлено: `_published_payload` в agent_loop, раскрытие в трассе аудита
(`_unwrap_succeeded_tool_result`, клиенту событие уходит как есть) — `850cae8e`,
`38f2704f`.

**Why:** unit-фейки возвращали старую плоскую форму, verifier и живой ход —
единственное, что это поймало.

**How to apply:** новый код, читающий результат инструмента в агенте, —
сначала развернуть конверт (status != succeeded → «неизвестно», не 0);
при поиске подобных мест — grep по `.get("total")`, `_LIST_KEYS`, `"items"`,
`.get("status") ==` и `.get("canvas_id")` в app/ai. Ещё не проверены целиком
остальные проверки аудита в orchestrator.py (сейчас получают раскрытую копию). Связано: [[feedback-silent-losses-are-the-expensive-bugs]],
[[project-partial-migration-0003-2026-10-05]].
