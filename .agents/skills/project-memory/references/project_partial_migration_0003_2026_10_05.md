---
name: project-partial-migration-0003-2026-10-05
description: "Prod БД стояла на alembic head, но без колонки durable_chat_runs.source_binding_id — чат отдавал 500 неделю; проверять схему сверкой с моделями, не по alembic_version"
metadata:
  node_type: memory
  type: project
  originSessionId: d52c439c-b62b-4ed0-a979-c243e5037bda
  modified: 2026-10-05T16:15:21.536Z
---

2026-10-05: чат «Приём запроса не подтверждён… HTTP 500», «Не удалось восстановить
состояние задачи». Причина — `UndefinedColumn durable_chat_runs.source_binding_id`;
ошибки в логе postgres с 2026-09-29 12:36 UTC. `alembic_version` = head
(20261001_0001), но из ревизии 20260929_0003 в БД было только
`agent_channel_identities.is_active`: нет partial index
`uq_active_agent_channel_identity`, не снят старый unique, нет колонки.
Вероятно, ревизию применили в ранней версии и дописали под тем же id (не доказано).
Исправлено вручную SQL ровно операциями остатка 0003 в одной транзакции.

**Why:** alembic_version не доказывает схему; ревизия, изменённая после
применения, молча не догоняется.

**How to apply:** при 500 с UndefinedColumn/UndefinedTable — сверка
`alembic.autogenerate.compare_metadata` в контейнере backend
(`PYTHONPATH=/app`); add_column/add_table — реальные пропуски, remove_index
по trgm/fts — шум (индексы из миграций без описания в моделях). Связано:
[[feedback-silent-losses-are-the-expensive-bugs]].

За схемой оказались ещё три барьера, видимые только живым смоуком
(`scratchpad/smoke_chat.py`: ptsai.ru, поле `aria-label="Сообщение Света"`):
sticky stop бюджетного AIRouter-контекста на `task=embedding`, фронт считал
`blocked/independent_verification_required` итогом, verifier отклонял подпись
«на утверждении» на вопрос «на проверке». Разбор:
`docs/agent-employee-delivery/E21-live-chat-recovery.md`.

**How to apply (E21 и любой срез durable runtime):** после выпуска — один живой
ход в чате тестовым аккаунтом; fail-closed бюджет без живого хода может молча
выключить весь продукт, а 1000+ зелёных unit-тестов этого не видят.

**Не-чатовая работа (2026-10-06):** тот же приём для API-задач — создать
WorkOrder из браузерной сессии тестового аккаунта (`fetch('/api/work-orders')`
с `X-CSRF-Token` из cookie `csrf_token`) и повторять ОДИН И ТОТ ЖЕ запрос
(«Сколько поставщиков и у кого больше всего счетов? Ответь текстом») после
каждого исправления до верного ответа. Цепочка нашла 7 дефектов подряд: блок
вместо replan при сбое соседа, гонку running→ready, отказ replan с зависимостью
от выполненного шага, усечение данных для синтеза/verifier, завышенные счётчики
поставщиков (+1 в двух местах), неверный каталог фильтров, сортировку после
пагинации. Сверять ответ с SQL по базе, а не с тем, что «похоже на правду».
