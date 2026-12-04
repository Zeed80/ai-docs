---
name: project-email-agent-gate-hardening-2026-09-02
description: "Аудит связки агент↔почта и 12 исправлений: гейт отправки держался на регулярке и необязательном digest, риск-проверки были в трёх расходящихся копиях"
metadata: 
  node_type: memory
  type: project
  originSessionId: 562505a6-8731-4195-8cd5-f5edf3355f7a
  modified: 2026-09-02T17:32:55.424Z
---

Критика взаимодействия агента с почтой (2026-09-02) и исправление всех
найденных пунктов. Ветка: main, рабочее дерево.

**Что оказалось самым дорогим (по убыванию):**

1. `agent_loop._explicit_send_authorized` выдавал approval по ФРАЗЕ человека
   («отправь поставщику письмо…»), не требуя, чтобы письмо было показано, —
   наружу уходил текст, которого человек не видел. Плюс отрицание проверялось
   одной подстрокой «не отправл», так что «не нужно отправлять» = приказ
   отправить. Теперь нужен и приказ, и `_draft_shown_in_turn` (получатель+тема
   в тексте, показанном после последнего сообщения человека).
2. `expected_digest` в `POST /api/email/drafts/{id}/send` был опционален
   (`if expected and ...`), и **никто в `backend/app/ai` его не подставлял** —
   его должна была вспомнить модель из описания capability. Стало: 400
   `digest_required` с самим digest в ответе. Ключ одобрения (`_approval_key`)
   теперь включает digest; чат-путь шлёт `X-Agent-Approval-Digest` (заголовок
   `X-Agent-Approval: granted` был булевым и годился для любого другого вызова).
3. Три расходящиеся копии риск-проверок. `email_rules._rule_send_blocked` —
   рукописная третья, со своим списком слов («внутренн» → «внутренний диаметр»
   блокировал автоответ) и БЕЗ `detect_lookalike_domain`: единственный путь без
   человека был единственным путём без защиты от подмены домена. Плюс «хотя бы
   один знакомый получатель» разрешал письмо всему списку. Сведено к
   `email_risk.evaluate_draft_sync` (общее ядро `evaluate_draft_data` +
   `collect_risk_input`/`_sync`).
4. `known_domains` смешивал наши домены и домены поставщиков, а
   `_forward_message` считал «внешним» всё, чего там нет → автопересылка
   контрагенту не считалась внешней и уходила без человека. Появились
   `our_domains{,_sync}`; всё, что решает «можно без человека», спрашивает их.
5. Consent-гейт `sweep_enabled` применялся через необязательный параметр
   `for_agent`: из 18 мест его передавали в 6 (мимо шли `read`, вложения,
   `.eml`, recognize, spec-таблицы). Признак перенесён на личность:
   `UserInfo.via_agent` ставит `auth/acting.get_effective_user`, а
   `email_access.acting_as_agent` только УСИЛИВАЕТ явный аргумент.

**Остальное:** `email.reply`/`email.compose` не проверяли ни доступ к треду, ни
ящик, ни вложения (утечка чужой личной переписки в тело черновика); ingress
«Поручение:» верил заголовку `From` (SPF/DKIM уже разбирались, но применялись
только для витрины счёта — теперь `_ingress_sender_authenticated`, fail-closed,
DKIM или DMARC); `fetch_new` считал письма по всем ящикам, включая невидимые
агенту; `resolve_default_mailbox` мог выбрать личный ящик, а сам резолв
происходил в воркере ПОСЛЕ подтверждения (теперь в `create_reply_draft`, до
расчёта digest; пустой ящик на отправке = 400 `mailbox_unresolved`);
`input_sanitizer.py` был мёртвым кодом (никто не импортировал) — добавлен
`wrap_untrusted`/`UNTRUSTED_NOTE` и применён к телу письма в триаже, compose и
ingress-поручении; блокирующий `sensitive_content` ловил «**секрет**арь» и
дисклеймер из цитаты (теперь regex по словам + `strip_quoted`).

**Контракт capability:** пример в описании `draft` был невалиден
(`to`/`body` вместо `to_addresses`/`body_html`); `template_id`, `email_id`,
`filename` не были объявлены в схеме, из-за чего `read`, `get_attachment` и все
шаблоны возвращали 422 `missing_args`, оставаясь «объявленными». Добавлено
действие `get_draft` (штатный выход из 409). В `validate_capability_catalog`
добавлена проверка «каждый path_param объявлен в схеме» — она же нашла 5 таких
же недостижимых действий в tool_catalog/normalization/agent_control.

**Как проверялось:** `backend/tests/test_email_agent_gate_hardening.py` (новый,
20 тестов) + обновлённые `test_email_rule_actions`, `test_email_send_runs_risk_check`,
`test_email_workspace`. Прогон с хоста требует env из
[[project_foreign_postgres_on_5432]] (REDIS_URL обязательно в форме
`redis://:PASS@host` — без двоеточия падает AuthenticationError и это выглядит
как баг кода).

Связано: [[feedback_silent_losses_are_the_expensive_bugs]],
[[project_email_client_refactor_2026_08_28]].
