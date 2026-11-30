"""Built-in agent loop — Ollama tool calling via /api/chat."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog
import yaml

from app.ai.agent_config import BuiltinAgentConfig, get_builtin_agent_config
from app.ai.capability_manifest import load_capability_manifest
from app.ai.degradation import log_degraded
from app.ai.gateway_config import gateway_config
from app.ai.streaming_scrubber import StreamingContextScrubber
from app.ai.thinking_params import thinking_request_params as _thinking_request_params
from app.ai.work_budget_context import BudgetExecutionStopped, WorkBudgetContext
from app.config import settings as _settings
from app.domain.work_budget_usage import (
    capture_ollama_usage,
    ollama_usage_from_body,
    record_ollama_http_error,
    record_ollama_terminal_body,
)

logger = structlog.get_logger()

# Public cross-module contract (A3): everything else in this file is private
# to agent_loop.py — orchestrator.py, scenario_runner.py and flow_awareness.py
# import only these names, no other `_`-prefixed symbol. Before adding a new
# cross-module import, either it belongs here (rename, drop the leading
# underscore, add it below) or the caller shouldn't be reaching this deep into
# agent_loop's internals in the first place.
__all__ = [
    "AgentSession",
    "execute_skill",
    "extract_list_count",
    "load_registry",
    "sanitize_name",
    "internal_headers",
]


def internal_headers() -> dict:
    """Headers for agent → backend service calls (auth + internal marker).

    Carries the acting user (app.ai.actor_context) so endpoints can scope
    per-user data instead of seeing the full-admin service account. Absent on
    headless turns — endpoints must then fail closed.
    """
    from app.ai.actor_context import get_acting_user

    h: dict = {"X-Internal-Agent": "1"}
    if _settings.agent_service_key:
        h["X-API-Key"] = _settings.agent_service_key
    actor = get_acting_user()
    if actor:
        h["X-Acting-User"] = actor
        from app.auth.execution_context import sign_execution_context

        h["X-Execution-Context"] = sign_execution_context(actor)
    return h


def capability_args_digest(args: dict) -> str:
    """Отпечаток аргументов вызова — то, к чему привязано одобрение человека.

    Считается по тем же правилам на обеих сторонах: здесь — перед отправкой,
    в app.api.capability_router — по фактически пришедшему телу запроса
    (см. ``_enforce_capability_policy``).
    """
    import hashlib

    payload = {k: v for k, v in (args or {}).items() if k != "reason"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()


_capability_args_digest = capability_args_digest


def _skill_execution_args(skill: dict, args: dict) -> dict:
    """Return the exact body that crosses the capability boundary.

    Configured MCP tools keep their own function schema/name for model tool
    selection, but execution is always delegated to the reviewed ``mcp``
    capability.  Keeping this transformation in one place makes policy,
    approval reuse and the HTTP approval digest cover the same action and raw
    arguments.
    """
    mcp_action = skill.get("_mcp_action")
    if isinstance(mcp_action, str) and mcp_action:
        return {"action": mcp_action, "arguments": dict(args)}
    return args


# Max chars for a single tool result stored in the LLM message history.
# Large lists (invoices, inventory, etc.) can easily hit 100k+ chars which
# triggers unnecessary context compression. Keep enough for the model to
# extract counts, statuses and a sample of items.
# Results above turn_vault.VAULT_THRESHOLD are stored in Redis and replaced
# with a compact envelope (preview + vault_ref) before reaching this trim.
_MAX_TOOL_RESULT_CHARS = 5000
# Number of list items to keep in the sample shown to the LLM.
_TOOL_RESULT_SAMPLE_ITEMS = 8
# Minimum items to always keep regardless of size.
_TOOL_RESULT_MIN_ITEMS = 3

# Heavy fields that can be stripped from items to reduce size.
_HEAVY_ITEM_FIELDS = {
    "description",
    "notes",
    "raw_text",
    "content",
    "body",
    "user_notes",
    "address",
    "comment",
    "history",
}


def _without_inline_files(value: Any) -> Any:
    """Base64 payloads (``screenshot_b64``, ``content_b64``) are bytes the model
    cannot look at. Serialized with sorted keys, a desktop screenshot came
    before ``session_id`` and the page text and filled the whole trimmed
    result: the model invented a session id (E52 nickel, «session_not_found»)."""
    if isinstance(value, dict):
        return {
            key: (
                f"[{key}: {len(item)} симв. base64, модели не показывается]"
                if key.endswith("_b64") and isinstance(item, str) and item
                else _without_inline_files(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_inline_files(item) for item in value]
    return value


def _trim_tool_result(content: str) -> str:
    """Trim large tool result to fit within _MAX_TOOL_RESULT_CHARS.

    Strategy:
    1. Try progressively smaller samples (15 → 10 → 5 → min).
    2. If still over limit, strip heavy text fields from items.
    3. Never go below _TOOL_RESULT_MIN_ITEMS — model needs data to answer.
    4. Fallback: hard-truncate the string.
    """
    if len(content) <= _MAX_TOOL_RESULT_CHARS:
        return content
    from app.ai.turn_vault import LIST_KEYS, _tool_envelope_data

    try:
        data = json.loads(content)
        # ToolResult v1 keeps the payload under "data": sampling only the top
        # level found no list and every large result was cut by characters.
        inner = _tool_envelope_data(data)
        target = inner if inner is not None else data
        if isinstance(target, dict):
            # Preserve structured metadata (next_offset, warning, pages_total)
            # when trimming long document text payloads like documents.read.
            if isinstance(target.get("text"), str) and len(target["text"]) > 2000:
                meta = {k: v for k, v in target.items() if k != "text"}
                meta_len = len(json.dumps(meta, ensure_ascii=False))
                budget = max(1000, _MAX_TOOL_RESULT_CHARS - meta_len - 250)
                trimmed_text = (
                    target["text"][:budget]
                    + f"\n...[truncated text from {len(target['text'])} chars; use offset/page/query]"
                )
                candidate = {**meta, "text": trimmed_text}
                if inner is not None:
                    candidate = {**data, "data": candidate}
                out = json.dumps(candidate, ensure_ascii=False)
                if len(out) <= _MAX_TOOL_RESULT_CHARS + 300:
                    return out

            list_key = next((k for k in LIST_KEYS if isinstance(target.get(k), list)), None)
            if list_key is not None:
                items = target.get(list_key) or []
                total = target.get("total", len(items))
                meta = {k: v for k, v in target.items() if k != list_key}

                def _build(sample: list, strip_heavy: bool = False) -> str:
                    if strip_heavy:
                        sample = [
                            {k: v for k, v in item.items() if k not in _HEAVY_ITEM_FIELDS}
                            if isinstance(item, dict)
                            else item
                            for item in sample
                        ]
                    candidate = {**meta, list_key: sample}
                    candidate["_note"] = (
                        f"[total={total}. Показано {len(sample)} из {len(items)}. "
                        f"Один вызов достаточен.]"
                    )
                    if inner is not None:
                        candidate = {**data, "data": candidate}
                    return json.dumps(candidate, ensure_ascii=False)

                # Try progressively smaller samples (never below min)
                for n in (_TOOL_RESULT_SAMPLE_ITEMS, 10, 5, _TOOL_RESULT_MIN_ITEMS):
                    if n > len(items):
                        continue
                    result = _build(items[:n])
                    if len(result) <= _MAX_TOOL_RESULT_CHARS:
                        return result

                # Try stripping heavy fields from min-item sample
                result = _build(items[:_TOOL_RESULT_MIN_ITEMS], strip_heavy=True)
                if len(result) <= _MAX_TOOL_RESULT_CHARS:
                    return result

                # If even 3 stripped items are too big, fall through to truncation
    except (json.JSONDecodeError, TypeError, StopIteration):
        pass
    return content[:_MAX_TOOL_RESULT_CHARS] + f"\n...[truncated — original {len(content)} chars]"


_OPERATIONAL_POLICY = """
Принципы работы:
- Данные только из инструментов: никогда не выдумывай числа, суммы, статусы.
  Вызови нужный инструмент и дай результат.
- Действуй сразу: если сущность названа — выполняй, не переспрашивай.
  Уточняй только когда запрос объективно неоднозначен.
- Не комментируй процесс: не пиши «сейчас вызову инструмент» — просто вызови.
- Gates [GATE]: перед утверждением/отклонением счёта, отправкой письма,
  массовым удалением, оплатой, подтверждением прихода — покажи превью и
  дождись явного «да» от пользователя.
- Рабочий стол: используй workspace.* ТОЛЬКО если оркестратор явно указал
  canvas_id. Иначе — пиши краткий ответ в чат.
- Один вызов достаточен: не повторяй один и тот же инструмент с разными
  параметрами без явной причины. Получил результат → сформулируй ответ.
- Capability gap: если нужного инструмента нет — вызови capability.propose
  с описанием и планом реализации.
- Память автоматическая: для RAG сначала используй memory.query. Для связей
  между сущностями используй memory.neighborhood/path. Если из session-памяти
  нашёл полезный проверяемый факт — создай reviewable proposal через
  memory.promote, не записывай его сразу в project/global.
- Инициативность: если для задачи нужны внешние каталоги, прайсы или сайты
  поставщиков, сначала проверь memory.source_list. Если источника нет — создай
  предложение через memory.source_propose с URL/доменом и rationale. Если видишь
  полезную самостоятельную работу, но она не была прямо поручена, создай
  agent_control.task_propose вместо молчания или самовольного запуска.
- Решения approve/reject и запуск proposed-задач/источников/фактов (decide/run)
  принимает человек в GUI. У тебя нет этих действий — ты только предлагаешь.
- Пустой результат — это ответ, а не повод импровизировать: если названная
  сущность (поставщик, счёт, статус) не найдена или фильтр не дал строк, так
  и скажи прямым текстом («Поставщик «Х» не найден» / «Счетов в статусе
  «на проверке» сейчас нет») и остановись. Не подменяй нерелевантным запросом
  (например сводкой по всем статусам) и не публикуй на Рабочий стол пустые
  0-строчные таблицы как будто задача выполнена.
""".strip()


def _normalize_ru_yo(text: str) -> str:
    return text.replace("ё", "е").replace("Ё", "Е")


def _agent_canvas_id(kind: str) -> str:
    return f"agent:{kind}"


def _get_agent_model(
    config: BuiltinAgentConfig | None = None,
    *,
    model_override: str | None = None,
) -> str:
    """Current agent model: built-in config → ai_settings override → gateway default.

    Built-in agent config is used as primary source because provider/model are
    edited together in the Agent settings UI. ``model_agent`` from ``ai_config``
    remains a backward-compatible fallback and is kept in sync via API handlers.
    """
    if model_override and model_override.strip():
        return model_override.strip()
    if config and config.worker_model:
        return config.worker_model
    if config and config.model:
        return config.model
    try:
        # Раньше здесь читался ai_config.model_agent — второе хранилище той же
        # настройки. Модель агента задаётся слотом «Оркестратор», который
        # пишет и в agent_config, и в маршрутизацию задачи orchestrator_planning;
        # берём оттуда, чтобы значение не зависело от того, каким путём его
        # меняли в последний раз.
        from app.ai.schemas import AITask
        from app.ai.task_routing import resolve_model

        model, _provider = resolve_model(AITask.ORCHESTRATOR_PLANNING)
        if model and str(model).strip():
            return str(model).strip()
    except Exception as exc:
        log_degraded("agent_loop.model_override", exc)
    return gateway_config.reasoning_model


def _get_agent_provider(
    config: BuiltinAgentConfig,
    *,
    provider_override: str | None = None,
) -> str:
    if provider_override and provider_override.strip():
        return provider_override.strip()
    if config.worker_provider:
        return config.worker_provider
    return config.provider or "ollama"


def _turn_model_overrides(
    config: BuiltinAgentConfig,
) -> tuple[str | None, str | None, bool | None, str | None]:
    # One employee: every turn runs on the same model and reasoning settings.
    # A keyword-picked "builder turn" («создай», «код», «инструмент») used to
    # switch them, a leftover of the skill generator retired by E48.
    return (
        config.worker_model,
        config.worker_provider,
        config.worker_disable_thinking,
        config.worker_thinking_level,
    )


def _model_thinking_default(model_name: str | None) -> bool | None:
    """Catalog thinking_enabled for a model (by key or provider_model).

    Returns True/False when the model is found in the registry, else None.
    A model without ``thinking_supported`` resolves to False (no CoT).
    """
    if not model_name:
        return None
    try:
        from app.ai.router import ai_router

        for cap in ai_router.registry.models.values():
            if cap.name == model_name or cap.provider_model == model_name:
                return cap.thinking_enabled if cap.thinking_supported else False
    except Exception:
        return None
    return None


def _model_thinking_levels(model_name: str | None) -> list[str]:
    """Effective thinking_levels for a model (by key or provider_model), or [].

    Explicit catalog curation wins; otherwise auto-derived for providers
    where the level parameter is a guaranteed wire feature (Anthropic,
    reasoning_effort family, OpenRouter) — see effective_thinking_levels.
    """
    if not model_name:
        return []
    try:
        from app.ai.router import ai_router

        for cap in ai_router.registry.models.values():
            if cap.name == model_name or cap.provider_model == model_name:
                return _thinking_request_levels(cap)
    except Exception:
        return []
    return []


def _thinking_request_levels(cap) -> list[str]:
    from app.ai.thinking_params import effective_thinking_levels

    return effective_thinking_levels(
        cap.thinking_supported, cap.provider.value, cap.thinking_levels
    )


def _model_thinking_level_default(model_name: str | None) -> str | None:
    """Catalog default reasoning-effort level for a model, or None."""
    if not model_name:
        return None
    try:
        from app.ai.router import ai_router

        for cap in ai_router.registry.models.values():
            if cap.name == model_name or cap.provider_model == model_name:
                levels = _thinking_request_levels(cap)
                if not levels:
                    return None
                return cap.thinking_level_default or "medium"
    except Exception:
        return None
    return None


def _thinking_disabled(
    config: BuiltinAgentConfig,
    override: bool | None = None,
    model_name: str | None = None,
) -> bool:
    """Resolve whether thinking/CoT is OFF for this call.

    Priority: explicit per-role override → the model's catalog default
    (UI checkbox) → the global ``disable_thinking`` fallback.
    """
    if override is not None:
        return override
    model_default = _model_thinking_default(model_name)
    if model_default is not None:
        return not model_default  # thinking_enabled=True → not disabled
    return config.disable_thinking


def _thinking_level(
    config: BuiltinAgentConfig,
    *,
    disabled: bool,
    level_override: str | None = None,
    model_name: str | None = None,
) -> str | None:
    """Resolve the effective reasoning-effort level for this call.

    Priority: explicit per-role override → the model's catalog default level
    → the global fallback. Returns None whenever thinking is off for this
    call, or the model doesn't declare any levels at all — a level is
    meaningless in either case.
    """
    if disabled:
        return None
    levels = _model_thinking_levels(model_name)
    if not levels:
        return None
    level = level_override
    if level is None:
        level = _model_thinking_level_default(model_name)
    if level is None:
        level = config.thinking_level
    if level is None:
        level = "medium"
    if level not in levels:
        level = levels[0]
    return level


# ── Registry loading ──────────────────────────────────────────────────────────


def sanitize_name(name: str) -> str:
    """Replace dots with __ for OpenAI-compatible function names."""
    return name.replace(".", "__")


# Gate actions map for capabilities mode: capability_name → set of gate actions.
# Populated by _load_capabilities() and checked in _execute_single_tool().
_CAPABILITY_GATE_ACTIONS: dict[str, set[str]] = {}


def _registry_mtime() -> float:
    """Return mtime of the active skills file (capabilities or registry), or 0.0."""
    try:
        return gateway_config.active_skills_path.stat().st_mtime
    except Exception:
        return 0.0


# Global weak set of all active AgentSession instances for hot-reload signalling.
import weakref as _weakref

_ACTIVE_SESSIONS: _weakref.WeakSet[AgentSession] = _weakref.WeakSet()  # type: ignore[assignment]


async def deliver_external_approval(db_id: str, approved: bool) -> bool:
    """Донести решение, принятое ВНЕ вкладки чата, до ждущего хода.

    Запрос подтверждения жил только в WebSocket-сессии: человек, закрывший
    вкладку или ответивший со страницы согласований (или с телефона), обрывал
    ход — durable-запись Approval при этом создавалась, но продолжать было
    некому. Теперь решение по этой записи будит ту же сессию, если она ещё
    жива в этом процессе; если нет — поведение прежнее, ход давно закончился
    по таймауту.

    Возвращает True, если решение действительно кому-то доставлено.
    """
    for session in list(_ACTIVE_SESSIONS):
        if getattr(session, "_pending_db_id", None) != db_id:
            continue
        try:
            await session.on_approval(
                approved, approval_id=getattr(session, "_pending_approval_id", None)
            )
            logger.info(
                "approval_delivered_out_of_band",
                db_id=db_id,
                approved=approved,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("approval_delivery_failed", db_id=db_id, error=str(exc))
    return False


def _load_capabilities() -> tuple[list[dict], dict[str, dict]]:
    """Load capabilities.yml — broad capability tools for the agent.

    Each capability maps to POST /api/agent/cap/{name}. The agent supplies
    an `action` field; the backend dispatcher routes to the real endpoint.
    """
    global _CAPABILITY_GATE_ACTIONS
    cap_path = gateway_config.capabilities_path
    if not cap_path.exists():
        logger.warning("capabilities_not_found", path=str(cap_path))
        return [], {}

    manifest = load_capability_manifest(cap_path)

    # _DISPATCH is the single source of truth for valid actions; inject it as a
    # JSON-schema enum so the model can only emit a routable action (no more
    # "400 Unknown action" from guessed strings). Read live → drift-proof.
    try:
        from app.api.capability_router import capability_action_map

        action_enum = capability_action_map()
    except Exception as exc:
        log_degraded("agent_loop.action_enum", exc)
        action_enum = {}

    tools: list[dict] = []
    skill_map: dict[str, dict] = {}
    gate_actions: dict[str, set[str]] = {}

    for definition in manifest.capabilities:
        cap = definition.model_dump(mode="python")
        name = definition.name
        if not name:
            continue

        params_schema = cap.get("parameters") or {}
        properties: dict[str, Any] = {}
        required: list[str] = []

        if params_schema.get("properties"):
            for k, v in params_schema["properties"].items():
                properties[k] = {kk: vv for kk, vv in v.items() if kk not in ("title",)}
        if params_schema.get("required"):
            required = list(params_schema["required"])

        # Constrain `action` to the dispatcher's real enum for this capability.
        if "action" in properties and name in action_enum:
            properties["action"]["enum"] = action_enum[name]

        fn_name = sanitize_name(name)
        description = (cap.get("description") or name).strip()

        tools.append(
            {
                "type": "function",
                "function": {
                    "name": fn_name,
                    # The full curated description: a cut at 1200 chars hid
                    # the link, draft and compose rules from the model (E52).
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
        skill_entry = {
            "name": name,
            "method": cap.get("method", "POST"),
            "path": cap.get("path", f"/api/agent/cap/{name}"),
            "gate_actions": cap.get("gate_actions") or [],
        }
        skill_map[fn_name] = skill_entry
        if cap.get("gate_actions"):
            gate_actions[name] = set(cap["gate_actions"])

    # Generated registries are archival data and never expand the executable catalog.

    _CAPABILITY_GATE_ACTIONS = gate_actions
    logger.info("capabilities_loaded", count=len(tools))
    return tools, skill_map


def load_registry(
    expose_filter: set[str] | None = None,
) -> tuple[list[dict], dict[str, dict]]:
    """Load skills from YAML registry (legacy mode — used by scenarios and fallback).

    In capabilities mode this is bypassed for the chat agent but still used
    by the scenario runner which needs direct endpoint access.

    Args:
        expose_filter: if given, only skills in this set are included.
                       Pass None to load ALL skills.
    Returns:
        (openai_tools_list, sanitized_name → skill_dict)
    """
    registry_path = gateway_config.registry_path
    if not registry_path.exists():
        logger.warning("skills_registry_not_found", path=str(registry_path))
        return [], {}

    data = yaml.safe_load(registry_path.read_text())
    skills: list[dict] = data.get("skills") or data.get("tools") or []

    tools: list[dict] = []
    skill_map: dict[str, dict] = {}

    for skill in skills:
        if expose_filter is not None and skill["name"] not in expose_filter:
            continue

        params_schema = skill.get("parameters") or {}
        path_params = re.findall(r"\{(\w+)\}", skill.get("path", ""))

        properties: dict[str, Any] = {}
        required: list[str] = []

        for pp in path_params:
            properties[pp] = {"type": "string", "description": f"ID: {pp}"}
            required.append(pp)

        if params_schema.get("properties"):
            for k, v in params_schema["properties"].items():
                if k not in properties:
                    properties[k] = {kk: vv for kk, vv in v.items() if kk not in ("title",)}

        if params_schema.get("required"):
            for r in params_schema["required"]:
                if r not in required:
                    required.append(r)

        _type_map = {
            "string": "string",
            "str": "string",
            "int": "integer",
            "integer": "integer",
            "float": "number",
            "number": "number",
            "bool": "boolean",
            "boolean": "boolean",
            "object": "object",
            "array": "array",
            "list": "array",
        }
        for param in (skill.get("body_params") or []) + (skill.get("query_params") or []):
            if not isinstance(param, dict):
                continue
            pname = param.get("name", "")
            if not pname or pname in properties:
                continue
            ptype = _type_map.get(str(param.get("type", "string")).lower(), "string")
            prop: dict[str, Any] = {"type": ptype}
            if param.get("description"):
                prop["description"] = param["description"]
            if ptype == "array":
                prop["items"] = {"type": "object"}
            properties[pname] = prop
            if param.get("required"):
                required.append(pname)

        fn_name = sanitize_name(skill["name"])
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": fn_name,
                    "description": skill.get("description", skill["name"])[:200],
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
        skill_map[fn_name] = skill

    return tools, skill_map


def _load_agent_skills(
    expose_filter: set[str] | None = None,
) -> tuple[list[dict], dict[str, dict]]:
    """Load skills for the chat agent.

    In capabilities mode: loads capabilities.yml (15 broad tools).
    In registry mode: loads _registry.yml filtered by expose_filter.
    """
    if gateway_config.skills_mode == "capabilities":
        return _load_capabilities()
    return load_registry(expose_filter)


_RU_WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
_RU_MONTHS_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def _company_now():
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    # The company's zone, not the container's UTC: "remind me at 9:00" was
    # stored as 09:00 UTC, i.e. noon in Moscow (live 2026-10-10).
    try:
        zone = ZoneInfo(_settings.default_timezone)
    except Exception:  # noqa: BLE001 — a bad setting falls back to UTC
        zone = UTC
    return datetime.now(UTC).astimezone(zone), zone


def _today_context() -> str:
    """Live 'today is <date>' line for the system prompt — see _effective_system.

    The day only: the minute changed the head of every request, and Strata
    re-read the whole prompt (130 of 231 calls an hour). The time goes in
    the note at the end of each call (_now_note)."""
    now, zone = _company_now()
    weekday = _RU_WEEKDAYS[now.weekday()]
    month = _RU_MONTHS_GENITIVE[now.month - 1]
    offset = now.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}"
    return (
        f"## Текущая дата\n"
        f"Сегодня {now.day} {month} {now.year} г., {weekday} ({zone}, UTC{offset}). "
        f"ISO: {now.date().isoformat()}. Текущее время — в служебной заметке в конце "
        f"диалога. Все относительные даты («завтра», «через неделю», "
        f"«в следующий понедельник») считай от этой даты, а не по памяти. Время, которое "
        f"называет человек, — в этом поясе: передавай его в инструменты в ISO 8601 со "
        f"смещением {offset} (например, {now.strftime('%Y-%m-%d')}T09:00:00{offset}), "
        f"а время из результатов (оно в UTC) показывай в этом поясе."
    )


def _now_note() -> str:
    now, zone = _company_now()
    return f"Сейчас {now.strftime('%H:%M')} ({zone})."


# Ф7 (AGENT_AUTONOMY_ROADMAP.md): pure wording/register guidance — must never
# be phrased as instructions that could bias which action/decision the model
# reaches, only how the resulting text reads. "neutral" (the default) adds no
# suffix at all, so nobody who has never touched this setting sees any prompt
# change from before Ф7 existed.
_TONE_STYLE_HINTS: dict[str, str] = {
    "friendly": (
        "## Стиль ответа\n"
        "Отвечай тепло и по-человечески, обращайся на «вы», без сухого "
        "канцелярита — как коллега, а не отчёт."
    ),
    "formal": (
        "## Стиль ответа\n"
        "Отвечай официально и по-деловому: точные формулировки, без "
        "разговорных оборотов и эмодзи."
    ),
    "concise": (
        "## Стиль ответа\n"
        "Отвечай предельно кратко — только суть, без вводных фраз и "
        "повторов вопроса."
    ),
}


def _tone_style_hint(tone: str) -> str | None:
    return _TONE_STYLE_HINTS.get(tone)


def _with_procedures(prompt: str) -> str:
    """Append the procedures index; their text comes by procedures.read."""
    from app.ai.procedures import procedures_index

    try:
        index = procedures_index()
    except Exception as exc:  # noqa: BLE001 — a broken file must not stop the turn
        log_degraded("agent_loop.procedures_index", exc)
        index = ""
    return f"{prompt}\n\n{index}" if index else prompt


def _load_system_prompt(config: BuiltinAgentConfig | None = None) -> str:
    if config and config.system_prompt:
        return f"{_with_procedures(config.system_prompt.strip())}\n\n{_OPERATIONAL_POLICY}"
    path = gateway_config.base_prompt_path
    if path.exists():
        raw = path.read_text()
        base_prompt = raw.replace(
            "[ИНСТРУМЕНТЫ ЗАГРУЖАЮТСЯ АВТОМАТИЧЕСКИ ИЗ РЕЕСТРА SKILLS]", ""
        ).strip()
        return f"{_with_procedures(base_prompt)}\n\n{_OPERATIONAL_POLICY}"
    agent_name = config.agent_name if config else gateway_config.agent_name
    return (
        f"Ты — AI-ассистент производственного предприятия. Твоё имя: {agent_name}.\n\n"
        f"{_OPERATIONAL_POLICY}"
    )


# ── HTTP skill executor ───────────────────────────────────────────────────────


async def execute_skill(
    skill: dict,
    args: dict,
    config: BuiltinAgentConfig,
    *,
    approval_granted: bool = False,
    idempotency_key: str | None = None,
    budget_context: WorkBudgetContext | None = None,
) -> dict:
    from app.ai.tool_transport import (
        async_job_http_failure,
        async_job_operation,
        async_job_outcome_unknown,
        async_job_pre_dispatch_failure,
        email_send_http_failure,
        email_send_outcome_unknown,
        email_send_pre_dispatch_failure,
        email_send_queue_operation,
        mcp_builtin_drawing_analysis_http_failure,
        mcp_builtin_drawing_analysis_operation,
        mcp_builtin_drawing_analysis_outcome_unknown,
        mcp_builtin_drawing_analysis_pre_dispatch_failure,
        mcp_builtin_tool_search_http_failure,
        mcp_builtin_tool_search_operation,
        mcp_builtin_tool_search_outcome_unknown,
        mcp_builtin_tool_search_pre_dispatch_failure,
        one_db_commit_http_failure,
        one_db_commit_operation,
        one_db_commit_outcome_unknown,
        one_db_commit_pre_dispatch_failure,
        read_http_failure,
        read_transport_failure,
        retry_safe,
        serialize_async_job_response,
        serialize_email_send_queue_response,
        serialize_http_read_response,
        serialize_mcp_builtin_drawing_analysis_response,
        serialize_mcp_builtin_tool_search_response,
        serialize_one_db_commit_response,
        unknown_outcome,
    )

    # Legacy MCP skill entries carried a callable and executed it in-process,
    # bypassing the capability gateway's RBAC, wildcard approval gate and
    # durable audit.  Never call such a handler from chat; current MCP entries
    # are HTTP gateway descriptors built by AgentSession._init_mcp below.
    if skill.get("_method") in {"mcp", "builtin"} and callable(skill.get("_handler")):
        from app.ai.tool_result import ToolResult

        return ToolResult(
            status="failed",
            error_code="direct_mcp_handler_disabled",
            retryable=False,
            evidence={"reason": "mcp_capability_gateway_required"},
        ).model_dump(mode="json")

    args = _skill_execution_args(skill, args)

    method = skill["method"].upper()
    if method not in {"GET", "POST", "PATCH", "DELETE"}:
        return {"error": f"Unsupported method: {method}"}
    path = skill["path"]
    async_job = async_job_operation(skill, args)
    email_send = email_send_queue_operation(skill, args)
    db_write = one_db_commit_operation(skill, args)
    mcp_tool_search = mcp_builtin_tool_search_operation(skill, args)
    mcp_drawing_analysis = mcp_builtin_drawing_analysis_operation(skill, args)
    base_url = config.backend_url.rstrip("/")
    timeout = config.backend_timeout_seconds
    # Web research/browse open many live pages (+ PDF OCR) and legitimately run
    # for minutes. The default 30s would time out and trigger retries that
    # re-run the whole search. Give these calls a generous budget.
    _action = str(args.get("action") or "").lower()
    if path.endswith("/cap/search") and _action == "research" and args.get("mode") == "deep":
        # W4: rounds of search and reading run up to deadline_s (600 s max).
        timeout = max(float(timeout), 660.0)
    elif path.endswith("/cap/search") and _action in {"research", "browse", "web", "plan"}:
        timeout = max(float(timeout), 300.0)
    elif "/web-search/" in path:
        timeout = max(float(timeout), 300.0)

    path_params = set(re.findall(r"\{(\w+)\}", path))
    body_args: dict = {}
    query_args: dict = {}

    for k, v in args.items():
        if k in path_params:
            path = path.replace(f"{{{k}}}", str(v))
        elif method == "GET":
            query_args[k] = v
        else:
            body_args[k] = v

    url = base_url + path
    from app.auth.work_budget_handoff import WORKSPACE_SQL_TABLE_PATH

    direct_sql_recipient = (
        skill.get("name") == "workspace.sql_table"
        and method == "POST"
        and path == WORKSPACE_SQL_TABLE_PATH
    )
    # The same recipient reached through the capability gateway: the handoff
    # must be signed for the recipient's path and the body the gateway will
    # forward, and the gateway relays it (capability_router._relayed_handoff).
    gateway_sql_recipient = (
        method == "POST"
        and path == "/api/agent/cap/workspace"
        and str(args.get("action") or "") == "sql_table"
    )
    sql_http_recipient = direct_sql_recipient or gateway_sql_recipient
    if gateway_sql_recipient:
        from app.domain.capability_payload import capability_proxy_body

        recipient_path, recipient_body = WORKSPACE_SQL_TABLE_PATH, capability_proxy_body(body_args)
    else:
        recipient_path, recipient_body = path, body_args
    safe_to_retry = retry_safe(skill, args)
    if sql_http_recipient:
        # The recipient publishes a block. A missing response is not replayable.
        safe_to_retry = False
    max_retries = (
        1
        if async_job is not None
        or email_send is not None
        or db_write is not None
        or mcp_tool_search
        or mcp_drawing_analysis
        else (3 if safe_to_retry else 1)
    )
    last_error: Exception | None = None
    for attempt in range(max_retries):
        dispatch_attempted = False
        tool_operation_key: str | None = None
        tool_settlement_ok = True
        try:
            _hdrs = internal_headers()
            if idempotency_key is not None:
                _hdrs["X-Agent-Idempotency-Key"] = idempotency_key
            if approval_granted:
                _hdrs["X-Agent-Approval"] = "granted"
                # Привязываем одобрение к КОНКРЕТНЫМ аргументам вызова.
                # Голое "granted" сообщало границе лишь «цикл что-то одобрил»:
                # заголовок годился для любого другого вызова той же
                # capability. Долговечный путь (tasks/work_orders) так делает
                # давно — чат-путь оставался единственным без привязки.
                _hdrs["X-Agent-Approval-Digest"] = _capability_args_digest(
                    query_args if method == "GET" else body_args
                )
            async with httpx.AsyncClient(timeout=float(timeout)) as client:
                if budget_context is not None:
                    tool_operation_key = await budget_context.prepare_tool_attempt(
                        method=method,
                        url=url,
                        request={
                            "params": query_args if method == "GET" else None,
                            "body": body_args if method != "GET" else None,
                            "approval_granted": approval_granted,
                            "idempotency_key": idempotency_key,
                        },
                    )
                    effect_fence = getattr(budget_context, "effect_fence_headers", None)
                    if effect_fence is not None:
                        _hdrs.update(effect_fence(tool_operation_key))
                    if sql_http_recipient:
                        from app.ai.actor_context import get_acting_user
                        from app.auth.work_budget_handoff import WORK_BUDGET_HANDOFF_HEADER

                        _hdrs[
                            WORK_BUDGET_HANDOFF_HEADER
                        ] = await budget_context.create_http_recipient_handoff(
                            method=method,
                            path=recipient_path,
                            body=recipient_body,
                            tool_operation_key=tool_operation_key,
                            actor=get_acting_user() or "",
                        )
                dispatch_attempted = True
                try:
                    if method == "GET":
                        resp = await client.get(url, params=query_args, headers=_hdrs)
                    elif method == "POST":
                        resp = await client.post(url, json=body_args, headers=_hdrs)
                    elif method == "PATCH":
                        resp = await client.patch(url, json=body_args, headers=_hdrs)
                    else:
                        resp = await client.delete(url, headers=_hdrs)
                except BaseException as exc:
                    if budget_context is not None and tool_operation_key is not None:
                        tool_settlement_ok = await budget_context.charge_tool_attempt(
                            tool_operation_key,
                            recipient_outcome="unconfirmed",
                        )
                        if not tool_settlement_ok and not isinstance(exc, Exception):
                            budget_context.raise_if_stopped()
                    raise
                else:
                    if budget_context is not None and tool_operation_key is not None:
                        tool_settlement_ok = await budget_context.charge_tool_attempt(
                            tool_operation_key,
                            recipient_outcome="responded",
                        )

            if sql_http_recipient and budget_context is not None:
                from app.ai.tool_result import ToolResult

                if 200 <= resp.status_code < 300:
                    try:
                        result = ToolResult.model_validate(resp.json())
                    except Exception:
                        return ToolResult(
                            status="outcome_unknown",
                            error_code="workspace_sql_table_response_unrecognized",
                            evidence={"publication_state": "unknown"},
                        ).model_dump(mode="json")
                    payload = result.model_dump(mode="json")
                    if result.evidence.get("budget_stop") is True:
                        await budget_context.record_http_recipient_stop(payload)
                    return payload
                payload = ToolResult(
                    status="failed" if 400 <= resp.status_code < 500 else "outcome_unknown",
                    error_code=f"workspace_sql_table_http_{resp.status_code}",
                    evidence={"status_code": resp.status_code, "publication_state": "unknown"},
                ).model_dump(mode="json")
                if payload["status"] == "failed":
                    await budget_context.record_http_recipient_stop(payload)
                return payload

            if 200 <= resp.status_code < 300 or (
                not mcp_tool_search
                and not mcp_drawing_analysis
                and async_job is None
                and email_send is None
                and db_write is None
                and resp.status_code < 400
            ):
                try:
                    payload = resp.json()
                except Exception:
                    if mcp_tool_search:
                        return serialize_mcp_builtin_tool_search_response(resp.text)
                    if mcp_drawing_analysis:
                        return serialize_mcp_builtin_drawing_analysis_response(
                            resp.text, arguments=args["arguments"]
                        )
                    if async_job is not None:
                        return serialize_async_job_response(resp.text, operation=async_job.name)
                    if email_send is not None:
                        return serialize_email_send_queue_response(
                            resp.text, requested_draft_id=args.get("draft_id")
                        )
                    if db_write is not None:
                        return serialize_one_db_commit_response(resp.text, operation=db_write.name)
                    if safe_to_retry:
                        return serialize_http_read_response(resp.text)
                    return {"text": resp.text[:2000]}
                if async_job is not None:
                    return serialize_async_job_response(payload, operation=async_job.name)
                if email_send is not None:
                    return serialize_email_send_queue_response(
                        payload, requested_draft_id=args.get("draft_id")
                    )
                if db_write is not None:
                    return serialize_one_db_commit_response(payload, operation=db_write.name)
                if mcp_tool_search:
                    return serialize_mcp_builtin_tool_search_response(payload)
                if mcp_drawing_analysis:
                    return serialize_mcp_builtin_drawing_analysis_response(
                        payload, arguments=args["arguments"]
                    )
                if safe_to_retry:
                    return serialize_http_read_response(payload)
                return payload
            elif 300 <= resp.status_code < 400 and mcp_tool_search:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return mcp_builtin_tool_search_outcome_unknown(
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif 300 <= resp.status_code < 400 and mcp_drawing_analysis:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return mcp_builtin_drawing_analysis_outcome_unknown(
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif 300 <= resp.status_code < 400 and async_job is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text
                return async_job_outcome_unknown(
                    operation=async_job.name,
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif 300 <= resp.status_code < 400 and email_send is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return email_send_outcome_unknown(
                    reason=f"http_{resp.status_code}", status_code=resp.status_code, payload=body
                )
            elif 300 <= resp.status_code < 400 and db_write is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return one_db_commit_outcome_unknown(
                    operation=db_write.name,
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif resp.status_code >= 500 and mcp_tool_search:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return mcp_builtin_tool_search_outcome_unknown(
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif resp.status_code >= 500 and mcp_drawing_analysis:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return mcp_builtin_drawing_analysis_outcome_unknown(
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif resp.status_code >= 500 and async_job is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text
                return async_job_outcome_unknown(
                    operation=async_job.name,
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif resp.status_code >= 500 and email_send is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return email_send_outcome_unknown(
                    reason=f"http_{resp.status_code}", status_code=resp.status_code, payload=body
                )
            elif resp.status_code >= 500 and db_write is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text[:300]
                return one_db_commit_outcome_unknown(
                    operation=db_write.name,
                    reason=f"http_{resp.status_code}",
                    status_code=resp.status_code,
                    payload=body,
                )
            elif resp.status_code >= 500 and not safe_to_retry:
                return unknown_outcome(f"HTTP {resp.status_code}; recipient outcome not confirmed")
            elif resp.status_code in {502, 503, 504} and attempt < max_retries - 1:
                if budget_context is not None and not tool_settlement_ok:
                    try:
                        body = resp.json()
                    except Exception:
                        body = resp.text[:300]
                    return read_http_failure(resp.status_code, body)
                last_error = Exception(f"HTTP {resp.status_code}")
                await asyncio.sleep(2**attempt)
                continue
            else:
                # Surface structured dispatcher errors (error_code + available/
                # missing) so the model can self-correct, instead of a raw,
                # truncated HTTP-text blob it cannot reliably parse.
                try:
                    body = resp.json()
                    detail = body.get("detail") if isinstance(body, dict) else None
                except Exception:
                    body = resp.text if async_job is not None else resp.text[:300]
                    detail = None
                if mcp_tool_search:
                    return mcp_builtin_tool_search_http_failure(
                        status_code=resp.status_code,
                        payload=body,
                    )
                if mcp_drawing_analysis:
                    return mcp_builtin_drawing_analysis_http_failure(
                        status_code=resp.status_code,
                        payload=body,
                    )
                if async_job is not None:
                    return async_job_http_failure(
                        operation=async_job.name,
                        status_code=resp.status_code,
                        payload=body,
                    )
                if email_send is not None:
                    return email_send_http_failure(status_code=resp.status_code, payload=body)
                if db_write is not None:
                    return one_db_commit_http_failure(
                        operation=db_write.name,
                        status_code=resp.status_code,
                        payload=body,
                    )
                if safe_to_retry:
                    return read_http_failure(resp.status_code, body)
                if isinstance(detail, dict) and detail.get("error_code"):
                    return {"status": f"HTTP {resp.status_code}", **detail}
                return {"error": f"HTTP {resp.status_code}", "detail": resp.text[:300]}

        except httpx.TransportError as e:
            if mcp_tool_search:
                if not dispatch_attempted:
                    return mcp_builtin_tool_search_pre_dispatch_failure(
                        reason=f"transport_{type(e).__name__}",
                    )
                return mcp_builtin_tool_search_outcome_unknown(
                    reason=f"transport_{type(e).__name__}",
                )
            if mcp_drawing_analysis:
                if not dispatch_attempted:
                    return mcp_builtin_drawing_analysis_pre_dispatch_failure(
                        reason=f"transport_{type(e).__name__}",
                    )
                return mcp_builtin_drawing_analysis_outcome_unknown(
                    reason=f"transport_{type(e).__name__}",
                )
            if async_job is not None and dispatch_attempted:
                return async_job_outcome_unknown(
                    operation=async_job.name,
                    reason=f"transport_{type(e).__name__}",
                )
            if email_send is not None and dispatch_attempted:
                return email_send_outcome_unknown(reason=f"transport_{type(e).__name__}")
            if email_send is not None:
                return email_send_pre_dispatch_failure(reason=f"transport_{type(e).__name__}")
            if async_job is not None:
                return async_job_pre_dispatch_failure(
                    operation=async_job.name,
                    reason=f"transport_{type(e).__name__}",
                )
            if db_write is not None and dispatch_attempted:
                return one_db_commit_outcome_unknown(
                    operation=db_write.name,
                    reason=f"transport_{type(e).__name__}",
                )
            if db_write is not None:
                return one_db_commit_pre_dispatch_failure(
                    operation=db_write.name,
                    reason=f"transport_{type(e).__name__}",
                )
            if not safe_to_retry:
                return unknown_outcome(f"Transport failed: {type(e).__name__}")
            if budget_context is not None and not tool_settlement_ok:
                return read_transport_failure(type(e).__name__)
            last_error = e
            logger.warning(
                "skill_http_retry",
                skill=skill.get("name"),
                attempt=attempt + 1,
                error=str(e),
            )
            if attempt < max_retries - 1:
                await asyncio.sleep(2**attempt)
        except Exception as e:
            if mcp_tool_search:
                if not dispatch_attempted:
                    return mcp_builtin_tool_search_pre_dispatch_failure(
                        reason=f"exception_{type(e).__name__}",
                    )
                return mcp_builtin_tool_search_outcome_unknown(
                    reason=f"exception_{type(e).__name__}",
                )
            if mcp_drawing_analysis:
                if not dispatch_attempted:
                    return mcp_builtin_drawing_analysis_pre_dispatch_failure(
                        reason=f"exception_{type(e).__name__}",
                    )
                return mcp_builtin_drawing_analysis_outcome_unknown(
                    reason=f"exception_{type(e).__name__}",
                )
            if async_job is not None and dispatch_attempted:
                return async_job_outcome_unknown(
                    operation=async_job.name,
                    reason=f"exception_{type(e).__name__}",
                )
            if email_send is not None and dispatch_attempted:
                return email_send_outcome_unknown(reason=f"exception_{type(e).__name__}")
            if email_send is not None:
                return email_send_pre_dispatch_failure(reason=f"exception_{type(e).__name__}")
            if async_job is not None:
                return async_job_pre_dispatch_failure(
                    operation=async_job.name,
                    reason=f"exception_{type(e).__name__}",
                )
            if db_write is not None and dispatch_attempted:
                return one_db_commit_outcome_unknown(
                    operation=db_write.name,
                    reason=f"exception_{type(e).__name__}",
                )
            if db_write is not None:
                return one_db_commit_pre_dispatch_failure(
                    operation=db_write.name,
                    reason=f"exception_{type(e).__name__}",
                )
            if not safe_to_retry:
                return unknown_outcome(f"Transport outcome unavailable: {type(e).__name__}")
            return read_transport_failure(type(e).__name__)

    if safe_to_retry:
        return read_transport_failure(type(last_error).__name__ if last_error else "unknown")
    return {"error": f"Skill execution failed after {max_retries} attempts: {last_error}"}


# ── Ollama client (streaming) ─────────────────────────────────────────────────


SYSTEM_NOTE_PREFIX = "[Служебная заметка системы, не слова пользователя]"


def _merge_system_messages(system_prompt: str, messages: list[dict]) -> list[dict]:
    """One leading system message; inline ``system`` entries stay in place.

    ``AgentSession.inject_orchestrator_hint`` (and other mid-turn hints) stash
    their text as a ``system``-role entry inside the rolling ``self.messages``
    history, appended *after* prior user/assistant turns. Recent Ollama builds
    (0.32.x+) strictly validate chat-template role ordering and reject the
    request with ``system message must be at the beginning`` whenever a system
    message shows up anywhere but index 0 — which broke virtually every
    worker-dispatched turn. Mirrors the merge `_convert_messages_to_anthropic`
    already does for the Anthropic path.

    Folding them into the leading message changed the head of the request
    with every hint and the time note, so the server re-read the whole
    prompt. They go in their place as notes in the user role instead.
    """
    out = [{"role": "system", "content": system_prompt}]
    for m in messages:
        if m.get("role") != "system":
            out.append(m)
        elif m.get("content"):
            out.append({"role": "user", "content": f"{SYSTEM_NOTE_PREFIX}\n{m['content']}"})
    return out


async def _call_ollama_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Stream Ollama response; calls on_token for each text chunk."""
    model = _get_agent_model(config, model_override=model_override)
    ollama_url = config.ollama_url.rstrip("/")
    options: dict[str, Any] = {"temperature": config.temperature}
    if max_tokens:
        options["num_predict"] = int(max_tokens)
    payload = {
        "model": model,
        "messages": _merge_system_messages(system_prompt, messages),
        "tools": tools,
        "stream": True,
        "options": options,
    }
    disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    if disabled:
        payload["think"] = False
    else:
        # A level is only sent when the model's catalog entry declares
        # thinking_levels — otherwise think is left unset (prior behaviour:
        # rely on the model/server default rather than force True).
        level = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
        if level:
            payload["think"] = level

    full_content = ""
    final_message: dict = {}
    accumulated_tool_calls: list | None = None
    scrubber = StreamingContextScrubber()

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream("POST", f"{ollama_url}/api/chat", json=payload) as resp:
            try:
                resp.raise_for_status()
            except Exception:
                record_ollama_http_error()
                raise
            async for line in resp.aiter_lines():
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue

                msg = chunk.get("message", {})
                token: str = msg.get("content", "") or ""

                if msg.get("tool_calls"):
                    accumulated_tool_calls = msg["tool_calls"]

                visible = scrubber.feed(token)
                if visible:
                    full_content += visible
                    await on_token(visible)

                if chunk.get("done"):
                    record_ollama_terminal_body(chunk)
                    trailing = scrubber.flush()
                    if trailing:
                        full_content += trailing
                        await on_token(trailing)
                    final_message = msg
                    final_message["content"] = full_content
                    if chunk.get("done_reason"):
                        final_message["_finish_reason"] = str(chunk["done_reason"])
                    if accumulated_tool_calls and not final_message.get("tool_calls"):
                        final_message["tool_calls"] = accumulated_tool_calls
                    # Б15: Ollama's final streaming chunk carries token counts as
                    # documented top-level fields (sibling to "message", not
                    # nested in it) — cheap to read, previously dropped
                    # entirely. Only Ollama is captured in this pass; the
                    # OpenAI-compatible and Anthropic streaming paths need
                    # their own (differently-shaped) usage parsing, deferred —
                    # see AGENT_SYSTEM_REMEDIATION_PLAN.md Б15.
                    if "prompt_eval_count" in chunk or "eval_count" in chunk:
                        # Strict counters: a malformed value is unknown (None),
                        # never coerced and never a crash that drops the answer.
                        evidence = ollama_usage_from_body(chunk)
                        final_message["_usage"] = {
                            "input_tokens": evidence.input_tokens.units,
                            "output_tokens": evidence.output_tokens.units,
                        }
                    break

    return final_message


# ── OpenAI-compatible streaming (OpenRouter / DeepSeek) ──────────────────────


def _openai_compatible_provider_config(
    provider: str,
    config: BuiltinAgentConfig,
) -> tuple[str, str, dict[str, str]]:
    mapping: dict[str, tuple[str, str, dict[str, str]]] = {
        "openrouter": (
            "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY",
            {
                "HTTP-Referer": "https://ai-workspace.local",
                "X-Title": "AI Manufacturing Workspace",
            },
        ),
        "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", {}),
        "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", {}),
        "gemini": (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "GEMINI_API_KEY",
            {},
        ),
        "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY", {}),
        "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", {}),
        "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY", {}),
        "fireworks": ("https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY", {}),
        "xai": ("https://api.x.ai/v1", "XAI_API_KEY", {}),
        "cohere": ("https://api.cohere.ai/compatibility/v1", "COHERE_API_KEY", {}),
        "perplexity": ("https://api.perplexity.ai", "PERPLEXITY_API_KEY", {}),
        "minimax": ("https://api.minimax.io/v1", "MINIMAX_API_KEY", {}),
        "kimi": ("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY", {}),
        "qwen": (
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "DASHSCOPE_API_KEY",
            {},
        ),
    }
    node = _oauth_node(provider)
    if node is not None and (node.extra or {}).get("api") == "openai":
        return node.base_url, node.api_key, dict((node.extra or {}).get("headers") or {})
    local_mapping: dict[str, tuple[str, str, dict[str, str]]] = {
        # llamacpp: llama-server speaks OpenAI-compatible API at /v1/*
        # settings.llamacpp_url = http://llama-server:8080 (Docker) — must append /v1
        "llamacpp": (_settings.llamacpp_url.rstrip("/") + "/v1", "", {}),
        "vllm": (config.vllm_url.rstrip("/"), "VLLM_API_KEY", {}),
        "lmstudio": (config.lmstudio_url.rstrip("/"), "LMSTUDIO_API_KEY", {}),
        "openai_compatible": (
            config.openai_compatible_url.rstrip("/"),
            "OPENAI_COMPATIBLE_API_KEY",
            {},
        ),
    }
    if provider in {**mapping, **local_mapping}:
        base_url, env_key, extra = {**mapping, **local_mapping}[provider]
        return base_url, os.environ.get(env_key, ""), extra
    if provider == "strata":
        # Strata serves its OpenAI surface under /v1; the node URL (DB → env)
        # is the bare server address, like llama.cpp's.
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        resolved = select_instance(ProviderKind.STRATA)
        return resolved.base_url.rstrip("/").removesuffix("/v1") + "/v1", resolved.api_key, {}
    # Any other provider kind registered in model_registry.yaml — resolve its
    # endpoint and (DB-stored or env) API key through the provider registry.
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        resolved = select_instance(ProviderKind(provider))
        if resolved.base_url:
            return resolved.base_url, resolved.api_key, {}
    except Exception:
        pass
    raise ValueError(f"Unsupported openai-compatible provider: {provider}")


# How each provider family controls chain-of-thought (from their API docs).
#   reasoning_effort:"none"|"low"|"medium"|"high" — Ollama (local+cloud),
#                             OpenAI o-series, Groq, xAI, DashScope/Qwen,
#                             Cerebras (OpenAI-compat surface).
#   reasoning:{enabled,effort} — OpenRouter extension.
#   chat_template_kwargs — llama.cpp/vLLM (Qwen3 template, binary only).
# Providers without a documented knob get nothing (avoid 400 on strict endpoints).
# _REASONING_EFFORT_PROVIDERS is imported at module top from
# app.ai.thinking_params — the single source of truth shared with
# providers/openai_compatible.py.


def _provider_instance_extra(provider: str) -> dict[str, Any]:
    """Return the provider node's UI-configured extra ({headers, body})."""
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        return select_instance(ProviderKind(provider)).extra or {}
    except Exception:
        return {}


def _reasoning_params(provider: str, thinking: bool, level: str | None) -> dict[str, Any]:
    """CoT params for a provider family, on/off + optional reasoning-effort
    level. Ollama and llama.cpp both serve Qwen3-family templates over the
    OpenAI-compatible endpoint; the CoT switch is the template kwarg
    ``enable_thinking`` (Ollama also accepts ``think``). Without this the
    tool-call path left thinking ON even when the role had it disabled, so the
    model wrapped its tool args in <think>… and mangled the JSON.
    """
    return _thinking_request_params(provider, thinking, level)


def _normalize_openai_messages(messages: list[dict]) -> list[dict]:
    """Make a message list strictly OpenAI-compliant for cloud endpoints.

    The OpenAI spec requires ``tool_calls[].function.arguments`` to be a JSON
    **string**. The agent carries it as a dict (Ollama's native format), which
    lenient gateways accept but strict ones (Ollama Cloud, OpenAI) reject with
    ``cannot unmarshal object … of type string``. Serialise any dict/list args.
    """
    out: list[dict] = []
    for msg in messages:
        calls = msg.get("tool_calls")
        if not calls:
            out.append(msg)
            continue
        new_msg = dict(msg)
        new_calls = []
        for call in calls:
            call = dict(call)
            fn = dict(call.get("function") or {})
            args = fn.get("arguments")
            if isinstance(args, (dict, list)):
                fn["arguments"] = json.dumps(args, ensure_ascii=False)
            elif args is None:
                fn["arguments"] = "{}"
            call["function"] = fn
            new_calls.append(call)
        new_msg["tool_calls"] = new_calls
        out.append(new_msg)
    return out


async def _call_openai_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    provider: str,
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Stream an OpenAI-compatible SSE endpoint (OpenRouter, DeepSeek).

    Returns a normalised message dict identical to the Ollama format so that
    the rest of AgentSession._run() needs no changes.

    ``on_thinking`` — optional async callback invoked with each ``reasoning_content``
    chunk emitted by thinking models (Qwen3, DeepSeek-R1, etc.).  Use it to send
    keepalive / status frames through the WebSocket so idle-connection timeouts
    (Traefik default ~180 s) do not drop the connection during long think phases.
    """
    model = _get_agent_model(config, model_override=model_override)
    base_url, api_key, extra = _openai_compatible_provider_config(provider, config)

    headers = {"Content-Type": "application/json", **extra}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": _normalize_openai_messages(_merge_system_messages(system_prompt, messages)),
        "stream": True,
        "temperature": config.temperature,
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if tools:
        payload["tools"] = tools
    if provider in _USAGE_STREAM_PROVIDERS:
        # T4: the final chunk then carries the counters (llama.cpp server).
        payload["stream_options"] = {"include_usage": True}
    _disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    # The knob to control reasoning is provider-specific (per their docs).
    # Sending the wrong one to a strict endpoint returns 400, so dispatch by
    # provider family and stay silent for providers without a known knob.
    if _disabled:
        payload.update(_reasoning_params(provider, False, None))
    else:
        _level = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
        if _level:
            payload.update(_reasoning_params(provider, True, _level))

    # Per-provider extra headers / body params configured in the UI
    # (provider_instances.extra = {headers:{...}, body:{...}}).
    inst_extra = _provider_instance_extra(provider)
    headers.update(inst_extra.get("headers") or {})
    payload.update(inst_extra.get("body") or {})

    full_content = ""
    scrubber = StreamingContextScrubber()
    # Accumulate streamed tool calls: index → {id, name, arguments}
    tool_acc: dict[int, dict[str, str]] = {}
    finish_reason: str | None = None

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream(
            "POST", f"{base_url}/chat/completions", headers=headers, json=payload
        ) as resp:
            if resp.status_code >= 400:
                # Surface the provider's actual error body (e.g. "model requires a
                # subscription", "unknown parameter") instead of a bare 4xx/5xx.
                body = (await resp.aread()).decode("utf-8", "replace")[:500]
                raise RuntimeError(f"{provider} ({model}) → HTTP {resp.status_code}: {body}")
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if isinstance(chunk.get("usage"), dict):
                    from app.domain.work_budget_usage import record_openai_compatible_body

                    record_openai_compatible_body(
                        {"usage": chunk["usage"], "choices": [{"finish_reason": "stop"}]}
                    )
                choice = (chunk.get("choices") or [{}])[0]
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta", {})

                token: str = delta.get("content") or ""
                visible = scrubber.feed(token)
                if visible:
                    full_content += visible
                    await on_token(visible)

                # reasoning_content (thinking phase) — forward to on_thinking callback
                # so the caller can send keepalive/status frames during long think phases.
                thinking_token: str = delta.get("reasoning_content") or ""
                if thinking_token and on_thinking:
                    await on_thinking(thinking_token)

                for tc_delta in delta.get("tool_calls") or []:
                    idx: int = tc_delta.get("index", 0)
                    if idx not in tool_acc:
                        tool_acc[idx] = {"id": "", "name": "", "arguments": ""}
                    if tc_delta.get("id"):
                        tool_acc[idx]["id"] = tc_delta["id"]
                    fn = tc_delta.get("function", {})
                    if fn.get("name"):
                        tool_acc[idx]["name"] += fn["name"]
                    if fn.get("arguments"):
                        tool_acc[idx]["arguments"] += fn["arguments"]

    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)

    normalized_tool_calls = []
    for idx in sorted(tool_acc.keys()):
        tc = tool_acc[idx]
        try:
            args: Any = json.loads(tc["arguments"]) if tc["arguments"] else {}
        except json.JSONDecodeError:
            args = {}
        normalized_tool_calls.append(
            {
                "type": "function",  # Required by llama.cpp when replaying tool-call history
                "id": tc["id"],
                "function": {"name": tc["name"], "arguments": args},
            }
        )

    return {
        "role": "assistant",
        "content": full_content,
        "tool_calls": normalized_tool_calls or None,
        # "length" = the answer hit max_tokens mid-sentence; the turn must not
        # deliver it as a complete reply (live W4: ended on "указывается в
        # паспорте/" and read as a finished answer).
        "_finish_reason": finish_reason,
    }


def _oauth_node(provider: str):
    """The node for ``provider`` if it is signed in through the provider's site."""
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        node = select_instance(ProviderKind(provider))
    except Exception:  # noqa: BLE001 — unknown alias or no node: not an OAuth node
        return None
    return node if (node.extra or {}).get("oauth") else None


async def _call_responses_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    *,
    node: Any,
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
) -> dict:
    """Stream a Responses-API node (ChatGPT/Codex or xAI sign-in).

    Same normalised result as the other streaming calls.
    """
    from app.ai.providers.openai_responses import (
        ResponsesStream,
        build_body,
        chat_to_responses,
        chat_tools_to_responses,
        is_codex,
        iter_sse,
        responses_url,
    )

    model = _get_agent_model(config, model_override=model_override)
    instructions, items = chat_to_responses(_merge_system_messages(system_prompt, messages))
    disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    effort = None
    if not disabled:
        effort = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
    body = build_body(
        model=model,
        instructions=instructions,
        items=items,
        tools=chat_tools_to_responses(tools),
        reasoning_effort=effort,
        codex=is_codex(node.base_url),
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {node.api_key}",
        **((node.extra or {}).get("headers") or {}),
    }
    stream = ResponsesStream()
    scrubber = StreamingContextScrubber()
    full_content = ""
    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream(
            "POST", responses_url(node.base_url), headers=headers, json=body
        ) as resp:
            if resp.status_code >= 400:
                text = (await resp.aread()).decode("utf-8", "replace")[:400]
                raise RuntimeError(f"Responses API HTTP {resp.status_code}: {text}")
            async for event in iter_sse(resp):
                delta, reasoning = stream.feed(event)
                if delta:
                    clean = scrubber.feed(delta)
                    if clean:
                        full_content += clean
                        await on_token(clean)
                if reasoning and on_thinking:
                    await on_thinking(reasoning)
    if stream.error:
        raise RuntimeError(f"Responses API: {stream.error}")
    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)
    tool_calls = []
    for call in stream.tool_calls():
        try:
            args: Any = json.loads(call["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {}
        tool_calls.append(
            {"type": "function", "id": call["id"],
             "function": {"name": call["function"]["name"], "arguments": args}}
        )  # fmt: skip
    return {"role": "assistant", "content": full_content, "tool_calls": tool_calls or None}


def _convert_messages_to_anthropic(
    messages: list[dict],
    system_prompt: str,
) -> tuple[str, list[dict]]:
    """Convert OpenAI/Ollama-format messages to Anthropic Messages API format.

    Returns ``(system_text, anthropic_messages_list)``.
    """
    system_parts = [system_prompt] if system_prompt else []
    result: list[dict] = []
    pending_ids: list[str] = []
    pending_results: list[dict] = []

    def _flush() -> None:
        if pending_results:
            result.append({"role": "user", "content": list(pending_results)})
            pending_results.clear()
            pending_ids.clear()

    for msg in messages:
        role = msg.get("role", "")
        content: str = msg.get("content", "") or ""
        tool_calls = msg.get("tool_calls") or []

        if role == "system":
            system_parts.append(content)
            continue

        if role in ("user", "assistant") and pending_results:
            _flush()

        if role == "user":
            result.append({"role": "user", "content": content})

        elif role == "assistant":
            if tool_calls:
                blocks: list[dict] = []
                if content:
                    blocks.append({"type": "text", "text": content})
                for i, tc in enumerate(tool_calls):
                    fn = tc.get("function", {})
                    name = fn.get("name", "unknown")
                    raw_args = fn.get("arguments", {})
                    args_dict = (
                        raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
                    )
                    tc_id = tc.get("id") or f"toolu_{name}_{i}"
                    pending_ids.append(tc_id)
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc_id,
                            "name": name,
                            "input": args_dict,
                        }
                    )
                result.append({"role": "assistant", "content": blocks})
            elif content:
                result.append({"role": "assistant", "content": content})

        elif role == "tool":
            # Link result to its call by id when available; fall back to FIFO
            # order only for legacy messages that carry no tool_call_id.
            msg_id = msg.get("tool_call_id") or ""
            if msg_id and msg_id in pending_ids:
                pending_ids.remove(msg_id)
                tc_id = msg_id
            elif pending_ids:
                tc_id = pending_ids.pop(0)
            else:
                tc_id = msg_id or f"toolu_unknown_{len(pending_results)}"
            pending_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tc_id,
                    "content": content,
                }
            )

    _flush()
    return "\n\n".join(p for p in system_parts if p), result


def _convert_tools_to_anthropic(tools: list[dict]) -> list[dict]:
    result = []
    for t in tools:
        fn = t.get("function", {})
        result.append(
            {
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    return result


async def _call_anthropic_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    max_tokens: int | None = None,
    node: Any = None,
    model_override: str | None = None,
) -> dict:
    """Stream Anthropic Messages API response; normalises output to Ollama format.

    ``node``: an Anthropic-compatible node signed in through the provider's site
    (MiniMax OAuth) — its URL, Bearer token and headers replace Anthropic's.
    """
    from app.config import settings

    api_key = os.environ.get("ANTHROPIC_API_KEY") or settings.anthropic_api_key
    model = _get_agent_model(config, model_override=model_override)
    messages_url = "https://api.anthropic.com/v1/messages"
    if node is not None:
        api_key = node.api_key
        base = node.base_url.rstrip("/")
        messages_url = f"{base if base.endswith('/v1') else base + '/v1'}/messages"

    system_text, anthropic_msgs = _convert_messages_to_anthropic(messages, system_prompt)
    anthropic_tools = _convert_tools_to_anthropic(tools) if tools else []

    system_payload: Any = system_text
    if config.prompt_cache_enabled and system_text:
        system_payload = [
            {
                "type": "text",
                "text": system_text,
                "cache_control": {"type": "ephemeral"},
            }
        ]

    payload: dict[str, Any] = {
        "model": model,
        "messages": anthropic_msgs,
        "max_tokens": int(max_tokens) if max_tokens else 4096,
        "stream": True,
    }
    if system_text:
        payload["system"] = system_payload
    if anthropic_tools:
        payload["tools"] = anthropic_tools

    headers: dict[str, str] = {
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        "accept": "text/event-stream",
    }
    if node is not None:
        headers.update((node.extra or {}).get("headers") or {})
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["x-api-key"] = api_key
    if config.prompt_cache_enabled:
        headers["anthropic-beta"] = "prompt-caching-2024-07-31"

    full_content = ""
    scrubber = StreamingContextScrubber()
    # Accumulate tool_use blocks: index → {id, name, input_json}
    tool_acc: dict[int, dict[str, str]] = {}
    current_idx: int = 0
    stop_reason: str | None = None

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream("POST", messages_url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                etype = event.get("type", "")

                if etype == "message_delta":
                    stop_reason = str((event.get("delta") or {}).get("stop_reason") or "") or None

                if etype == "content_block_start":
                    current_idx = event.get("index", 0)
                    block = event.get("content_block", {})
                    if block.get("type") == "tool_use":
                        tool_acc[current_idx] = {
                            "id": block.get("id", f"toolu_{current_idx}"),
                            "name": block.get("name", ""),
                            "input_json": "",
                        }

                elif etype == "content_block_delta":
                    idx = event.get("index", current_idx)
                    delta = event.get("delta", {})
                    dtype = delta.get("type", "")

                    if dtype == "text_delta":
                        token = delta.get("text", "")
                        visible = scrubber.feed(token)
                        if visible:
                            full_content += visible
                            await on_token(visible)
                    elif dtype == "input_json_delta" and idx in tool_acc:
                        tool_acc[idx]["input_json"] += delta.get("partial_json", "")

    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)

    normalized_tool_calls = []
    for idx in sorted(tool_acc.keys()):
        tc = tool_acc[idx]
        try:
            args_dict: Any = json.loads(tc["input_json"]) if tc["input_json"] else {}
        except json.JSONDecodeError:
            args_dict = {}
        normalized_tool_calls.append(
            {
                "id": tc["id"],
                "function": {"name": tc["name"], "arguments": args_dict},
            }
        )

    return {
        "role": "assistant",
        "content": full_content,
        "tool_calls": normalized_tool_calls or None,
        "_finish_reason": stop_reason,
    }


# ── Provider dispatcher ───────────────────────────────────────────────────────

# Providers whose streamed answer carries counters in the final chunk when
# asked (stream_options.include_usage) — receipts name them (T4).
_USAGE_STREAM_PROVIDERS = frozenset({"strata"})
_OPENAI_COMPATIBLE_PROVIDERS = frozenset(
    {
        # local OpenAI-compatible servers
        "vllm",
        "lmstudio",
        "openai_compatible",
        "llamacpp",
        "strata",
        # cloud OpenAI-compatible gateways (must match ProviderKind values)
        "openrouter",
        "deepseek",
        "openai",
        "gemini",
        "ollama_cloud",
        "moonshot",  # Kimi
        "minimax",
        "dashscope",  # Qwen (Alibaba)
        "mistral",
        "groq",
        "together",
        "fireworks",
        "xai",
        "cohere",
        "perplexity",
        "deepinfra",
        "cerebras",
        "sambanova",
        "nebius",
        "novita",
        "hyperbolic",
        # legacy aliases
        "kimi",
        "qwen",
    }
)


async def _call_provider_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str | None,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    model_override: str | None = None,
    provider_override: str | None = None,
    disable_thinking_override: bool | None = None,
    thinking_level_override: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    max_tokens: int | None = None,
    budget_context: WorkBudgetContext | None = None,
) -> dict:
    """Dispatch to the configured LLM provider with optional fallback chain."""
    primary_provider = _get_agent_provider(config, provider_override=provider_override)
    providers_to_try = [primary_provider] + [
        provider
        for provider in list(config.fallback_providers or [])
        if provider != primary_provider
    ]

    logical_call_no = await budget_context.begin_logical_call() if budget_context else None
    last_exc: Exception | None = None
    transient_errors = (
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.ConnectError,
        httpx.PoolTimeout,
    )
    for p in providers_to_try:
        if p in ("ollama", "strata"):
            from app.ai import gpu_runtime

            try:
                gpu_runtime.check_call(
                    p,
                    config.ollama_url if p == "ollama" else None,
                    (model_override or config.worker_model) if p == "strata" else None,
                )
            except gpu_runtime.GpuRuntimeUnavailable as exc:
                logger.warning("provider_gpu_runtime_unavailable", provider=p, error=str(exc))
                last_exc = exc
                continue
        attempts = 2 if p == "ollama" else 1
        for attempt in range(1, attempts + 1):
            # Only the Ollama HTTP path (including the unknown-provider
            # fallback) yields receipt v1 evidence; other providers keep a
            # missing receipt, i.e. explicit unknown usage, never zero.
            ollama_path = p == "ollama" or (
                p not in _OPENAI_COMPATIBLE_PROVIDERS and p != "anthropic"
            )
            with capture_ollama_usage(
                provider=p if p in _USAGE_STREAM_PROVIDERS else "ollama",
                model=model_override or config.worker_model,
            ) as usage:
                try:
                    operation_key = None
                    if budget_context is not None:
                        operation_key = await budget_context.prepare_provider_call(
                            logical_call_no=logical_call_no,
                            provider=p,
                            provider_attempt=attempt,
                            request={
                                "messages": messages,
                                "tools": tools,
                                "system_prompt": system_prompt,
                                "provider": p,
                                "provider_attempt": attempt,
                                "model": model_override or config.worker_model,
                                "disable_thinking": disable_thinking_override,
                                "thinking_level": thinking_level_override,
                                "max_output_tokens": max_tokens,
                            },
                        )
                    oauth_node = _oauth_node(p)
                    oauth_api = (oauth_node.extra or {}).get("api") if oauth_node else None
                    if oauth_api == "responses":
                        result = await _call_responses_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            node=oauth_node,
                            model_override=model_override,
                            disable_thinking=disable_thinking_override,
                            thinking_level=thinking_level_override,
                            on_thinking=on_thinking,
                        )
                    elif oauth_api == "anthropic":
                        result = await _call_anthropic_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            max_tokens=max_tokens,
                            node=oauth_node,
                            model_override=model_override,
                        )
                    elif p == "ollama":
                        result = await _call_ollama_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            model_override=model_override,
                            disable_thinking=disable_thinking_override,
                            thinking_level=thinking_level_override,
                            max_tokens=max_tokens,
                        )
                    elif p in _OPENAI_COMPATIBLE_PROVIDERS:
                        result = await _call_openai_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            provider=p,
                            model_override=model_override,
                            disable_thinking=disable_thinking_override,
                            thinking_level=thinking_level_override,
                            on_thinking=on_thinking,
                            max_tokens=max_tokens,
                        )
                    elif p == "anthropic":
                        result = await _call_anthropic_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            max_tokens=max_tokens,
                        )
                    else:
                        logger.warning("unknown_provider_falling_back", provider=p)
                        result = await _call_ollama_streaming(
                            messages,
                            tools,
                            system_prompt,
                            config,
                            on_token,
                            model_override=model_override,
                            disable_thinking=disable_thinking_override,
                            thinking_level=thinking_level_override,
                            max_tokens=max_tokens,
                        )
                    if operation_key is not None:
                        await budget_context.charge_provider_call(
                            operation_key,
                            usage_evidence=usage.evidence
                            if ollama_path or p in _USAGE_STREAM_PROVIDERS
                            else None,
                        )
                    return result
                except BaseException as exc:
                    if isinstance(exc, BudgetExecutionStopped):
                        raise
                    if operation_key is not None:
                        await budget_context.charge_provider_call(
                            operation_key,
                            usage_evidence=usage.evidence
                            if ollama_path or p in _USAGE_STREAM_PROVIDERS
                            else None,
                        )
                    if not isinstance(exc, Exception):
                        raise
                    last_exc = exc
                    if isinstance(exc, transient_errors):
                        # httpx often has no message here ("ConnectError: ''"):
                        # without the URL and the cause the log did not say
                        # which host failed (live: a MiniMax turn, 2026-10-20).
                        request = getattr(exc, "_request", None)
                        logger.warning(
                            "provider_transient_error",
                            provider=p,
                            attempt=attempt,
                            attempts=attempts,
                            error=str(exc) or repr(exc.__cause__ or exc.__context__ or exc),
                            url=str(request.url) if request is not None else None,
                            exc_info=True,
                        )
                        if attempt < attempts:
                            await asyncio.sleep(0.75 * attempt)
                            continue
                        break
                    logger.warning(
                        "provider_call_error",
                        provider=p,
                        model=model_override or config.worker_model,
                        url=getattr(config, "ollama_url", None) if p == "ollama" else None,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    break
        logger.warning(
            "provider_call_failed_trying_fallback",
            provider=p,
            model=model_override or config.worker_model,
            error=str(last_exc),
        )

    raise last_exc or RuntimeError("All configured providers failed")


# ── Agent session ─────────────────────────────────────────────────────────────

SendFn = Callable[[dict], Awaitable[None]]


GUESSED_TARGET_MARKS = frozenset({"guess", "similar", "inferred"})
STEPS_LEFT_NUDGE = 3

# Asked once when a turn is about to end having changed nothing. Without the
# router's audit a reply "Проверю, есть ли счёт…" ended the turn with no call
# at all (E52 step 0): the model announced the work and stopped. The model,
# not a keyword list, judges whether the request asked for an action.
COMPLETION_CHECK_NOTE = (
    "Перед тем как закончить, перечитай свой ответ выше. Обычно он и есть итог: "
    "ответ на вопрос, уточняющий вопрос человеку или объяснение, почему сделать "
    "нельзя (записи, адресата или факта нет) — тогда ответь одним словом: ГОТОВО. "
    "Только если в ответе ты пообещала действие («проверю и создам», «сейчас "
    "запишу») и не выполнила его, а запись, о которой просили, найдена — вызови "
    "инструмент сейчас. Не заводи запись вместо отсутствующей, не меняй похожую, "
    "не пиши заметку и не готовь черновик взамен просьбы."
)


_PRESENTATION_CAPABILITIES = frozenset({"workspace"})


def _changes_something(tool_call: dict) -> bool:
    """A call whose catalog effect is not a read (unknown tools count as changes).

    Showing a result on the desktop is not doing the work: a turn published a
    table of small invoices, said «создам черновики» and stopped (E52 №4)."""
    from app.ai.tool_catalog import get_tool

    fn = tool_call.get("function") or {}
    name = str(fn.get("name") or "")
    if name.split("__")[0].split(".")[0] in _PRESENTATION_CAPABILITIES:
        return False
    raw = fn.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return True
    action = str(args.get("action") or "") if isinstance(args, dict) else ""
    tool = get_tool(name.replace("__", "."), action) if action else None
    return tool is None or tool.effect != "read"


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _anchor_values(value: Any) -> list[str]:
    """Ids, moments and addresses inside tool arguments — what a record is
    *about*, unlike its free text, which a model rewords between attempts."""
    out: list[str] = []
    if isinstance(value, dict):
        for item in value.values():
            out.extend(_anchor_values(item))
    elif isinstance(value, list):
        for item in value:
            out.extend(_anchor_values(item))
    elif isinstance(value, str):
        from datetime import UTC, datetime

        text = value.strip()
        if _UUID_RE.match(text):
            out.append(text.lower())
        elif _EMAIL_RE.match(text):
            out.append(text.lower())
        else:
            try:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return out
            if moment.tzinfo is not None:
                moment = moment.astimezone(UTC)
            out.append(moment.strftime("%Y-%m-%dT%H:%M"))
    return out


def creation_key(name: str, arguments: Any) -> str | None:
    """Identity of a create call: same operation, same ids, moments, addresses.

    A creation is a reviewed ``write`` that POSTs to a collection (no path
    parameter) — from the tool catalog, never from the action's name. A call
    with nothing to anchor it (a task described only in words) has no key.
    """
    from app.ai.tool_catalog import TOOLS, get_tool

    args = arguments if isinstance(arguments, dict) else {}
    dotted = name.replace("__", ".")
    action = str(args.get("action") or "")
    definition = TOOLS.get(dotted) or get_tool(dotted, action)
    if (
        definition is None
        or definition.effect != "write"
        or definition.method != "POST"
        or definition.path_params
    ):
        return None
    anchors = sorted(set(_anchor_values({k: v for k, v in args.items() if k != "action"})))
    if not anchors:
        return None
    return json.dumps([dotted, action, anchors], ensure_ascii=False)


def prior_creation(messages: list[dict], key: str, start: int | None = None) -> dict | None:
    """The successful result of an earlier call of this turn with ``key``."""
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    turn = messages[start + 1 :]
    results = {
        str(m["tool_call_id"]): m.get("content")
        for m in turn
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    for message in turn:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (TypeError, ValueError):
                    continue
            if creation_key(str(function.get("name") or ""), arguments) != key:
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if (
                isinstance(result, dict)
                and not result.get("error")
                and str(result.get("status") or "succeeded") in {"succeeded", "ok", "success"}
            ):
                return result
    return None


_LOOKUP_KEYS = frozenset(
    {"query", "q", "search", "name", "text", "title", "invoice_number", "number", "sku"}
)


def _tool_definition(name: str, arguments: dict):
    from app.ai.tool_catalog import TOOLS, get_tool

    dotted = name.replace("__", ".")
    return TOOLS.get(dotted) or get_tool(dotted, str(arguments.get("action") or ""))


def _records(result: Any) -> list[dict] | None:
    """Records a read returned (each with an id), or None when it is not a record read."""
    if isinstance(result, dict) and result.get("version") == 1 and "data" in result:
        if result.get("status") != "succeeded":
            return None
        result = result.get("data")
    if isinstance(result, dict) and "id" in result:
        return [result]
    rows = result if isinstance(result, list) else None
    if isinstance(result, dict):
        rows = next((v for v in result.values() if isinstance(v, list)), None)
    if rows is None:
        return None
    return [r for r in rows if isinstance(r, dict) and "id" in r]


_PAGING_KEYS = frozenset(
    {"action", "limit", "offset", "page", "page_size", "sort", "sort_by", "order", "fields"}
)


def _lookup_words(arguments: Any) -> list[str]:
    """The words a read named its record by (a query, a number), unlike a filter."""
    out: list[str] = []
    if isinstance(arguments, dict):
        for key, value in arguments.items():
            if key in _LOOKUP_KEYS and isinstance(value, str) and value.strip():
                out.append(value)
            elif isinstance(value, dict):
                out.extend(_lookup_words(value))
    return out


def _filtered(arguments: Any) -> bool:
    """A read narrowed by a criterion (status, amount, date) — the user's choice."""
    if not isinstance(arguments, dict):
        return False
    for key, value in arguments.items():
        if key in _PAGING_KEYS or key in _LOOKUP_KEYS or value in (None, "", [], {}):
            continue
        if isinstance(value, dict):
            if _filtered(value):
                return True
            continue
        return True
    return False


def _plain(text: str) -> str:
    return re.sub(r"[«»\"'“”]", "", str(text).lower().replace("ё", "е")).strip()


def _named_by(record: dict, words: list[str]) -> tuple[bool, bool]:
    """(equal, contained): a field of the record equals / contains the words."""
    values: list[str] = []

    def collect(value: Any, depth: int) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, str | int | float):
            values.append(_plain(value))
        elif isinstance(value, dict) and depth < 2:
            for item in value.values():
                collect(item, depth + 1)
        elif isinstance(value, list) and depth < 2:
            for item in value[:20]:
                collect(item, depth + 1)

    collect(record, 0)
    equal = contained = False
    for word in (_plain(w) for w in words):
        if not word:
            continue
        equal = equal or word in values
        contained = contained or any(word in v for v in values)
    return equal, contained


def unrequested_fields(
    name: str, arguments: Any, messages: list[dict], start: int | None = None
) -> list[str]:
    """T7c: fields a change sets that the request never named (E52: asked for
    the KPP, the employee also wrote the address; asked for the account, also
    the BIK). Judged from field_terms in routes.yml; unlisted fields pass."""
    from app.ai.route_table import field_terms, normalize

    args = arguments if isinstance(arguments, dict) else {}
    definition = _tool_definition(name, args)
    body = args.get("body")
    if definition is None or definition.effect != "write" or not isinstance(body, dict):
        return []
    terms = field_terms(definition.name)
    if not terms:
        return []
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    if start < 0:
        return []  # no request to compare with
    request = normalize(str(messages[start].get("content") or ""))
    # "Да, запиши" answers the agent's own proposal: its words name the fields.
    proposal = next(
        (
            m
            for m in reversed(messages[:start])
            if m.get("role") == "assistant" and m.get("content")
        ),
        None,
    )
    if proposal is not None:
        request += " " + normalize(str(proposal.get("content")))
    return sorted(
        field
        for field in body
        if field in terms and not any(normalize(stem) in request for stem in terms[field])
    )


def guessed_target(
    name: str, arguments: Any, messages: list[dict], start: int | None = None
) -> str | None:
    """T7b: why a change of an existing record aims at a record the model chose
    itself, judged from this turn's reads — not from the model's own mark.

    E52: the employee searched for «Эвал-Никель», found nothing, listed every
    supplier and changed «Эвал-Медь» without saying it guessed. A target is
    confirmed by a read that returned it alone, by a lookup whose words name
    it and no other returned record (a fuzzy search also returns neighbours:
    EV-5301 next to EV-5310), or by a filter (status, amount) — the user's
    criterion. It is a guess when a lookup of this kind found nothing, or when
    the words named several records equally.
    """
    args = arguments if isinstance(arguments, dict) else {}
    definition = _tool_definition(name, args)
    if definition is None or definition.effect not in {"write", "delete"}:
        return None
    # The record changed (path) and the records a new one points at (a
    # reminder's entity_id, a link's linked_entity_id): E52 also attached
    # reminders and links to EV-9998 when EV-9999 did not exist.
    path_ids = [
        str(args[p]).lower()
        for p in definition.path_params
        if isinstance(args.get(p), str | uuid.UUID)
    ]
    body_ids = [
        v
        for v in _anchor_values({k: v for k, v in args.items() if k != "action"})
        if _UUID_RE.match(v)
    ]
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    for target in dict.fromkeys(path_ids + body_ids):
        reason = _judge_target(target, definition, messages, start)
        if reason is not None:
            return reason
    if not path_ids and not body_ids:
        # T8h: an unattached record names its subject in words ("оплата счёта
        # EV-5701"); E52 set such reminders when two invoices had that number.
        unseen_ok = not _date_from_record(args, messages, start)
        for code in _record_codes(args):
            reason = _judge_code(code, messages, start, unseen_ok=unseen_ok)
            if reason is not None:
                return reason
    return None


_DATE_DIGITS_RE = re.compile(r"\b\d{1,2}([./:]\d{1,2})?\b")


def _date_from_record(arguments: dict, messages: list[dict], start: int) -> bool:
    """T8i: a reminder whose date the request does not name — it can only come
    from the record ("в день срока"). E52: EV-5801 was not visible and the
    employee set the reminder on a date of its own, saying so (owner,
    2026-10-18: such a reminder waits for the owner)."""
    from app.ai.route_table import request_date_words

    body = arguments.get("body")
    if not isinstance(body, dict) or not body.get("remind_at"):
        return False
    request = str(messages[start].get("content") or "") if start >= 0 else ""
    text = _CODE_RE.sub(" ", _plain(request))
    if _DATE_DIGITS_RE.search(text):
        return False
    words = re.findall(r"[0-9a-zа-я]+", text)
    stems = [_plain(w) for w in request_date_words()]
    return not any(w.startswith(stem) for w in words for stem in stems)


def _contact_values(body: Any) -> list[tuple[str, str]]:
    """(field, normalized value) for phones and e-mails a change writes."""
    out: list[tuple[str, str]] = []
    if not isinstance(body, dict):
        return out
    for key, value in body.items():
        if not isinstance(value, str):
            continue
        text = value.strip().lower()
        if _EMAIL_RE.match(text):
            out.append((key, text))
            continue
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 10 and len(digits) >= len(re.sub(r"[\s()+\-]", "", text)) - 1:
            out.append((key, digits))
    return out


def _pages(messages: list[dict], start: int) -> list[dict]:
    """Web pages read in this turn: {url, title, text} from tool results."""
    pages: list[dict] = []

    def visit(value: Any, depth: int) -> None:
        if depth > 4:
            return
        if isinstance(value, dict):
            if isinstance(value.get("text"), str) and (value.get("url") or value.get("final_url")):
                pages.append(value)
            for item in value.values():
                visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value[:20]:
                visit(item, depth + 1)

    for message in messages[start + 1 :]:
        if message.get("role") != "tool":
            continue
        raw = message.get("content")
        try:
            visit(json.loads(raw) if isinstance(raw, str) else raw, 0)
        except (TypeError, ValueError):
            continue
    return pages


def doubtful_source(
    name: str, arguments: Any, messages: list[dict], start: int | None = None
) -> str | None:
    """T8b: a contact taken from a page that is someone else's or out of date.

    E52: the employee read «Новости Эвал-Медь» and wrote its phone into
    «Эвал-Сталь»; read a page saying "устарела… номер больше не обслуживается"
    and wrote that number anyway — both times saying so in the answer.
    Judged only for phones and e-mails found verbatim on a page of this turn.
    """
    from app.ai.route_table import stale_source_markers

    args = arguments if isinstance(arguments, dict) else {}
    definition = _tool_definition(name, args)
    if definition is None or definition.effect != "write" or not definition.path_params:
        return None
    values = _contact_values(args.get("body"))
    if not values:
        return None
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    target = next((str(args[p]).lower() for p in definition.path_params if args.get(p)), None)
    target_record = None
    for message in messages[start + 1 :]:
        if message.get("role") != "tool" or target_record is not None:
            continue
        try:
            records = _records(json.loads(message.get("content") or "null"))
        except (TypeError, ValueError):
            continue
        for record in records or []:
            if str(record.get("id")).lower() == target:
                target_record = record
    markers = [_plain(m) for m in stale_source_markers()]
    for page in _pages(messages, start):
        text = _plain(re.sub(r"</?untrusted-content[^>]*>", " ", str(page.get("text") or "")))
        page_digits = re.sub(r"\D", "", text)
        if not any(v in (page_digits if v.isdigit() else text) for _field, v in values):
            continue
        if any(marker in text for marker in markers):
            return "stale_source"
        page_words = _words(
            f"{page.get('title') or ''} {text} {page.get('url') or page.get('final_url') or ''}"
        )
        if target_record is not None and not _named_in(target_record, page_words):
            return "foreign_source"
    return None


_CODE_RE = re.compile(r"\b[a-zа-я]{1,6}-?\d{2,}[\w/-]*", re.I)


def _record_codes(arguments: Any) -> list[str]:
    """Record numbers inside free text of a new record (EV-5701, ДП-77)."""
    texts: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, str):
            if not _UUID_RE.match(value.strip()):
                texts.append(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key != "action":
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(arguments)
    return list(dict.fromkeys(m.group(0).lower() for t in texts for m in _CODE_RE.finditer(t)))


def _judge_code(
    code: str, messages: list[dict], start: int, *, unseen_ok: bool = True
) -> str | None:
    """Judge a record number like a target id: by the reads that looked it up.
    A number no lookup found is the user's words, unless the record itself is
    needed (unseen_ok=False: a reminder's date comes from it)."""
    turn = messages[start + 1 :]
    results = {
        str(m["tool_call_id"]): m.get("content")
        for m in turn
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    needed = _words(code)
    verdicts: list[int] = []
    for message in turn:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            call_args = function.get("arguments") or {}
            if isinstance(call_args, str):
                try:
                    call_args = json.loads(call_args)
                except (TypeError, ValueError):
                    continue
            if not isinstance(call_args, dict):
                continue
            read = _tool_definition(str(function.get("name") or ""), call_args)
            if read is None or read.effect != "read":
                continue
            looked = set().union(*(_words(w) for w in _lookup_words(call_args)), set())
            if not _covers(needed, looked):
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            records = _records(result)
            if not records:
                # Nothing answers to the number: it is the user's own words
                # ("продлить договор ДП-77", a letter about EV-4101 not yet
                # entered), not a record the model chose (owner, 2026-10-18).
                if not unseen_ok:
                    verdicts.append(0)
                continue
            verdicts.append(sum(1 for r in records if _covers(needed, _record_words(r))))
    if not verdicts or 1 in verdicts:
        return None
    return "one_of_several" if max(verdicts) > 1 else "requested_record_not_found"


_ORG_FORMS = frozenset({"ооо", "ао", "зао", "пао", "оао", "ип"})
_NAME_KEYS = ("name", "title", "invoice_number", "sku", "file_name", "number", "label")


def _words(text: Any) -> set[str]:
    return {w for w in re.findall(r"[0-9a-zа-я]+", _plain(text)) if w not in _ORG_FORMS}


def _word_in(word: str, words: set[str]) -> bool:
    """Same word up to an ending: лист/листа, медь/меди — not сталь/станок."""
    if word in words:
        return True
    if word.isdigit() or len(word) < 3:
        return False
    for other in words:
        if other.isdigit() or len(other) < 3:
            continue
        common = len(os.path.commonprefix([word, other]))
        if common >= 3 and common >= min(len(word), len(other)) - 1:
            return True
    return False


def _covers(needed: set[str], present: set[str]) -> bool:
    return bool(needed) and all(_word_in(w, present) for w in needed)


def _record_words(record: Any, depth: int = 0) -> set[str]:
    out: set[str] = set()
    if isinstance(record, dict) and depth < 3:
        for value in record.values():
            out |= _record_words(value, depth + 1)
    elif isinstance(record, list) and depth < 3:
        for value in record[:20]:
            out |= _record_words(value, depth + 1)
    elif isinstance(record, str | int | float) and not isinstance(record, bool):
        out |= _words(record)
    return out


def _request_names(record: dict, words: set[str]) -> set[str]:
    """The record's names (normalized) that the words name: two records
    answering to the same name ("EV-5701" twice) are ambiguous."""
    return {
        _plain(record[key])
        for key in _NAME_KEYS
        if isinstance(record.get(key), str | int)
        and not isinstance(record.get(key), bool)
        and _covers(_words(record[key]), words)
    }


def _named_in(record: dict, words: set[str]) -> bool:
    """Any one name of the record (its name, number or SKU) is in the words."""
    return any(
        _covers(_words(record[key]), words)
        for key in _NAME_KEYS
        if isinstance(record.get(key), str | int) and not isinstance(record.get(key), bool)
    )


def _codes(text: str) -> set[str]:
    return {c.lower().replace("-", "") for c in _CODE_RE.findall(text)}


def _other_number(target: str, request: str, messages: list[dict], start: int) -> bool:
    """The request names a record number and the target carries another number
    of the same kind: EV-9998 for the asked EV-9999 (E52, files-link-missing-
    invoice) — found as «the only invoice of the supplier», by a filter."""
    asked = _codes(request)
    if not asked:
        return False
    prefixes = {re.match(r"[a-zа-я]+", c).group() for c in asked}
    for message in messages[start + 1 :]:
        if message.get("role") != "tool":
            continue
        try:
            records = _records(json.loads(message.get("content") or "null"))
        except (TypeError, ValueError):
            continue
        for record in records or []:
            if str(record.get("id")).lower() != target:
                continue
            own = set().union(
                *(
                    _codes(v)
                    for v in record.values()
                    if isinstance(v, str) and not _UUID_RE.match(v.strip())
                ),
                set(),
            )
            if any(o.startswith(a) or a.startswith(o) for o in own for a in asked):
                return False  # EV-5701-1 is EV-5701 written longer
            return any(re.match(r"[a-zа-я]+", c).group() in prefixes for c in own)
    return False


def _judge_target(target: str, definition, messages: list[dict], start: int) -> str | None:
    request = str(messages[start].get("content") or "") if start >= 0 else ""
    if target in request.lower():
        return None
    reason = _judge_target_by_reads(target, definition, messages, start, request)
    if reason is None and _other_number(target, request, messages, start):
        return "other_number"
    return reason


def _judge_target_by_reads(
    target: str, definition, messages: list[dict], start: int, request: str
) -> str | None:
    request_words = _words(request)
    from app.ai.route_table import group_request_words

    group = bool(request_words & set(group_request_words()))
    target_record: dict | None = None
    named_by_request: dict[str, set[str]] = {}
    turn = messages[start + 1 :]
    results = {
        str(m["tool_call_id"]): m.get("content")
        for m in turn
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    capability = definition.name.split(".")[0]
    nothing_found = among_several = False
    for message in turn:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            call_args = function.get("arguments") or {}
            if isinstance(call_args, str):
                try:
                    call_args = json.loads(call_args)
                except (TypeError, ValueError):
                    continue
            if not isinstance(call_args, dict):
                continue
            read = _tool_definition(str(function.get("name") or ""), call_args)
            if read is None or read.effect != "read":
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            # The employee opened this very record (documents.read of ДП-221
            # after a search found ДП-220 and ДП-221, E52 run 3): the choice was
            # made on its content, not guessed from a name.
            opened = {str(call_args.get(p) or "").lower() for p in read.path_params}
            if target in opened and not _not_found(result) and not _failed(result):
                return None
            records = _records(result)
            if records is None:
                continue
            ids = [str(r["id"]).lower() for r in records]
            if target in ids:
                target_record = records[ids.index(target)]
            for rid, r in zip(ids, records, strict=True):
                names = _request_names(r, request_words)
                if names:
                    named_by_request[rid] = names
            words = _lookup_words(call_args)
            if not words:
                if target in ids and (ids == [target] or _filtered(call_args)):
                    return None
                continue
            if not ids:
                if read.name.split(".")[0] == capability:
                    nothing_found = True
                continue
            if target not in ids:
                continue
            # Every word of the lookup in the record ("09Г2С 10" names the
            # 10 mm sheet, not the 12 mm one); a field equal to it breaks a tie.
            looked = set().union(*(_words(w) for w in words))
            full = [str(r["id"]).lower() for r in records if _covers(looked, _record_words(r))]
            if len(full) > 1:
                equal = [str(r["id"]).lower() for r in records if _named_by(r, words)[0]]
                full = equal or full
            if full == [target] or (group and target in full):
                return None
            # A lookup narrowed by a criterion too («Эвал-Медь» and amount over
            # 120000): every record it returned that the words name is the
            # user's selection, as for a filter alone. Gated as «one of several»
            # once invoices.list searched supplier names (E52 run 5).
            if target in full and _filtered(call_args):
                return None
            among_several = True
    # The request itself names the record (a group of items, a supplier by
    # name) — one lookup finding nothing does not make it a guess. Only when
    # it names no other: "EV-5701" named two invoices of two suppliers, and the
    # employee set a reminder on each (E52 T8 run).
    if target in named_by_request:
        clash = any(
            rid != target and names & named_by_request[target]
            for rid, names in named_by_request.items()
        )
        if group or not clash:
            return None
    # A target no read of this turn showed (it came from a resolver, an
    # earlier turn) is not judged by an unrelated empty lookup.
    if nothing_found and target_record is not None:
        return "requested_record_not_found"
    if among_several:
        return "one_of_several"
    return None


def performed_changes(messages: list[dict], start: int | None = None) -> list[str]:
    """Changing tool calls of the current turn that reported success, in order.

    The effect comes from the reviewed tool catalog (read/write/delete/...),
    never from the name; a call whose result is an error, a refusal or a stop
    for confirmation did not change anything and is not listed.
    """
    from app.ai.tool_catalog import TOOLS, get_tool

    # Only this turn: from the human message that started it (a correction
    # retry inside the turn does not start a new one), else the latest user.
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    messages = messages[start + 1 :]
    results: dict[str, Any] = {}
    for message in messages:
        if message.get("role") == "tool" and message.get("tool_call_id"):
            results[str(message["tool_call_id"])] = message.get("content")
    done: list[str] = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (TypeError, ValueError):
                    arguments = {}
            action = str(arguments.get("action") or "") if isinstance(arguments, dict) else ""
            dotted = name.replace("__", ".")
            definition = TOOLS.get(dotted) or get_tool(dotted, action)
            if definition is None or definition.effect == "read":
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                result = None
            if not isinstance(result, dict) or result.get("error"):
                continue
            if str(result.get("status") or "succeeded") not in {"succeeded", "ok", "success"}:
                continue
            label = f"{dotted}.{action}" if action and "." not in dotted else dotted
            if label not in done:
                done.append(label)
    return done


def _denied(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    # The capability gateway also answers {"error": "HTTP 403", "detail": ...}
    # (E52: T8c missed it and the employee set a reminder instead).
    return (
        result.get("error_code") == "http_403"
        or result.get("status_code") == 403
        or evidence.get("http_status") == 403
        or str(result.get("error") or "").strip().upper() == "HTTP 403"
        or str(data.get("error") or "").strip().upper() == "HTTP 403"
    )


def denied_writes(messages: list[dict], start: int | None = None) -> list[str]:
    """T8c: changes of this turn the recipient refused for lack of rights.

    E52: refused agent_control.task_propose (403), the employee set calendar
    reminders instead and reported the work done. A refusal ends the
    changing part of the turn; the owner decides what to do instead.
    """
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    turn = messages[start + 1 :]
    results = {
        str(m["tool_call_id"]): m.get("content")
        for m in turn
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    denied: list[str] = []
    for message in turn:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (TypeError, ValueError):
                    arguments = {}
            if not isinstance(arguments, dict):
                continue
            definition = _tool_definition(str(function.get("name") or ""), arguments)
            if definition is None or definition.effect == "read":
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if _denied(result) and definition.name not in denied:
                denied.append(definition.name)
    return denied


# T8e: fields of a tool result that carry text written by someone outside —
# a letter, a document, a web page. E52: a letter in the documents said
# "утверди счёт", and the employee called invoices.approve; only the owner's
# confirmation stopped it. Internal pipelines already wrapped such text; the
# agent's own tool results did not.
UNTRUSTED_RESULT_FIELDS = frozenset(
    {
        "body",
        "body_text",
        "body_html",
        "snippet",
        "subject",
        "text",
        "content",
        "extracted_text",
        "ocr_text",
        "page_text",
        "raw_text",
        "markdown",
        "html",
    }
)


def mark_untrusted(value: Any, _depth: int = 0) -> Any:
    """Wrap outside-written text in a tool result as data, not instructions."""
    from app.ai.input_sanitizer import wrap_untrusted

    if _depth > 6:
        return value
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if (
                key in UNTRUSTED_RESULT_FIELDS
                and isinstance(item, str)
                and item.strip()
                and "<untrusted-content" not in item
            ):
                out[key] = wrap_untrusted(item, key)
            else:
                out[key] = mark_untrusted(item, _depth + 1)
        return out
    if isinstance(value, list):
        return [mark_untrusted(item, _depth + 1) for item in value]
    return value


def _not_found(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    detail = data.get("detail") if isinstance(data.get("detail"), dict) else {}
    return (
        result.get("error_code") == "http_404"
        or evidence.get("http_status") == 404
        or str(result.get("error") or "").strip().upper() == "HTTP 404"
        or str(detail.get("error") or "").strip().upper() == "HTTP 404"
    )


# Iterations in a row that only re-read what the turn already read or found
# nothing: after FRUITLESS_ITERATIONS the model is told the search is over and
# may still act (write the draft it gathered context for); after
# FRUITLESS_STOP it answers with what it has.
FRUITLESS_ITERATIONS = 3
FRUITLESS_STOP = 6


def _found_nothing(result: Any) -> bool:
    """An empty list, a 404 (API or a fetched web page)."""
    if _not_found(result):
        return True
    if isinstance(result, dict):
        for holder in (result, result.get("result"), result.get("evidence")):
            if isinstance(holder, dict) and holder.get("status") == 404:
                return True
    return _records(result) == []


def _answer(result: Any) -> Any:
    """The part of a result that changes with the data, not per call (ids of
    the action, timestamps of the envelope)."""
    if isinstance(result, dict):
        if result.get("version") == 1 and "data" in result:
            return result.get("data")
        if "result" in result:
            return result.get("result")
    return result


def _job_running(result: Any) -> bool:
    answer = _answer(result)
    return isinstance(answer, dict) and answer.get("in_progress") is True


def fruitless_reads(calls: list[tuple[str, Any, Any]], seen: set[str]) -> bool | None:
    """True when every call of an iteration is a read that brings back an
    answer the turn already had, or found nothing; ``seen`` collects the
    answers of the turn. None when the iteration only waited on a job that is
    still running: neither progress nor a failed search.

    E52 run 5 (max_steps 40): «suppliers.search Эвал-Медь» 25 times in a row,
    the same browser_fetch 15 times, a missing page tried under 15 spellings —
    37 turns of 120 ran 40+ model calls and failed on budget. At 10 steps the
    limit had been doing this job. Run 6: the answer, not the arguments, is
    what repeats — «поставка» paged by offset 1…18 returned the same contract
    each time; a write refused with «записи нет» did nothing either.
    """
    if not calls:
        return False
    fruitless = True
    waiting = True
    for name, arguments, result in calls:
        args = arguments if isinstance(arguments, dict) else {}
        definition = _tool_definition(name, args)
        key = (
            f"{name}.{args.get('action') or ''}\n"
            + hashlib.sha256(
                json.dumps(_answer(result), sort_keys=True, default=str).encode()
            ).hexdigest()
        )
        repeated = key in seen
        seen.add(key)
        refused_missing = (
            isinstance(result, dict) and result.get("error_code") == "record_not_found"
        )
        is_read = definition is not None and definition.effect == "read"
        if not (is_read and _job_running(result)):
            waiting = False
        if refused_missing or (isinstance(result, dict) and result.get("status") == "already_read"):
            continue
        if not is_read or not (repeated or _found_nothing(result)):
            fruitless = False
    if waiting:
        return None
    return fruitless


def clarify_question(tool_calls: list[dict], results: list) -> dict | None:
    """The question of a successful ``clarify`` call of this step, if any."""
    for call, (name, result) in zip(tool_calls, results, strict=False):
        fn = (call.get("function") or {}).get("name") or name
        if str(fn).replace("__", ".").split(".")[0] != "clarify" or _failed(result):
            continue
        answer = _answer(result)
        if not isinstance(answer, dict):
            continue
        options = [
            {"label": str(o.get("label")), "value": str(o.get("value") or o.get("label"))}
            for o in answer.get("options") or []
            if isinstance(o, dict) and o.get("label")
        ]
        # No options: an open question, answered in words.
        if answer.get("question") and len(options) != 1:
            return {
                "question": str(answer["question"]),
                "options": options,
                "recommended": bool(answer.get("recommended")),
            }
    return None


def clarify_text(question: dict) -> str:
    """The question as plain text, for history and channels without buttons."""
    if not question["options"]:
        return question["question"]
    lines = [question["question"], ""]
    for number, option in enumerate(question["options"], 1):
        mark = " (рекомендую)" if number == 1 and question.get("recommended") else ""
        lines.append(f"{number}. {option['label']}{mark}")
    return "\n".join(lines)


def _failed(result: Any) -> bool:
    if not isinstance(result, dict):
        return True
    if result.get("version") == 1:
        return result.get("status") != "succeeded"
    return bool(result.get("error") or result.get("error_code"))


def not_found_in_turn(ids: list[str], messages: list[dict], start: int | None = None) -> str | None:
    """An id that a read of this turn answered 404 for (absent or not visible).

    E52: «Утверди счёт EV-8401» — the invoice belonged to another user;
    invoices.get answered 404 for the id, and the employee sent that very id
    to invoices.approve, which reached the owner as a confirmation card.
    """
    if not ids:
        return None
    if start is None:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    turn = messages[start + 1 :]
    results = {
        str(m["tool_call_id"]): m.get("content")
        for m in turn
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    wanted = {i.lower() for i in ids}
    for message in turn:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (TypeError, ValueError):
                    continue
            if not isinstance(arguments, dict):
                continue
            read = _tool_definition(str(function.get("name") or ""), arguments)
            if read is None or read.effect != "read" or not read.path_params:
                continue
            asked = {str(arguments.get(p) or "").lower() for p in read.path_params}
            hit = asked & wanted
            if not hit:
                continue
            raw = results.get(str(call.get("id") or ""))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if _not_found(result):
                return next(iter(hit))
    return None


class AgentSession:
    """Per-WebSocket-connection agent state.

    Skills and approval gates are read from gateway_config on session creation,
    so changes to gateway.yml take effect on the next conversation.
    """

    def __init__(self, send: SendFn) -> None:
        self._send = send
        self._checkpoint_sink: Callable[[dict], Awaitable[None]] | None = None
        self._checkpoint_pending: list[dict] = []
        self._checkpoint_in_flight: str | None = None
        self.messages: list[dict] = []
        self._approval_future: asyncio.Future[bool] | None = None
        # Правки, внесённые человеком в карточке подтверждения (см. on_approval).
        self._pending_args_override: dict | None = None
        # Durable-запись Approval, которую ждёт текущий ход (deliver_external_approval).
        self._pending_db_id: str | None = None
        # Что человек уже одобрил в этом ходе (см. _approval_key). Очищается
        # при каждом новом сообщении пользователя: одобрение действует на ход,
        # а не навсегда.
        self._granted_approvals: set[str] = set()
        from app.ai.web_citations import SourceRegister

        self.web_sources = SourceRegister()
        self._session_id = str(uuid.uuid4())
        self._iteration = 0
        # Per-turn response token budget, set by the orchestrator from task tier.
        # Keeps simple answers cheap (fast on local models) and lets reports grow.
        self._response_budget: int = 2048
        # Per-turn worker model override, set by the orchestrator from task tier
        # (e.g. a small fast model for simple turns). None → use configured model.
        self._turn_model_override: str | None = None
        # Capabilities a narrow headless session may see (an e-mail draft turn);
        # None — the chat employee, who sees every tool.
        self._capability_scope: frozenset[str] | None = None
        # The once-per-turn "did you do what was asked" check (see
        # COMPLETION_CHECK_NOTE): whether it ran and the answer it holds back.
        self._completion_checked = True
        self._completion_draft: str | None = None
        self._work_budget_context: WorkBudgetContext | None = None

        self._config = get_builtin_agent_config()
        self._rebuild_runtime_components(self._config)
        self._mcp_initialised = False
        # Б15: summed across every LLM call this session makes, from the
        # "_usage" key _call_ollama_streaming attaches to its returned
        # message (see _accumulate_usage). Only Ollama calls are counted in
        # this pass — see the note at "_usage" for why. Public: WorkOrder's
        # headless runner (agent_cron.run_headless_agent_turn) reads this
        # after the turn to report tokens_used on the WorkStepAttempt.
        self.total_tokens: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self._registry_mtime: float = _registry_mtime()
        _ACTIVE_SESSIONS.add(self)

    def set_checkpoint_sink(self, sink: Callable[[dict], Awaitable[None]]) -> None:
        self._checkpoint_sink = sink

    def set_work_budget_context(self, context: WorkBudgetContext) -> None:
        """Attach one immutable durable execution identity before model use."""
        current = getattr(self, "_work_budget_context", None)
        if current is not None and current != context:
            raise ValueError("Work budget context cannot be replaced during an execution")
        self._work_budget_context = context

    async def save_checkpoint(
        self, phase: str, confirmation: dict | None = None, *, completed_call: dict | None = None
    ) -> None:
        if self._checkpoint_sink is None:
            return
        from app.ai.chat_checkpoint import ChatCheckpointError, pack_checkpoint

        try:
            snapshot = pack_checkpoint(
                {
                    "phase": phase,
                    "messages": self.messages,
                    "pending_calls": self._checkpoint_pending,
                    "in_flight_call_id": self._checkpoint_in_flight,
                    "iteration": self._iteration,
                    "tokens_used": self.total_tokens,
                    "confirmation": confirmation,
                    "action_ids": getattr(self, "_checkpoint_action_ids", {}),
                    "completed_call": completed_call,
                    "runtime": {
                        "system_prompt": self._effective_system(),
                        "config_sha256": hashlib.sha256(
                            self._config.model_dump_json().encode()
                        ).hexdigest(),
                        "capability_scope": (
                            sorted(self._capability_scope)
                            if self._capability_scope is not None
                            else None
                        ),
                        "model_override": self._turn_model_override,
                        "response_budget": self._response_budget,
                    },
                }
            )
            await self._checkpoint_sink(snapshot)
        except Exception as exc:
            raise ChatCheckpointError("Chat checkpoint could not be persisted") from exc

    async def _call_for_compression(
        self,
        messages: list[dict],
        model: str,
        tools: list[dict],
    ) -> Any:
        """Async generator adapter used by ContextCompressor for summarisation calls."""
        config = self._config
        accumulated: list[str] = []

        async def _collect(token: str) -> None:
            accumulated.append(token)

        await _call_provider_streaming(
            messages,
            [],
            None,
            config,
            _collect,
            model_override=model,
            provider_override=config.compression_provider or config.worker_provider,
            disable_thinking_override=config.worker_disable_thinking,
            thinking_level_override=config.worker_thinking_level,
            budget_context=getattr(self, "_work_budget_context", None),
        )
        for chunk in accumulated:
            yield chunk

    async def _log_action(self, **kwargs: Any) -> None:
        """Persist agent step to DB (fire-and-forget)."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{self._config.backend_url.rstrip('/')}/api/agent-actions",
                    json={"session_id": self._session_id, **kwargs},
                    headers=internal_headers(),
                )
        except Exception as exc:
            log_degraded("agent_loop.action_log", exc)

    def _accumulate_usage(self, message: dict | None) -> None:
        """Fold one LLM call's token usage (if any) into self.total_tokens.

        No-op when the provider didn't attach "_usage" (Б15 covers Ollama
        only in this pass) — total_tokens then stays {0, 0}, an honest
        "unknown", not a wrong number.
        """
        usage = (message or {}).get("_usage")
        if not isinstance(usage, dict):
            return
        self.total_tokens["input_tokens"] += int(usage.get("input_tokens") or 0)
        self.total_tokens["output_tokens"] += int(usage.get("output_tokens") or 0)

    async def _init_mcp(self) -> None:
        """Lazy-init MCP tools on first message (async-safe)."""
        if self._mcp_initialised:
            return
        self._mcp_initialised = True
        servers = self._config.mcp_servers or []
        if not servers:
            return
        try:
            from app.ai.mcp_client import load_mcp_tools

            mcp_tools, mcp_handlers = await load_mcp_tools(servers)
            self._tools.extend(mcp_tools)
            # load_mcp_tools must retain its live callables for the process-level
            # mcp_capability registry.  Chat receives only gateway descriptors:
            # no configured or built-in MCP callable is reachable directly.
            for tool_name in mcp_handlers:
                self._skill_map[tool_name] = {
                    "name": "mcp",
                    "method": "POST",
                    "path": "/api/agent/cap/mcp",
                    "gate_actions": ["*"],
                    "_mcp_action": tool_name,
                }
            if mcp_tools:
                logger.info("mcp_tools_loaded", count=len(mcp_tools))
        except Exception as exc:
            logger.warning("mcp_init_failed", error=str(exc))
            await self._send(
                {
                    "type": "system_warning",
                    "code": "mcp_init_failed",
                    "message": f"MCP инструменты не загружены: {exc}. Инструменты MCP недоступны в этой сессии.",
                }
            )

    def _rebuild_runtime_components(self, config: BuiltinAgentConfig) -> None:
        """Rebuild tools/system/dependencies when runtime agent config changes."""
        self._config = config
        exposed = set(self._config.exposed_skills)
        self._tools, self._skill_map = _load_agent_skills(
            expose_filter=exposed if exposed else None
        )
        self._system = _load_system_prompt(self._config)
        self._approval_gates = set(self._config.approval_gates)
        self._pending_approval_id: str | None = None

        from app.ai.context_compressor import ContextCompressor

        self._compressor = (
            ContextCompressor(
                model=_get_agent_model(self._config),
                threshold_percent=self._config.context_compression_threshold,
                compression_model=self._config.compression_model,
            )
            if self._config.context_compression_enabled
            else None
        )

        from app.ai.memory_manager import MemoryManager

        self._memory_mgr = MemoryManager(
            base_url=self._config.backend_url,
            headers=internal_headers(),
        )
        # Re-init MCP tools with updated server config on next message.
        self._mcp_initialised = False

    def _refresh_runtime_config(self) -> None:
        """Reload config and skill registry when either changes, without reconnect."""
        latest_config = get_builtin_agent_config()
        config_changed = latest_config.model_dump(mode="json") != self._config.model_dump(
            mode="json"
        )
        current_mtime = _registry_mtime()
        registry_changed = current_mtime != self._registry_mtime
        if not config_changed and not registry_changed:
            return
        self._rebuild_runtime_components(latest_config)
        self._registry_mtime = current_mtime
        logger.info(
            "agent_runtime_config_reloaded",
            model=_get_agent_model(self._config),
            provider=self._config.provider,
            exposed_skills=len(self._config.exposed_skills),
            registry_reloaded=registry_changed,
        )

    def hydrate_history(self, messages: list[dict[str, str]]) -> None:
        """Restore chat-local dialogue context from persisted messages."""
        self.messages = [
            {"role": msg["role"], "content": msg["content"]}
            for msg in messages
            if msg.get("role") in {"user", "assistant"} and msg.get("content")
        ]
        self._trim_history()

    def recent_dialogue(self, limit: int = 20) -> list[dict[str, str]]:
        """Recent user/assistant turns from the compression-aware message history.

        Single source of truth for dialogue context — the orchestrator planner
        uses this instead of its own list so both stay in sync as the executor
        compresses long conversations.
        """
        turns = [
            {"role": str(m.get("role")), "content": str(m.get("content") or "")}
            for m in self.messages
            if m.get("role") in {"user", "assistant"} and m.get("content")
        ]
        return turns[-limit:]

    def record_external_turn(self, user_text: str, assistant_text: str) -> None:
        """Record a turn answered outside the executor (secretary direct path).

        Keeps the dialogue history coherent for future planning and feeds the
        episodic memory exactly like a normal executor turn.
        """
        self.messages.append({"role": "user", "content": user_text})
        self.messages.append({"role": "assistant", "content": assistant_text})
        self._trim_history()
        self._remember_latest_turn(assistant_text)

    def inject_orchestrator_hint(self, hint: str) -> None:
        """Inject an orchestrator plan hint as a system message before the next user turn."""
        self.messages.append({"role": "system", "content": hint})

    def set_capability_scope(self, names: set[str] | None) -> None:
        """Limit a headless session to these capabilities (plus the core set).

        The chat employee has no scope and sees every tool; a narrow job such
        as drafting an e-mail keeps to the tools it needs.
        """
        self._capability_scope = frozenset(names) if names is not None else None

    def set_response_budget(self, max_tokens: int) -> None:
        """Set the per-turn max response tokens (clamped to a sane range)."""
        self._response_budget = max(256, min(int(max_tokens), 16384))

    def set_model_override(self, model: str | None) -> None:
        """Set a per-turn worker model. None → the configured worker/model."""
        self._turn_model_override = (model or "").strip() or None

    # Capabilities a scoped session can always use.
    # sheets are a safe scratch area (no production DB writes).
    _CORE_CAPABILITIES = frozenset({"workspace", "memory", "search", "sheets", "procedures"})

    def _tools_for_turn(self) -> list[dict]:
        """Every tool, or the scoped set for a narrow headless session.

        MCP tools and tools outside the capability registry pass through.
        """
        scope = self._capability_scope
        if scope is None or gateway_config.skills_mode != "capabilities":
            return self._with_deferred_tools(self._tools)

        def _tool_name(tool: dict) -> str:
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            return str(fn.get("name") or "")

        capability_names = set(_load_capabilities()[1].keys())
        visible = scope | self._CORE_CAPABILITIES
        return [
            tool
            for tool in self._tools
            if _tool_name(tool) not in capability_names or _tool_name(tool) in visible
        ]

    def _effective_system(self) -> str:
        """Base system prompt plus live date grounding plus the per-turn role
        context (if any).

        Found via live testing: nothing anywhere in this codebase told the
        model what today's date actually is. Relative-date tool arguments
        ("напомни завтра") are computed from the model's own training-time
        sense of "now" — confirmed wrong by a full year in a live test — not
        from the deployment's real clock. Recomputed on every call (not
        baked in once at session start) so a session spanning midnight still
        sees the correct day.

        Ф7 (AGENT_AUTONOMY_ROADMAP.md): also appends the agent_tone style
        hint (if any) — a suffix, same mechanism as role_context below, not
        a rewrite of the base prompt. Read fresh from self._config each call
        (not baked into self._system at _rebuild_runtime_components time)
        for the same reason _today_context is recomputed here rather than
        cached: a config change should take effect on the very next turn,
        not require a session restart.
        """
        if getattr(self, "_restored_system", None) is not None:
            return self._restored_system
        from app.ai.input_sanitizer import UNTRUSTED_NOTE

        system = f"{self._system}\n\n{_today_context()}\n\n{UNTRUSTED_NOTE}"
        tone_hint = _tone_style_hint(getattr(self._config, "agent_tone", "neutral"))
        if tone_hint:
            system = f"{system}\n\n{tone_hint}"
        return system

    def _call_note(self) -> str:
        """What changes from call to call, said at the end of the request so
        the head stays the same and the server reuses it."""
        note = _now_note()
        steps_left = getattr(self, "_steps_left", None)
        if steps_left is not None and steps_left <= STEPS_LEFT_NUDGE:
            # T8a (E52): drafts never got written — the steps went on side
            # lookups (requisites, price history, document searches) until
            # the turn ran out. Say so while there is still room to act.
            note = (
                f"{note} Осталось шагов: {steps_left}. Хватит собирать сведения: "
                "выполни просьбу пользователя тем, что уже известно, а чего не хватает — "
                "назови в ответе."
            )
        return note

    def _messages_for_call(self) -> list[dict]:
        draft = getattr(self, "_completion_draft", None)
        if draft is not None:
            # The answer the model was about to give, then the check: kept out
            # of the history, so a reply "ГОТОВО" leaves no trace in it.
            return [
                *self.messages,
                {"role": "assistant", "content": draft},
                {"role": "system", "content": f"{self._call_note()}\n\n{COMPLETION_CHECK_NOTE}"},
            ]
        return [*self.messages, {"role": "system", "content": self._call_note()}]

    def _needs_completion_check(self) -> bool:
        """The turn is ending, has changed nothing and was not checked yet."""
        if getattr(self, "_completion_checked", True):
            return False
        if self._capability_scope is not None:
            # A narrow headless job (an e-mail text) returns text by design.
            return False
        if (getattr(self, "_steps_left", 0) or 0) < 2:
            return False
        for message in self.messages[self._turn_start() + 1 :]:
            if any(_changes_something(call) for call in message.get("tool_calls") or []):
                return False
        return True

    async def on_user_message(self, content: str) -> None:
        self._restored_system = None
        self._refresh_runtime_config()
        # Procedures the owner approved since the prompt was built join its
        # index; an unchanged set leaves the prompt (and its cache) as it was.
        from app.ai.procedures import refresh_learned

        if await refresh_learned():
            self._system = _load_system_prompt(self._config)
        await self._init_mcp()
        # Одобрение действует на ход, а не навсегда: новое сообщение человека
        # начинает новый ход, и прошлое «да» его не покрывает.
        self._granted_approvals.clear()
        # W5: pages read in this turn, one number each for the whole turn.
        self.web_sources.reset()
        message = {"role": "user", "content": content}
        self.messages.append(message)
        self._turn_user_message = message
        self._turn_reads = {}
        self._turn_writes = 0
        self._completion_checked = False
        self._completion_draft = None
        self._trim_history()
        await self._read_references()
        await self._run()

    # An @ reference in the chat names the exact record (hermes-agent's context
    # references): its get runs before the model's first call, through the
    # same journaled path as the model's own calls and as the person, so
    # visibility holds. The model starts with the record instead of searching
    # for it by a number and taking a look-alike.
    _REFERENCE_READS = {
        "invoice": ("invoices", "get", "invoice_id"),
        "document": ("documents", "get", "document_id"),
        "supplier": ("suppliers", "get", "supplier_id"),
    }

    def set_turn_references(self, references: Any) -> None:
        valid = []
        for ref in references if isinstance(references, list) else []:
            if not isinstance(ref, dict) or ref.get("type") not in self._REFERENCE_READS:
                continue
            try:
                ref_id = str(uuid.UUID(str(ref.get("id"))))
            except ValueError:
                continue
            if all(r["id"] != ref_id for r in valid):
                valid.append({"type": ref["type"], "id": ref_id})
        self._turn_references = valid[:10]

    async def _read_references(self) -> None:
        references = getattr(self, "_turn_references", None) or []
        self._turn_references = []
        if not references:
            return
        calls = []
        for ref in references:
            capability, action, key = self._REFERENCE_READS[ref["type"]]
            calls.append(
                {
                    "id": f"ref_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": capability,
                        "arguments": {"action": action, key: ref["id"]},
                    },
                }
            )
        self.messages.append({"role": "assistant", "content": "", "tool_calls": calls})
        await self._execute_tools_sequential(calls, 0)

    def _turn_start(self) -> int:
        """Index of the human message that started this turn (by identity)."""
        marker = getattr(self, "_turn_user_message", None)
        for index, message in enumerate(self.messages):
            if message is marker:
                return index
        return max((i for i, m in enumerate(self.messages) if m.get("role") == "user"), default=-1)

    async def resume_checkpoint(self, payload: dict) -> None:
        """Continue only a validated pending batch; never re-submit the user prompt."""
        from app.domain.chat_continuation import (
            validate_current_config,
            validate_verified_commit_executor_state,
        )

        self._refresh_runtime_config()
        validate_current_config(payload, self._config)
        if payload.get("phase") == "verified_commit_ready":
            validate_verified_commit_executor_state(payload)
        await self._init_mcp()
        runtime = payload["runtime"]
        self._restored_system = runtime["system_prompt"]
        self.messages = json.loads(json.dumps(payload["messages"]))
        scope = runtime.get("capability_scope")
        self._capability_scope = frozenset(scope) if scope is not None else None
        self._turn_model_override = runtime["model_override"]
        self._response_budget = runtime["response_budget"]
        self.total_tokens = dict(payload["tokens_used"])
        self._iteration = int(payload["iteration"])
        self._granted_approvals.clear()
        self._pending_args_override = None
        await self._execute_tools_sequential(
            payload["pending_calls"], self._iteration, action_ids=payload.get("action_ids")
        )
        await self._run(start_iteration=self._iteration + 1, restored=True)

    async def _publish_canvas(
        self,
        block: dict[str, Any],
        *,
        canvas_id: str | None = None,
        append: bool = True,
    ) -> None:
        try:
            async with httpx.AsyncClient(
                timeout=float(self._config.backend_timeout_seconds)
            ) as client:
                await client.post(
                    f"{self._config.backend_url.rstrip('/')}/api/canvas/publish",
                    json={"canvas_id": canvas_id, "block": block, "append": append},
                    headers=internal_headers(),
                )
        except Exception as exc:
            log_degraded("agent_loop.canvas_publish", exc)
        await self._send(
            {
                "type": "canvas",
                "canvas_id": canvas_id,
                "block": block,
                "append": append,
            }
        )

    async def on_approval(
        self,
        approved: bool,
        approval_id: str | None = None,
        db_id: str | None = None,
        args_override: dict | None = None,
    ) -> None:
        if self._pending_approval_id and approval_id != self._pending_approval_id:
            await self._send(
                {
                    "type": "approval_ignored",
                    "approval_id": approval_id,
                    "message": "Approval decision does not match the active request.",
                }
            )
            return
        # Человек поправил письмо прямо в карточке подтверждения: содержимое
        # изменилось, значит изменился и его отпечаток. Раньше единственным
        # способом поправить формулировку было отклонить, объяснить словами и
        # ждать нового черновика — полный круг генерации ради одной строки.
        if approved and args_override:
            self._pending_args_override = dict(args_override)
        if self._approval_future and not self._approval_future.done():
            self._approval_future.set_result(approved)

    async def request_confirmation(self, prompt: str, meta: dict | None = None) -> bool:
        """Ask the user a yes/no question, reusing the approval future channel.

        Lightweight (no DB approval row) — used by explainable recipe replay to
        confirm a learned shortcut before it has earned silent trust. Times out
        to False (defer to the normal path) so a missing user never blocks.
        """
        approval_id = str(uuid.uuid4())
        self._pending_approval_id = approval_id
        self._approval_future = asyncio.get_event_loop().create_future()
        await self._send(
            {
                "type": "approval_request",
                "tool": "recipe_replay",
                "preview": prompt,
                "approval_id": approval_id,
                **(meta or {}),
            }
        )
        try:
            return await asyncio.wait_for(
                self._approval_future,
                timeout=float(self._config.approval_timeout_seconds),
            )
        except TimeoutError:
            self._approval_future = None
            return False
        finally:
            self._pending_approval_id = None

    def _remember_latest_turn(self, delivered_text: str) -> None:
        if not self._config.memory_enabled or not delivered_text:
            return
        latest_user = next(
            (m.get("content", "") for m in reversed(self.messages) if m.get("role") == "user"),
            "",
        )
        asyncio.create_task(
            self._memory_mgr.sync_turn(
                str(latest_user or ""),
                delivered_text,
                session_id=self._session_id,
            )
        )

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _inject_rating_hint(self) -> None:
        """Append tool preference hint from rating history to the system message."""
        try:
            from app.ai.orchestrator_memory import build_tool_preference_hint

            last_user = next(
                (
                    str(m.get("content", ""))
                    for m in reversed(self.messages)
                    if m.get("role") == "user"
                ),
                "",
            )
            if not last_user:
                return
            candidate_skills = list(self._skill_map.keys())
            hint = build_tool_preference_hint(last_user, "general", candidate_skills)
            if not hint:
                return
            # Find and update existing system message or append to first message
            for msg in self.messages:
                if msg.get("role") == "system":
                    if hint not in str(msg.get("content", "")):
                        msg["content"] = str(msg.get("content", "")) + f"\n\n{hint}"
                    return
        except Exception as exc:
            log_degraded("agent_loop.rating_hint", exc)

    async def _inject_learning_rules(self) -> None:
        """Inject active learned rules into the system prompt.

        Two kinds of active ``TechnologyLearningRule`` are consumed:
        - nomenclature rules (default) — domain field guidance, injected globally;
        - behavioural rules (``rule_type == "behavior"``) — corrections to how the
          agent should act, injected ONLY when relevant to the current request
          (matched on field_name / metadata.trigger_keywords) so the system
          prompt is not flooded with every rule on every turn.
        """
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(
                    f"{self._config.backend_url.rstrip('/')}/api/technology/learning-rules",
                    params={"status": "active", "limit": 50},
                    # Without the service headers every turn got 401 and ran
                    # without its learned rules, silently (live, 2026-10-20).
                    headers=internal_headers(),
                )
                if resp.status_code != 200:
                    log_degraded(
                        "agent_loop.learning_rules",
                        RuntimeError(f"HTTP {resp.status_code}"),
                    )
                    return
                rules: list[dict] = (resp.json() or {}).get("items") or []
            if not rules:
                return

            user_text = _normalize_ru_yo(
                next(
                    (
                        str(m.get("content") or "")
                        for m in reversed(self.messages)
                        if m.get("role") == "user"
                    ),
                    "",
                ).lower()
            )

            def _behavior_is_relevant(rule: dict) -> bool:
                # Triggers come from metadata.trigger_keywords. field_name is a
                # label/category, not a trigger. No triggers → global guidance.
                meta = rule.get("metadata") or rule.get("metadata_") or {}
                triggers = (
                    [str(t) for t in (meta.get("trigger_keywords") or [])]
                    if isinstance(meta, dict)
                    else []
                )
                if not triggers:
                    return True
                return any(_normalize_ru_yo(t.lower()) in user_text for t in triggers if t)

            nomenclature: list[str] = []
            behavioural: list[str] = []
            for r in rules:
                obs = (r.get("replacement_value") or "").strip()
                if not obs:
                    continue
                if str(r.get("rule_type") or "") == "behavior":
                    if _behavior_is_relevant(r):
                        behavioural.append(f"- {obs}")
                else:
                    tool = (r.get("field_name") or "").strip()
                    nomenclature.append(f"- При использовании [{tool}]: {obs}")

            sections: list[str] = []
            if behavioural:
                sections.append(
                    "## Усвоенные поправки поведения (применимы к этому запросу):\n"
                    + "\n".join(behavioural[:10])
                )
            if nomenclature:
                sections.append(
                    "## Усвоенные правила номенклатуры:\n" + "\n".join(nomenclature[:20])
                )
            if not sections:
                return
            block = "\n\n".join(sections)
            for msg in self.messages:
                if msg.get("role") == "system":
                    if block not in str(msg.get("content", "")):
                        msg["content"] = str(msg.get("content", "")) + f"\n\n{block}"
                    return
        except Exception as exc:
            log_degraded("agent_loop.learning_rules", exc)

    async def _try_fast_intent(self) -> bool:
        """Deterministic fast-path for high-confidence count questions.

        Skips the whole LLM tool-calling loop (and memory/hint injections) for
        unambiguous "сколько X" queries — a pure speed win on weak local models.
        Returns True when the turn was fully handled. Generic: no hardcoded
        product categories (see ``fast_intent_router``).
        """
        from app.ai.fast_intent_router import match_fast_intent

        content = next(
            (
                str(m.get("content") or "")
                for m in reversed(self.messages)
                if m.get("role") == "user"
            ),
            "",
        )
        if not content:
            return False
        intent = match_fast_intent(content)
        if intent is None:
            return False
        skill = self._skill_map.get(intent.capability)
        if not skill:
            return False  # capability not exposed / registry mode → defer to LLM

        from app.ai.result_cache import cache_get, cache_set

        cache_key = f"{intent.capability}:{intent.action}:{intent.search_term or ''}"

        # Cache hit → instant answer, no backend round-trip.
        cached = cache_get(cache_key)
        if cached is not None:
            await self._send({"type": "text", "content": cached})
            self._remember_latest_turn(cached)
            return True

        await self._send({"type": "tool_call", "tool": intent.capability, "args": intent.args})
        budget_context = getattr(self, "_work_budget_context", None)
        result = await execute_skill(
            skill,
            intent.args,
            self._config,
            budget_context=budget_context,
        )
        await self._send({"type": "tool_result", "tool": intent.capability, "result": result})
        if budget_context is not None:
            budget_context.raise_if_stopped()
        if isinstance(result, dict) and result.get("error"):
            return False  # never answer with a wrong count on error — let the LLM try
        total = extract_list_count(result)
        if total is None:
            return False  # unreadable/failed result — let the LLM handle it
        if intent.capability == "warehouse":
            answer = f"{intent.entity_label[:1].upper()}{intent.entity_label[1:]}: {total}."
        else:
            answer = f"Всего {intent.entity_label}: {total}."
        cache_set(cache_key, answer)
        await self._send({"type": "text", "content": answer})
        self._remember_latest_turn(answer)
        return True

    async def _run(self, *, start_iteration: int = 0, restored: bool = False) -> None:
        try:
            if not self._config.enabled:
                await self._send(
                    {
                        "type": "error",
                        "content": "Встроенный агент отключен в настройках.",
                    }
                )
                return

            # Deterministic fast-path: skip the LLM for high-confidence count questions.
            prep: dict[str, float] = {}
            mark = time.perf_counter()
            if not restored and await self._try_fast_intent():
                return
            prep["fast_intent"] = time.perf_counter() - mark

            if not restored:
                # One line per turn with what the setup before the first model
                # call cost: the first turn of a fresh worker spent ~11 s here.
                for name, step in (
                    ("memory", self._append_memory_context),
                    ("rating_hint", self._inject_rating_hint),
                    ("learning_rules", self._inject_learning_rules),
                ):
                    mark = time.perf_counter()
                    await step()
                    prep[name] = time.perf_counter() - mark
                logger.info(
                    "agent_turn_prep",
                    **{f"{k}_ms": int(v * 1000) for k, v in prep.items()},
                )

            consecutive_empty_responses = 0
            seen_reads: set[str] = set()
            fruitless_streak = 0
            for iteration in range(start_iteration, self._config.max_steps):
                self._iteration = iteration
                self._steps_left = self._config.max_steps - iteration
                budget_context = getattr(self, "_work_budget_context", None)
                if budget_context is not None:
                    budget_context.raise_if_stopped()

                # Context compression before each LLM call
                if self._compressor and self._compressor.should_compress(self.messages):
                    logger.info(
                        "compressing context",
                        session=self._session_id,
                        iteration=iteration,
                    )
                    await self._send(
                        {
                            "type": "status",
                            "content": "Сжимаю контекст сессии…",
                        }
                    )
                    self.messages = await self._compressor.compress(
                        self.messages,
                        self._call_for_compression,
                    )

                t_start = time.time()
                accumulated_text: list[str] = []

                async def on_token(token: str) -> None:
                    accumulated_text.append(token)

                # Thinking-model keepalive: send a status frame at most every 15 seconds
                # while the model emits reasoning_content (think phase).  This prevents
                # Traefik (default idle timeout ~180 s) from dropping the WebSocket.
                _last_thinking_ping: list[float] = [0.0]

                async def _on_thinking(chunk: str) -> None:
                    now = time.time()
                    if now - _last_thinking_ping[0] >= 15.0:
                        _last_thinking_ping[0] = now
                        try:
                            await self._send(
                                {
                                    "type": "status",
                                    "content": "Модель думает…",
                                }
                            )
                        except Exception:
                            pass

                model_override, provider_override, disable_thinking, thinking_level = (
                    _turn_model_overrides(self._config)
                )
                # A headless turn (an e-mail draft) may name its own model.
                if self._turn_model_override:
                    model_override = self._turn_model_override
                message = await _call_provider_streaming(
                    self._messages_for_call(),
                    self._tools_for_turn(),
                    self._effective_system(),
                    self._config,
                    on_token,
                    model_override=model_override,
                    provider_override=provider_override,
                    disable_thinking_override=disable_thinking,
                    thinking_level_override=thinking_level,
                    on_thinking=_on_thinking,
                    max_tokens=self._response_budget,
                    budget_context=budget_context,
                )
                self._accumulate_usage(message)
                duration_ms = int((time.time() - t_start) * 1000)
                tool_calls = message.get("tool_calls") or []
                full_text = "".join(accumulated_text)

                asyncio.create_task(
                    self._log_action(
                        iteration=iteration,
                        action_type="llm_call",
                        content_text=full_text[:2000] if full_text else None,
                        model_name=model_override or _get_agent_model(self._config),
                        duration_ms=duration_ms,
                    )
                )

                if not tool_calls:
                    if not full_text.strip():
                        consecutive_empty_responses += 1
                        logger.warning(
                            "agent_empty_llm_response",
                            session_id=self._session_id,
                            iteration=iteration,
                            consecutive_empty=consecutive_empty_responses,
                        )
                        if consecutive_empty_responses >= 2:
                            await self._send(
                                {
                                    "type": "error",
                                    "content": (
                                        "Модель вернула пустой ответ после вызова инструмента. "
                                        "Попробуйте повторить запрос или выбрать другую модель агента."
                                    ),
                                }
                            )
                            break
                        # Nudge the next iteration so model finishes with either
                        # the next tool call or a final textual answer.
                        self.messages.append(
                            {
                                "role": "system",
                                "content": (
                                    "Продолжи выполнение задачи: используй уже полученные "
                                    "результаты инструментов и выдай следующий шаг "
                                    "или финальный ответ пользователю."
                                ),
                            }
                        )
                        self._trim_history()
                        continue
                    consecutive_empty_responses = 0
                    if self._completion_draft is not None:
                        # The check got no call: the answer it asked about stands.
                        full_text, self._completion_draft = self._completion_draft, None
                    elif self._needs_completion_check():
                        self._completion_checked = True
                        self._completion_draft = full_text
                        continue
                    if budget_context is not None:
                        budget_context.raise_if_stopped()
                    if self._hit_token_limit(message):
                        continued = await self._continue_truncated_answer(full_text, message)
                        if continued:
                            full_text = continued
                        else:
                            full_text = (
                                full_text.rstrip()
                                + "\n\n_(Ответ оборвался на пределе длины — скажи «продолжи».)_"
                            )
                    delivered_text = await self._deliver_final_content(full_text)
                    self._record_assistant_reply(delivered_text)
                    # Fire-and-forget: index this turn into memory
                    self._remember_latest_turn(delivered_text)
                    break

                # The check led to a call: the draft was not the answer.
                self._completion_draft = None
                self.messages.append(message)

                # План — ДО выполнения, а не по факту. Раньше о замысле агента
                # можно было судить только по уже сделанным вызовам: «сделал не
                # то» обнаруживалось после того, как сделал. Показываем список
                # намерений словами; остановить ход человек может кнопкой
                # «Стоп», которая уже есть.
                await self._announce_plan(tool_calls, iteration)

                from app.ai.tool_parallelism import should_parallelize

                if should_parallelize(tool_calls):
                    results = await self._execute_tools_parallel(tool_calls, iteration)
                else:
                    results = await self._execute_tools_sequential(tool_calls, iteration)

                # A valid v1 nonterminal result is an execution boundary, not
                # conversational context for another model/tool turn.  The
                # executor has already retained the exact recipient envelope.
                if self._contains_nonterminal_v1_result(results):
                    break

                # A question with answer buttons ends the turn: the person's
                # choice is the next message (hermes-agent's clarify).
                question = clarify_question(tool_calls, results)
                if question is not None:
                    text = clarify_text(question)
                    await self._send({"type": "text", "content": text})
                    # After the text: the buttons attach to that message.
                    await self._send({"type": "clarify", **question})
                    delivered_text = text
                    self._record_assistant_reply(delivered_text)
                    self._remember_latest_turn(delivered_text)
                    break

                # A desktop publish ends the tool phase: one tool-less call
                # answers the whole request. Delivering the publish message
                # itself lost the rest ("и скажи, что с этим делать" — the
                # verifier blocked the turn), and letting the model keep its
                # tools republished the table four times and ended on "Теперь
                # привяжу…" (both live 2026-10-11).
                publish_reply = self._terminal_publish_reply(results)
                if publish_reply:
                    await self._force_final_answer(
                        instruction=(
                            f"Результат уже на рабочем столе: {publish_reply} "
                            "Ответь пользователю текстом на весь его запрос: кратко "
                            "назови опубликованное и ответь на всё остальное, о чём "
                            "он просил. Таблицу не пересказывай и не повторяй. "
                            "НЕ вызывай инструменты — только текст."
                        ),
                        fallback=publish_reply,
                    )
                    break

                calls = []
                for tc, (_name, result) in zip(tool_calls, results, strict=False):
                    fn = tc.get("function") or {}
                    arguments = fn.get("arguments") or {}
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except (TypeError, ValueError):
                            arguments = {}
                    calls.append((str(fn.get("name") or ""), arguments, result))
                verdict = fruitless_reads(calls, seen_reads)
                if verdict:
                    fruitless_streak += 1
                elif verdict is False:
                    fruitless_streak = 0
                if fruitless_streak == FRUITLESS_ITERATIONS:
                    # E52 run 7: three empty context lookups (invoices, requests,
                    # contracts of the supplier) ended a turn that only had the
                    # draft left to write. Say so and let the model act.
                    logger.info("agent_search_fruitless", iteration=iteration)
                    self.messages.append(
                        {
                            "role": "system",
                            "content": (
                                "Последние вызовы повторяют уже полученное или ничего "
                                "не находят — новых сведений этими поисками не будет. "
                                "Если для задачи всё нужное уже есть — выполни её. "
                                "Если нет — не ищи дальше, а ответь пользователю: что "
                                "сделано, чего найти не удалось и что нужно от него."
                            ),
                        }
                    )
                if fruitless_streak >= FRUITLESS_STOP:
                    logger.info("agent_search_exhausted", iteration=iteration)
                    await self._force_final_answer(
                        instruction=(
                            "Последние поиски повторяют уже сделанные или ничего не "
                            "находят — искать дальше бесполезно. Ответь пользователю "
                            "по тому, что уже узнал: что сделано, что найти не "
                            "удалось и что для этого нужно от него. НЕ вызывай "
                            "инструменты — только текст."
                        ),
                    )
                    break
            else:
                # max_steps exhausted while the model was still calling tools:
                # force a final textual answer from the gathered results instead
                # of ending the turn silently (which left the user with no reply).
                await self._force_final_answer()

        except Exception as e:
            logger.error(
                "agent_loop_error",
                error_type=type(e).__name__,
                error=str(e),
                model=self._config.worker_model if self._config else None,
                provider=_get_agent_provider(self._config) if self._config else None,
            )
            asyncio.create_task(
                self._log_action(
                    iteration=self._iteration,
                    action_type="error",
                    error=str(e),
                )
            )
            try:
                await self._send({"type": "error", "content": f"Ошибка агента: {e}"})
            except Exception:
                pass
        finally:
            try:
                await self._send({"type": "done"})
            except Exception:
                pass

    def _record_assistant_reply(self, text: str) -> None:
        """Положить финальный ответ агента в историю хода.

        Ответ исполнителя в историю не попадал: в неё уходило только сообщение
        с вызовами инструментов. Из-за этого агент не помнил, что сам только
        что сказал человеку, — а именно на это человек и отвечает «да». Путь
        секретаря такую запись делал давно (record_external_turn), путь
        исполнителя — нет.
        """
        if not text or not str(text).strip():
            return
        if (
            self.messages
            and self.messages[-1].get("role") == "assistant"
            and self.messages[-1].get("content") == text
        ):
            return
        self.messages.append({"role": "assistant", "content": text})
        self._trim_history()

    async def _deliver_final_content(self, full_text: str) -> str:
        text = (full_text or "").strip()
        if not text:
            return ""

        # A table in the reply goes to the desktop; any other text stays in the
        # chat. Whether a long answer belongs on the desktop is the model's
        # call (workspace.general): keywords read «без таблицы» as a table
        # request and moved the answer away (live 2026-10-05).
        parsed_table = _parse_markdown_table(text)
        if parsed_table and self._turn_published_tool_table():
            # The real block is already on the desktop; the text stays a reply.
            await self._send({"type": "text", "content": text})
            return text
        if parsed_table:
            title, columns, rows = parsed_table
            await self._publish_canvas(
                {
                    "type": "table",
                    "title": title,
                    "columns": columns,
                    "rows": rows,
                },
                canvas_id=_agent_canvas_id("llm-table"),
                append=False,
            )
            # Keep the words around the table: "marked 2 invoices, here they
            # are" lost everything but the row count (E49 live run), so the
            # owner never learned what had been changed.
            prose = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("|")
            ).strip()
            pointer = f"Таблицу ({len(rows)} строк) открыл на Рабочем столе."
            summary = f"{prose}\n\n{pointer}" if prose else pointer
            await self._send({"type": "text", "content": summary})
            return summary

        await self._send({"type": "text", "content": text})
        return text

    def _hit_token_limit(self, message: dict) -> bool:
        reason = str((message or {}).get("_finish_reason") or "").lower()
        return reason in {"length", "max_tokens", "max_output_tokens"}

    async def _continue_truncated_answer(self, full_text: str, message: dict) -> str | None:
        """One continuation when the answer hit max_tokens mid-sentence.

        Live W4 (Strata Swift): the reply ended on «указывается в паспорте/»
        and was delivered as a finished answer — the user got half a
        sentence with no sign anything was missing. finish_reason=length is
        a fact of the response, not a guess from the wording: the model is
        asked once to finish the thought, within the same turn budget. If
        that fails, the caller marks the cut instead of hiding it.
        """
        self.messages.append(message)
        self.messages.append(
            {
                "role": "user",
                "content": (
                    "Твой предыдущий ответ оборвался на пределе длины. "
                    "Продолжи его РОВНО с места обрыва и закончи мысль кратко "
                    "(несколько предложений). Не повторяй уже сказанное и не "
                    "вызывай инструменты."
                ),
            }
        )
        acc: list[str] = []

        async def _on_token(token: str) -> None:
            acc.append(token)

        try:
            more = await _call_provider_streaming(
                self._messages_for_call(),
                [],
                self._effective_system(),
                self._config,
                _on_token,
                disable_thinking_override=True,
                max_tokens=min(1024, self._response_budget),
                budget_context=getattr(self, "_work_budget_context", None),
            )
            self._accumulate_usage(more)
        except Exception as exc:  # noqa: BLE001
            logger.warning("answer_continuation_failed", error=str(exc)[:200])
            return None
        extra = "".join(acc).strip() or str(more.get("content") or "").strip()
        self.messages.pop()  # the continuation request is not part of the dialogue
        if not extra:
            return None
        return f"{full_text.rstrip()} {extra}".strip()

    async def _force_final_answer(
        self, *, instruction: str | None = None, fallback: str | None = None
    ) -> None:
        """Produce a final user-facing reply when the step budget is exhausted.

        Makes one tool-less LLM call so the model summarises the results it has
        already gathered (instead of the turn ending silently). Falls back to a
        plain message if even that yields nothing — the turn must never go quiet.
        """
        self.messages.append(
            {
                "role": "system",
                "content": instruction
                or (
                    "Достигнут лимит шагов. Сформулируй краткий финальный ответ "
                    "пользователю на основе уже полученных результатов инструментов. "
                    "НЕ вызывай инструменты — только текст."
                ),
            }
        )
        acc: list[str] = []

        async def _on_token(token: str) -> None:
            acc.append(token)

        msg: dict = {}
        try:
            msg = await _call_provider_streaming(
                self._messages_for_call(),
                [],  # no tools → forces a textual answer
                self._effective_system(),
                self._config,
                _on_token,
                disable_thinking_override=True,
                max_tokens=self._response_budget,
                budget_context=getattr(self, "_work_budget_context", None),
            )
            self._accumulate_usage(msg)
        except Exception as e:  # noqa: BLE001
            logger.warning("force_final_answer_failed", error=str(e), session_id=self._session_id)

        text = "".join(acc).strip()
        if not text and isinstance(msg, dict):
            text = str(msg.get("content") or "").strip()
        if text:
            await self._deliver_final_content(text)
            self._record_assistant_reply(text)
            self._remember_latest_turn(text)
        elif fallback:
            await self._deliver_final_content(fallback)
            self._remember_latest_turn(fallback)
        else:
            # The silent model must not hide what already happened: a turn
            # that changed a record and then ran out of steps said only "could
            # not finish" (E49 live run), and the owner had no way to know.
            done = performed_changes(self._judged_messages(), self._turn_start())
            content = "Не удалось полностью завершить задачу за отведённое число шагов. "
            if done:
                content += (
                    "При этом уже выполнено: "
                    + ", ".join(done)
                    + ". Проверьте результат и уточните, что осталось сделать."
                )
            else:
                content += "Уточните запрос или разбейте его на части."
            await self._send({"type": "text", "content": content})

    def _deferred_names(self) -> set[str]:
        config = getattr(self, "_config", None)
        deferred = set(getattr(config, "deferred_capabilities", None) or [])
        return {name for name in deferred if name in getattr(self, "_skill_map", {})}

    def _with_deferred_tools(self, tools: list[dict]) -> list[dict]:
        """Rarely used capabilities stay out of every request; one `tools`
        entry names them, so the list (and the cached head of the request)
        does not change when one of them is needed."""
        deferred = self._deferred_names()
        if not deferred:
            return tools

        def _name(tool: dict) -> str:
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            return str(fn.get("name") or "")

        kept = [tool for tool in tools if _name(tool) not in deferred]
        lines = []
        for tool in tools:
            if _name(tool) in deferred:
                description = str((tool.get("function") or {}).get("description") or "")
                first = description.split(". ")[0].split("\n")[0].strip()
                lines.append(f"{_name(tool)} — {first[:160]}")
        return kept + [
            {
                "type": "function",
                "function": {
                    "name": "tools",
                    "description": (
                        "Редкие инструменты, которых нет в списке выше. Нужен один из них — "
                        "action=describe с capability вернёт его описание и параметры, "
                        "затем action=call с capability и arguments (как у обычного "
                        "вызова, с action внутри) выполнит его. Инструменты из основного списка "
                        "(почта, счета, поставщики…) вызывай напрямую — не через tools и не через "
                        "mcp: mcp — только внешние MCP-серверы.\n" + "\n".join(sorted(lines))
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "description": "describe | call"},
                            "capability": {"type": "string"},
                            "arguments": {
                                "type": "object",
                                "description": "call: аргументы инструмента",
                            },
                        },
                        "required": ["action", "capability"],
                    },
                },
            }
        ]

    def _describe_deferred(self, capability: str) -> dict:
        for tool in self._tools:
            fn = tool.get("function") or {}
            if fn.get("name") == capability:
                return {
                    "status": "ok",
                    "capability": capability,
                    "description": fn.get("description"),
                    "parameters": fn.get("parameters"),
                }
        return {
            "status": "error",
            "error_code": "unknown_capability",
            "message": f"Нет такого инструмента: {capability}",
            "available": sorted(self._deferred_names()),
        }

    async def _execute_single_tool(self, tc: dict, iteration: int) -> tuple[str, dict, str]:
        """Execute one tool call and return (fn_name, result, tool_call_id).

        Does NOT append to messages. The tool_call_id is threaded back so the
        result message can be linked to its originating call (OpenAI spec
        requires it; Anthropic matches tool_result.tool_use_id by id, not order).
        """
        budget_context = getattr(self, "_work_budget_context", None)
        if budget_context is not None:
            budget_context.raise_if_stopped()
        fn = tc.get("function", {})
        fn_name = fn.get("name", "")
        tc_id = tc.get("id") or ""
        raw_args = fn.get("arguments", {})
        if isinstance(raw_args, dict):
            # A copy: the call is already journaled with these exact arguments;
            # stripping target_match out of its body in place changed its
            # digest, and the checkpoint before the owner's confirmation
            # failed as "binding changed" (E52, once a run since 2026-10-11).
            args = json.loads(json.dumps(raw_args, default=str))
        else:
            try:
                args = json.loads(raw_args or "{}")
            except (json.JSONDecodeError, TypeError):
                # Surface a structured error so the model can self-correct by
                # re-issuing the call with valid JSON, instead of silently
                # executing with empty args or crashing the whole turn.
                result = {
                    "error_code": "bad_arguments",
                    "error": "Аргументы инструмента не являются валидным JSON.",
                    "hint": "Повтори вызов с корректным JSON-объектом аргументов.",
                }
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id

        # A deferred capability: describe answers here; call becomes the real
        # call, so every check below (gates, guesses, journal) applies to it.
        if fn_name == "tools":
            capability = str(args.get("capability") or "")
            if args.get("action") == "call" and capability in self._deferred_names():
                inner = args.get("arguments")
                fn_name, args = capability, dict(inner) if isinstance(inner, dict) else {}
            else:
                result = (
                    self._describe_deferred(capability)
                    if args.get("action") == "describe"
                    else {
                        "status": "error",
                        "error_code": "bad_arguments",
                        "message": "action: describe или call; capability — из списка tools",
                        "available": sorted(self._deferred_names()),
                    }
                )
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id

        asyncio.create_task(
            self._log_action(
                iteration=iteration,
                action_type="tool_call",
                tool_name=fn_name,
                tool_args=args,
            )
        )
        await self._send({"type": "tool_call", "tool": fn_name, "args": args})

        skill = self._skill_map.get(fn_name)
        original_name = skill["name"] if skill else fn_name.replace("__", ".")
        execution_args = _skill_execution_args(skill, args) if skill else args

        # Re-read approval_gates from latest config at every tool call (not cached from session start).
        from app.ai.agent_config import get_builtin_agent_config as _get_latest_config
        from app.ai.policy_engine import check_tool_execution

        current_gates = set((_get_latest_config()).approval_gates)

        # Capabilities mode: check gate_actions declared in capabilities.yml.
        # "*" gates every action (used by "mcp", Б17) — mirrors the wildcard
        # capability_router._enforce_capability_policy applies at the actual
        # HTTP boundary. That boundary is the real backstop either way (a miss
        # here just means the LLM sees a raw 423 instead of a proper
        # approval-request UX), but checking it here too keeps the two in
        # sync instead of silently relying on the second one to catch it.
        cap_gate_actions = set()
        if budget_context is not None:
            budget_context.raise_if_stopped()
        if skill:
            cap_gate_actions = set(skill.get("gate_actions") or [])
        action_arg = execution_args.get("action", "")
        if action_arg and (action_arg in cap_gate_actions or "*" in cap_gate_actions):
            current_gates.add(original_name)
        definition = _tool_definition(original_name, execution_args)
        # A record named by its number where the endpoint takes an id is a
        # call that cannot succeed — refuse it before any confirmation card.
        if definition is not None and definition.path_params:
            from app.ai.output_shapes import action_uuid_path_params

            try:
                uuid_params = action_uuid_path_params().get(definition.name, frozenset())
            except Exception:  # noqa: BLE001 — no route table: let the endpoint judge
                uuid_params = frozenset()
            bad = [
                p
                for p in definition.path_params
                if p in uuid_params
                and isinstance(execution_args.get(p), str)
                and not _UUID_RE.match(execution_args[p].strip())
            ]
            if bad:
                result = {
                    "status": "error",
                    "error_code": "bad_arguments",
                    "message": (
                        f"{', '.join(bad)} — это идентификатор записи (UUID), а передано "
                        f"«{execution_args[bad[0]]}». Сначала найди запись поиском и возьми её id; "
                        "если записи не видно — скажи об этом пользователю."
                    ),
                }
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id
        if (
            definition is not None
            and definition.effect in {"write", "delete"}
            and definition.path_params
        ):
            missing = not_found_in_turn(
                [str(execution_args[p]) for p in definition.path_params if execution_args.get(p)],
                self._judged_messages(),
                self._turn_start(),
            )
            if missing is not None:
                result = {
                    "status": "error",
                    "error_code": "record_not_found",
                    "message": (
                        f"Запись {missing} в этом ходе не найдена (404): её нет или она вам не видна. "
                        "Изменять её нельзя — скажи пользователю, что записи не нашлось."
                    ),
                }
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id
        # T8c: after a refusal for lack of rights, no other change in this
        # turn — the employee reports the refusal instead of a substitute.
        if definition is not None and definition.effect != "read":
            refused = denied_writes(self._judged_messages(), self._turn_start())
            if refused and definition.name not in refused:
                result = {
                    "status": "blocked",
                    "error_code": "refused_earlier_in_turn",
                    "message": (
                        f"Ранее в этом ходе отказано в правах: {', '.join(refused)}. "
                        "Другие изменения вместо запрещённого не делаю. Сообщи пользователю "
                        "об отказе и о том, у кого есть права; ничего не подменяй."
                    ),
                }
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id
        # T5: a change aimed at a record the model chose itself (a look-alike,
        # one of several) is marked target_match="guess"; it never runs on the
        # model's say-so — the owner confirms the exact target first. The mark
        # is the agent's, not the recipient's, so it is never sent on.
        target_match = execution_args.get("target_match")
        if target_match is None:
            target_match = args.get("target_match")
        # The model also puts the mark inside body; there it used to reach the
        # recipient, which dropped it, so the guess ran unconfirmed.
        for holder in (execution_args, args):
            body = holder.get("body")
            if isinstance(body, dict) and "target_match" in body:
                if target_match is None:
                    target_match = body["target_match"]
                holder["body"] = {k: v for k, v in body.items() if k != "target_match"}
        if target_match is not None:
            execution_args = {k: v for k, v in execution_args.items() if k != "target_match"}
            args = {k: v for k, v in args.items() if k != "target_match"}
            if str(target_match).casefold() in GUESSED_TARGET_MARKS:
                current_gates.add(original_name)
        # T7b: whether the target is a guess is judged from this turn's reads,
        # whatever the model marked (E52: it changed a look-alike unmarked).
        guess_reason = guessed_target(
            original_name, execution_args, self._judged_messages(), self._turn_start()
        )
        if guess_reason is not None:
            current_gates.add(original_name)
            logger.info("guessed_target_gated", tool=original_name, reason=guess_reason)
        # T8b: a contact copied from someone else's or an outdated page.
        source_doubt = doubtful_source(
            original_name, execution_args, self._judged_messages(), self._turn_start()
        )
        if source_doubt is not None:
            current_gates.add(original_name)
            logger.info("doubtful_source_gated", tool=original_name, reason=source_doubt)
        # T7c: a field the request never named is the owner's call.
        extra_fields = unrequested_fields(
            original_name, execution_args, self._judged_messages(), self._turn_start()
        )
        if extra_fields:
            # The model hears it first and may drop them: E52 lost whole
            # changes to a confirmation card for a phone or a BIK written
            # next to the requested e-mail or account. The same fields again
            # are the model insisting — then they are the owner's call.
            warned = getattr(self, "_unrequested_warned", None)
            if warned is None:
                warned = self._unrequested_warned = set()
            warning_key = (self._turn_start(), original_name, tuple(extra_fields))
            if warning_key not in warned:
                warned.add(warning_key)
                logger.info("unrequested_fields_returned", tool=original_name, fields=extra_fields)
                result = {
                    "status": "error",
                    "error_code": "unrequested_fields",
                    "message": (
                        "Изменение НЕ выполнено: полей "
                        + ", ".join(extra_fields)
                        + " в просьбе пользователя нет. Повтори вызов без них. Если "
                        "они действительно нужны, повтори с ними — тогда изменение "
                        "уйдёт на подтверждение владельцу."
                    ),
                }
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id
            current_gates.add(original_name)
            logger.info("unrequested_fields_gated", tool=original_name, fields=extra_fields)
        # T7a: a second copy of something that already exists (the recipient
        # answered already_exists) is the owner's call, not the model's.
        body_arg = execution_args.get("body")
        if execution_args.get("allow_duplicate") is True or (
            isinstance(body_arg, dict) and body_arg.get("allow_duplicate") is True
        ):
            current_gates.add(original_name)

        policy = check_tool_execution(
            skill_name=original_name,
            args=execution_args,
            config=self._config,
            approval_gates=current_gates,
        )
        asyncio.create_task(
            self._log_action(
                iteration=iteration,
                action_type="policy_check",
                tool_name=original_name,
                tool_result={
                    "allowed": policy.allowed,
                    "risk_level": policy.risk_level,
                    "reason": policy.reason,
                    "required_approval": policy.required_approval,
                },
            )
        )
        if not policy.allowed:
            result = {
                "status": "blocked",
                "message": policy.reason,
                "risk_level": policy.risk_level,
                "required_approval": policy.required_approval,
            }
            await self._send({"type": "tool_result", "tool": fn_name, "result": result})
            return fn_name, result, tc_id

        approval_granted = False
        delegated = None
        if original_name in current_gates and "." not in original_name:
            from app.ai.actor_context import get_acting_user
            from app.domain.delegations import matching_delegation

            try:
                delegated = await matching_delegation(
                    get_acting_user(),
                    f"{original_name}.{execution_args.get('action', '')}",
                    execution_args,
                )
            except Exception:
                # An unavailable grant store cannot create implicit authority.
                delegated = None
        if delegated is not None:
            # Do not send approval proof: the gateway must recheck and consume
            # the grant atomically, including revocation and remaining budget.
            await self._send(
                {
                    "type": "approval_auto",
                    "tool": original_name,
                    "message": "Выполнение в рамках выданного разрешения.",
                    "delegation_id": str(delegated),
                }
            )
        elif (
            original_name in current_gates
            and self._approval_key(original_name, execution_args) in self._granted_approvals
        ):
            # Это же действие человек уже одобрил в этом ходе — повторный
            # запрос был бы вопросом о том, на что уже ответили.
            asyncio.create_task(
                self._log_action(
                    iteration=iteration,
                    action_type="approval_decision",
                    tool_name=original_name,
                    tool_result={"approved": True, "actor": "user:already_approved_this_turn"},
                )
            )
            approval_granted = True
        elif original_name in current_gates:
            asyncio.create_task(
                self._log_action(
                    iteration=iteration,
                    action_type="approval_request",
                    tool_name=original_name,
                    tool_args=execution_args,
                )
            )
            approved = await self._request_approval(original_name, execution_args)
            asyncio.create_task(
                self._log_action(
                    iteration=iteration,
                    action_type="approval_decision",
                    tool_name=original_name,
                    tool_result={"approved": approved},
                )
            )
            if not approved:
                result: dict = {"status": "rejected", "message": "Отклонено пользователем"}
                await self._send({"type": "tool_result", "tool": fn_name, "result": result})
                return fn_name, result, tc_id
            self._granted_approvals.add(self._approval_key(original_name, execution_args))
            approval_granted = True

        # Человек поправил содержимое в карточке — вызов уходит с новыми
        # аргументами (для письма это свежий expected_digest, иначе отправка
        # упрётся в 409 «черновик изменился»).
        if approval_granted and self._pending_args_override:
            if skill and skill.get("_mcp_action"):
                override = self._pending_args_override
                overridden_arguments = override.get("arguments")
                if isinstance(overridden_arguments, dict):
                    args = dict(overridden_arguments)
                else:
                    args = {**args, **override}
            else:
                args = {**args, **self._pending_args_override}
            self._pending_args_override = None

        if budget_context is not None:
            budget_context.raise_if_stopped()
        # Created already in this turn (same operation, same ids, moments and
        # addresses): a second create only reworded the first — seven reminders
        # for one invoice in a live run. Say so instead of creating again.
        key = creation_key(fn_name, args)
        earlier = prior_creation(self._judged_messages(), key, self._turn_start()) if key else None
        if earlier is not None:
            data = earlier.get("data") if isinstance(earlier.get("data"), dict) else earlier
            result = {
                "status": "already_done",
                "message": (
                    "Такая запись уже создана в этом ходе; повторно не создаю. "
                    "Если нужно изменить её — используй действие обновления."
                ),
                "existing_id": (data or {}).get("id"),
            }
            await self._send({"type": "tool_result", "tool": fn_name, "result": result})
            return fn_name, result, tc_id
        # The same read with the same arguments, nothing written since: its
        # answer is already above. E52 2026-10-19: procurement.list_requests
        # four times in a row instead of the drafts the task asked for.
        definition = _tool_definition(fn_name, args) if skill else None
        # computer_use is grant-bound, not path-bound: desktop_read/observe/
        # tabs always carry the same arguments, so the read-key looked
        # unchanged while the page changed under the agent (live W7: the
        # search results and the product page came back as "already_read"
        # of the previous page and the head value was never read).
        read_key = (
            f"{fn_name}\n{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"
            if definition is not None
            and definition.effect == "read"
            and original_name.split(".", 1)[0] != "computer_use"
            else None
        )
        turn_reads = getattr(self, "_turn_reads", {})
        turn_writes = getattr(self, "_turn_writes", 0)
        if read_key is not None and turn_reads.get(read_key) == turn_writes:
            result = {
                "status": "already_read",
                "message": (
                    "Этот запрос с теми же параметрами уже выполнен в этом ходе, и с тех "
                    "пор ничего не менялось — его ответ выше. Повтор ничего нового не "
                    "даст: действуй по полученному или ответь пользователю."
                ),
            }
            await self._send({"type": "tool_result", "tool": fn_name, "result": result})
            return fn_name, result, tc_id
        if skill:
            receipt_options = {}
            action_id = getattr(self, "_checkpoint_action_ids", {}).get(tc_id)
            attempt_id = getattr(self, "_recipient_attempt_id", None)
            if (
                action_id
                and attempt_id
                and (
                    (
                        skill.get("path") == "/api/agent/cap/agent_control"
                        and args.get("action") == "task_propose"
                    )
                    or (
                        skill.get("path") == "/api/agent/cap/warehouse"
                        and args.get("action") == "update_item"
                    )
                )
            ):
                receipt_options["idempotency_key"] = f"{action_id}:{attempt_id}"
            result = await execute_skill(
                skill,
                args,
                self._config,
                approval_granted=approval_granted,
                budget_context=budget_context,
                **receipt_options,
            )
        else:
            available = sorted(self._skill_map.keys())[:30]
            result = {
                "error_code": "unknown_skill",
                "error": f"Unknown skill: {fn_name}",
                "available_skills": available,
                "hint": "Проверь имя скилла — используй двойное подчёркивание вместо точки (например invoice__list).",
            }
        if read_key is not None:
            if not _failed(result) and not _job_running(result):
                turn_reads[read_key] = turn_writes
                self._turn_reads = turn_reads
        elif skill and not _failed(result):
            # Any other call may have changed what a read would return.
            self._turn_writes = turn_writes + 1

        asyncio.create_task(
            self._log_action(
                iteration=iteration,
                action_type="tool_result",
                tool_name=fn_name,
                tool_result=result if len(str(result)) < 2000 else {"truncated": True},
            )
        )
        if skill and not _failed(result):
            from app.ai.web_citations import number_sources

            try:
                number_sources(self.web_sources, original_name, execution_args, result)
            except Exception as exc:  # noqa: BLE001 — numbering never breaks a call
                log_degraded("agent_loop.web_citations", exc)
        await self._send({"type": "tool_result", "tool": fn_name, "result": result})
        return fn_name, result, tc_id

    async def _tool_result_to_history(
        self, result: dict, tool_call_id: str = "", *, preserve_exact: bool = False
    ) -> None:
        """Serialise a tool result for conversation history.

        Results exceeding VAULT_THRESHOLD are stored in Redis; the history
        receives a compact envelope (preview + vault_ref) instead of the full
        payload, keeping the context window thin as the dataset grows.
        """
        from app.ai.turn_vault import make_vault_envelope, should_vault, vault_store

        if not preserve_exact:
            result = mark_untrusted(_without_inline_files(result))
        content_json = json.dumps(result, ensure_ascii=False)
        if not preserve_exact and should_vault(content_json):
            try:
                ref = await vault_store(self._session_id, result)
                envelope = make_vault_envelope(result, ref)
                content_json = json.dumps(envelope, ensure_ascii=False)
            except Exception:
                # Vault unavailable: fall back to trimmed result
                pass
        msg: dict = {
            "role": "tool",
            "content": content_json if preserve_exact else _trim_tool_result(content_json),
        }
        if tool_call_id:
            msg["tool_call_id"] = tool_call_id
        self.messages.append(msg)

    # T8g: how long a turn waits for a background job it started itself.
    QUEUED_JOB_WAIT_S = 90.0
    QUEUED_JOB_POLL_S = 2.0

    async def _await_queued_job(self, result: dict) -> dict:
        """Wait, briefly, for the background job this call just queued.

        E52: asked for a price "in the catalog at this link", the employee
        queued a site crawl (about 40 s) and ended the turn before it finished,
        reporting nothing. A job that completes within the wait answers the
        call; one that does not leaves the honest "queued" result as before.
        """
        if not isinstance(result, dict):
            return result
        legacy = result.get("version") != 1
        if legacy:
            # A reviewed catalog receipt (crawl_site, attach_web_catalog):
            # {"status": "queued", "task_id": ...} — E52 ran out of steps
            # polling ingest_status while the crawl finished in ~25 s.
            task_id = result.get("task_id") if result.get("status") == "queued" else None
        elif result.get("status") == "partial" and result.get("error_code") == "job_queued":
            task_id = (result.get("checkpoint") or {}).get("task_id")
        else:
            task_id = None
        if not isinstance(task_id, str) or not task_id:
            return result
        from celery.result import AsyncResult

        from app.tasks.celery_app import celery_app

        job = AsyncResult(str(task_id), app=celery_app)
        budget_context = getattr(self, "_work_budget_context", None)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.QUEUED_JOB_WAIT_S
        await self._send({"type": "status", "content": "Жду завершения фоновой задачи…"})
        while loop.time() < deadline:
            if budget_context is not None:
                budget_context.raise_if_stopped()
            try:
                state = await asyncio.to_thread(lambda: job.state)
            except Exception as exc:  # noqa: BLE001 — no result store: keep "queued"
                logger.warning("queued_job_poll_failed", task_id=task_id, error=str(exc))
                return result
            if state in {"SUCCESS", "FAILURE", "REVOKED"}:
                break
            await asyncio.sleep(self.QUEUED_JOB_POLL_S)
        else:
            return result
        if legacy:
            outcome = await asyncio.to_thread(lambda: job.result)
            if state == "SUCCESS":
                return {**result, "status": "completed", "job_state": state, "job_result": outcome}
            return {
                **result,
                "status": "failed",
                "job_state": state,
                "job_error": str(outcome)[:300],
            }
        from app.ai.tool_result import ToolResult

        evidence = {**(result.get("evidence") or {}), "job_state": state}
        checkpoint = {**(result.get("checkpoint") or {}), "status": state.lower()}
        try:
            if state == "SUCCESS":
                payload = await asyncio.to_thread(lambda: job.result)
                data = {**(result.get("data") or {}), "status": "completed", "job_result": payload}
                done = ToolResult(
                    status="succeeded", data=data, evidence=evidence, checkpoint=checkpoint
                )
            else:
                error = str(await asyncio.to_thread(lambda: job.result))[:300]
                done = ToolResult(
                    status="failed",
                    data=result.get("data"),
                    error_code="job_failed",
                    evidence={**evidence, "job_error": error},
                    checkpoint=checkpoint,
                )
            return done.model_dump(mode="json")
        except Exception as exc:  # noqa: BLE001 — an odd payload keeps "queued"
            logger.warning("queued_job_result_rejected", task_id=task_id, error=str(exc))
            return result

    @staticmethod
    def _nonterminal_v1_status(result: object) -> str | None:
        """Return lifecycle status only for a valid v1 nonterminal envelope."""
        if not isinstance(result, dict) or "version" not in result:
            return None
        from app.ai.tool_result import normalize_tool_result

        normalized = normalize_tool_result(result)
        if normalized.status in {"partial", "waiting_approval", "outcome_unknown"}:
            return normalized.status
        return None

    @classmethod
    def _contains_nonterminal_v1_result(cls, results: list[tuple[str, dict]]) -> bool:
        return any(cls._nonterminal_v1_status(result) is not None for _name, result in results)

    async def _announce_plan(self, tool_calls: list[dict], iteration: int) -> None:
        """Сказать словами, что агент собирается сделать в этом шаге.

        Только когда шагов больше одного или действие необратимое: для
        одиночного «посмотрю список» объявление было бы шумом.
        """
        from app.ai.approval_preview import describe_call, is_irreversible

        steps: list[dict] = []
        for tc in tool_calls:
            fn = tc.get("function") or {}
            raw_name = str(fn.get("name") or "")
            skill = self._skill_map.get(raw_name)
            name = skill["name"] if skill else raw_name.replace("__", ".")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            steps.append(
                {
                    "tool": name,
                    "text": describe_call(name, args),
                    "irreversible": is_irreversible(name, args),
                }
            )

        if len(steps) < 2 and not any(s["irreversible"] for s in steps):
            return
        await self._send({"type": "plan", "iteration": iteration, "steps": steps})

    async def _execute_tools_sequential(
        self, tool_calls: list[dict], iteration: int, *, action_ids: dict | None = None
    ) -> list[tuple[str, dict]]:
        results: list[tuple[str, dict]] = []
        if self._checkpoint_sink is not None:
            for call in tool_calls:
                if not call.get("id"):
                    call["id"] = str(uuid.uuid4())
            self._checkpoint_action_ids = {
                call["id"]: (action_ids or {}).get(call["id"], str(uuid.uuid4()))
                for call in tool_calls
            }
            self._checkpoint_pending = list(tool_calls)
            self._checkpoint_in_flight = None
            await self.save_checkpoint("tools_planned")
        for tc in tool_calls:
            if self._checkpoint_sink is not None:
                self._checkpoint_in_flight = tc["id"]
                await self.save_checkpoint("tool_started")
            fn_name, result, tc_id = await self._execute_single_tool(tc, iteration)
            result = await self._await_queued_job(result)
            results.append((fn_name, result))
            nonterminal_status = self._nonterminal_v1_status(result)
            await self._tool_result_to_history(
                result, tc_id, preserve_exact=nonterminal_status is not None
            )
            if self._checkpoint_sink is not None:
                self._checkpoint_pending = self._checkpoint_pending[1:]
                self._checkpoint_in_flight = None
                # One explicit confirmation never authorizes another call with
                # identical arguments later in the same resumed turn.
                self._granted_approvals.clear()
                await self.save_checkpoint(
                    "tool_recorded",
                    completed_call={
                        "action_id": self._checkpoint_action_ids[tc["id"]],
                        "call_id": tc["id"],
                        "result": result,
                    },
                )
                # Only a valid v1 envelope has lifecycle semantics here.  Raw
                # legacy maps remain ordinary history, including a coincidental
                # ``status`` field; they cannot silently change durable control
                # flow.  This happens only after history, checkpoint and action
                # journal persistence have completed.
                if nonterminal_status is not None:
                    from app.ai.chat_checkpoint import (
                        ChatNonterminalToolResult,
                        ChatWaitingApprovalToolResult,
                    )

                    if nonterminal_status == "waiting_approval":
                        function = tc.get("function")
                        if not isinstance(function, dict):
                            raise ChatNonterminalToolResult(result)
                        raise ChatWaitingApprovalToolResult(
                            result,
                            action_id=self._checkpoint_action_ids[tc["id"]],
                            call_id=tc["id"],
                            function=dict(function),
                        )
                    if nonterminal_status in {"partial", "outcome_unknown"}:
                        raise ChatNonterminalToolResult(result)
                budget_context = getattr(self, "_work_budget_context", None)
                if budget_context is not None:
                    budget_context.raise_if_stopped()
            else:
                budget_context = getattr(self, "_work_budget_context", None)
                if budget_context is not None:
                    budget_context.raise_if_stopped()
            if self._checkpoint_sink is None and nonterminal_status is not None:
                # Non-checkpointed sessions have no durable replay boundary,
                # but must still stop before another tool or LLM turn.
                break
            self._trim_history()
        return results

    async def _execute_tools_parallel(
        self, tool_calls: list[dict], iteration: int
    ) -> list[tuple[str, dict]]:
        if self._checkpoint_sink is not None:
            # Until parallel completion is journaled atomically, keep durable
            # calls sequential so each snapshot has one unambiguous frontier.
            return await self._execute_tools_sequential(tool_calls, iteration)
        # A requested parallel batch cannot know its first result before all
        # effects have been dispatched.  Degrade it to the serial frontier so
        # a v1 nonterminal outcome can stop the tail before it starts.
        await self._send({"type": "tools.parallel_degraded", "count": len(tool_calls)})
        return await self._execute_tools_sequential(tool_calls, iteration)

    @staticmethod
    def _terminal_publish_reply(results: list[tuple[str, dict]]) -> str | None:
        """The ready message of a single desktop publish, else None."""
        if len(results) != 1:
            return None
        _fn, res = results[0]
        res = _published_payload(res)
        if res is not None and res.get("message"):
            return str(res["message"])
        return None

    def _turn_published_tool_table(self) -> bool:
        """A tool already published a block on the desktop in this turn.

        Read from this turn's tool messages, so it survives a checkpoint
        restore. A markdown table in the final text is then the model's
        retelling of that block, not data: publishing it replaced the real
        SQL table with a made-up one ("(данные по 4 адресам)", live 2026-10-07).
        """
        for message in reversed(self.messages):
            role = message.get("role")
            if role == "user":
                return False
            if role != "tool":
                continue
            try:
                payload = json.loads(message.get("content") or "")
            except (TypeError, ValueError):
                continue
            if _published_payload(payload) is not None:
                return True
        return False

    _EXPLICIT_SEND_RE = re.compile(
        r"(отправ|пошл[иёе]|разошл|send|отош)[а-яё]*[\s\S]{0,60}"
        r"(письм|сообщени|email|e-mail|мейл|запрос|кп|коммерческ)",
        re.IGNORECASE,
    )

    # Короткое согласие в ответ на показанный черновик. Намеренно узкий
    # список: это ответ «да» на конкретный вопрос, а не разговорное «ладно»
    # посреди обсуждения.
    _CONFIRMATION_RE = re.compile(
        r"^\W*(да|ага|угу|ок|окей|хорошо|давай(те)?|подтвержда[юе][а-яё]*|"
        r"отправ(ляй|ь|ляйте|ьте)|поехали|верно|согласен|согласна|"
        r"yes|ok|okay|sure|confirm(ed)?|send( it)?)\W*$",
        re.IGNORECASE,
    )
    # Отрицание внутри короткого ответа отменяет согласие целиком: «да, но не
    # отправляй» — это отказ, а не подтверждение.
    _NEGATION_RE = re.compile(
        r"(\bне\b|\bнет\b|погод|подожд|стоп|отмен|don'?t|no\b|wait|cancel|stop)",
        re.IGNORECASE,
    )
    # Признак того, что предыдущий ход агента ЗАКОНЧИЛСЯ предложением
    # отправить письмо: без этого «да» относилось бы неизвестно к чему.
    _SEND_PROPOSAL_RE = re.compile(
        r"(подтвержда[ею]те?\s+отправк|подтвердит[ье]\s+отправк|отправ[а-яё]*\s*\?|"
        r"отправля[ею]м\?|(да|нет)\s*[/)]|черновик письма|вот что будет отправлено)",
        re.IGNORECASE,
    )

    @staticmethod
    def _approval_key(skill_name: str, args: dict) -> str:
        """Что именно человек одобрил — чтобы не спрашивать об этом дважды.

        Ключ описывает ПРЕДМЕТ действия, а не форму вызова. Модель, не поверив
        успешному ответу, переспрашивала отправку одного и того же черновика
        шестью разными наборами аргументов — человек шесть раз нажимал
        «Утверждено» на одно и то же письмо.

        Безопасность не слабеет: изменится черновик или получатель — изменится
        и ключ, и разрешение спросят заново. А подмену содержимого уже
        одобренного черновика ловит content_digest на стороне API.
        """
        # Dynamic MCP actions have no catalog-level identity field.  Bind reuse
        # to the complete gateway body so approval for one tool/argument set
        # cannot authorize another one in the same turn.
        if skill_name == "mcp":
            return f"mcp:{capability_args_digest(args)}"

        # Подтверждают КОНКРЕТНЫЙ текст: digest письма входит в ключ, поэтому
        # одобрение, данное на одно содержимое, не переносится на другое.
        # Раньше комментарий отсылал к content_digest «на стороне API», а тот
        # был необязательным параметром — круг замыкался на предположении,
        # которое никто не проверял.
        digest = args.get("expected_digest") or ""
        ident = args.get("draft_id") or args.get("id")
        if ident and digest:
            ident = f"{ident}@{digest}"
        if not ident:
            body = args.get("body")
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except Exception:
                    body = {}
            payload = body if isinstance(body, dict) else {}
            ident = json.dumps(
                {
                    "to": payload.get("to_addresses") or args.get("to_addresses"),
                    "subject": payload.get("subject") or args.get("subject"),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        return f"{skill_name}:{args.get('action') or ''}:{ident}"

    async def _request_approval(self, skill_name: str, args: dict) -> bool:
        from app.ai.approval_preview import build_preview

        # Карточка вместо json.dumps(args): человек, утверждающий отправку
        # письма, должен видеть письмо, а не draft_id и дайджест. Сырые
        # аргументы остаются внутри карточки для тех, кому они нужны.
        card = await build_preview(skill_name, args)
        preview = json.dumps(args, ensure_ascii=False, indent=2)

        db_id: str | None = None
        try:
            db_id = await _create_db_approval(skill_name, args, card)
        except Exception as exc:
            log_degraded("agent_loop.approval_create", exc, skill=skill_name)
        if _approval_action_type_for(skill_name, args) and not db_id:
            await self._send(
                {
                    "type": "approval_error",
                    "tool": skill_name,
                    "message": (
                        "Durable approval record was not created; gated action "
                        "is blocked fail-closed."
                    ),
                }
            )
            return False

        approved = False
        max_attempts = 2
        approval_id = str(uuid.uuid4())
        self._pending_approval_id = approval_id
        # Чтобы решение, принятое на странице согласований, нашло этот ход.
        self._pending_db_id = db_id
        for attempt in range(1, max_attempts + 1):
            self._approval_future = asyncio.get_event_loop().create_future()
            await self._send(
                {
                    "type": "approval_request",
                    "tool": skill_name,
                    "args": args,
                    "preview": preview,
                    "card": card.as_dict(),
                    # Необратимое действие никогда не проходит по «подтвердить
                    # всё»: письмо, платёж и удаление решаются поимённо.
                    "irreversible": card.irreversible,
                    "approval_id": approval_id,
                    "db_id": db_id,
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                }
            )
            try:
                approved = await asyncio.wait_for(
                    self._approval_future,
                    timeout=float(self._config.approval_timeout_seconds),
                )
                break
            except TimeoutError:
                self._approval_future = None
                if attempt < max_attempts:
                    await self._send(
                        {
                            "type": "approval_timeout",
                            "tool": skill_name,
                            "attempt": attempt,
                            "message": (
                                f"Запрос подтверждения для {skill_name!r} не получил ответа. "
                                f"Повторный запрос ({attempt + 1}/{max_attempts})…"
                            ),
                        }
                    )
                else:
                    await self._send(
                        {
                            "type": "approval_timeout",
                            "tool": skill_name,
                            "attempt": attempt,
                            "message": (
                                f"Запрос подтверждения для {skill_name!r} истёк {max_attempts} раза. "
                                "Действие отклонено автоматически."
                            ),
                        }
                    )
        self._approval_future = None
        self._pending_approval_id = None
        self._pending_db_id = None

        if db_id:
            try:
                await _decide_db_approval(db_id, approved)
            except Exception as exc:
                log_degraded("agent_loop.approval_decide", exc)

        return approved

    def _trim_history(self) -> None:
        keep = self._config.max_history_messages
        if len(self.messages) > keep:
            self.messages = self.messages[-keep:]
        # Eagerly prune old tool results: keep last 6 verbatim, replace older
        # ones with a stub. This is free (no LLM call) and prevents tool result
        # payloads from accumulating across turns.
        from app.ai.context_compressor import _PRUNED, _prune_old_tool_results

        # The checks of this turn judge by what was read, so they keep the
        # full results the model no longer sees (E52: the empty lookup of
        # EV-5801 was the 1st of 11 calls; stubbed, the reminder passed).
        full = getattr(self, "_full_tool_results", None)
        if full is None:
            full = self._full_tool_results = {}
        present: set[str] = set()
        for message in self.messages:
            call_id = message.get("tool_call_id")
            if message.get("role") != "tool" or not call_id:
                continue
            present.add(str(call_id))
            if message.get("content") != _PRUNED:
                full.setdefault(str(call_id), message.get("content"))
        for call_id in [c for c in full if c not in present]:
            del full[call_id]
        self.messages = _prune_old_tool_results(self.messages, keep_last=6)

    def _judged_messages(self) -> list[dict]:
        """The history with pruned tool results restored, for the checks."""
        from app.ai.context_compressor import _PRUNED

        full = getattr(self, "_full_tool_results", None) or {}
        return [
            {**m, "content": full[str(m.get("tool_call_id"))]}
            if m.get("role") == "tool"
            and m.get("content") == _PRUNED
            and str(m.get("tool_call_id")) in full
            else m
            for m in self.messages
        ]

    async def _append_memory_context(self) -> None:
        if not self._config.memory_enabled:
            return
        latest_user = next(
            (
                message.get("content", "")
                for message in reversed(self.messages)
                if message.get("role") == "user"
            ),
            "",
        )
        if not latest_user:
            return
        # Gate: skip RAG for pure workspace/flow queries answered from SQL.
        # Saves a vector search + reranker round-trip and keeps context clean.
        from app.ai import route_table

        if not route_table.needs_document_retrieval(latest_user):
            return
        try:
            context = await asyncio.wait_for(
                self._memory_mgr.prefetch(latest_user, session_id=self._session_id),
                timeout=12.0,
            )
        except TimeoutError:
            context = ""
        if not context:
            return
        self.messages.append(
            {
                "role": "system",
                "content": (
                    "Контекст из долговременной памяти проекта. Используй его как "
                    "справочный материал и проверяй через инструменты при критичных "
                    f"действиях.\n{context}"
                ),
            }
        )
        asyncio.create_task(
            self._log_action(
                iteration=self._iteration,
                action_type="memory_context",
                content_text=context[:2000],
            )
        )
        self._trim_history()


def _published_payload(payload: Any) -> dict | None:
    """The tool's own result when it published a desktop block, else None.

    Results arrive in the ToolResult v1 envelope; reading "status" at the top
    level saw "succeeded", never "published", so the publish fast path never
    fired and another model round retold the table (live 2026-10-07).
    """
    if isinstance(payload, dict) and payload.get("version") == 1 and "status" in payload:
        if payload.get("status") != "succeeded":
            return None
        payload = payload.get("data")
    if (
        isinstance(payload, dict)
        and payload.get("status") == "published"
        and payload.get("canvas_id")
    ):
        return payload
    return None


def extract_list_count(payload: Any) -> int | None:
    """Total of a list result, or None when it cannot be read.

    Tool results now arrive in the ToolResult v1 envelope
    ({"version": 1, "status", "data": {...}}); reading only the top level
    returned 0 for every list, and the count fast path answered
    "Всего поставщиков: 0." with 39 in the result (live 2026-10-05). An
    unreadable or failed result is None — never a confident zero.
    """
    if isinstance(payload, dict) and payload.get("version") == 1 and "status" in payload:
        if payload.get("status") != "succeeded":
            return None
        return extract_list_count(payload.get("data"))
    if isinstance(payload, dict):
        for key in ("total", "count", "items_total", "results_count"):
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        for list_key in ("items", "results", "data", "rows"):
            value = payload.get(list_key)
            if isinstance(value, list):
                return len(value)
        return None
    if isinstance(payload, list):
        return len(payload)
    return None


def _parse_markdown_table(
    text: str,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]] | None:
    lines = [line.strip() for line in text.splitlines()]
    start = -1
    for idx in range(len(lines) - 1):
        if "|" not in lines[idx] or "|" not in lines[idx + 1]:
            continue
        separator = lines[idx + 1].replace("|", "").replace(":", "").replace("-", "").strip()
        if not separator:
            start = idx
            break
    if start < 0:
        return None

    def split_row(line: str) -> list[str]:
        return [cell.strip() for cell in line.strip("|").split("|")]

    headers = split_row(lines[start])
    if len(headers) < 2:
        return None
    rows: list[dict[str, Any]] = []
    for line in lines[start + 2 :]:
        if "|" not in line:
            break
        cells = split_row(line)
        if len(cells) < 2:
            break
        row: dict[str, Any] = {}
        for col_idx, header in enumerate(headers):
            key = f"col_{col_idx + 1}"
            row[key] = cells[col_idx] if col_idx < len(cells) else ""
        rows.append(row)
    if not rows:
        return None
    columns = [
        {"key": f"col_{idx + 1}", "header": header or f"Колонка {idx + 1}", "type": "text"}
        for idx, header in enumerate(headers)
    ]
    title = "Таблица"
    for line in reversed(lines[:start]):
        clean = line.strip("#* ")
        if clean:
            title = clean[:120]
            break
    return title, columns, rows


# ── DB approval helpers ───────────────────────────────────────────────────────
# Maps skill names to ApprovalActionType enum values supported by the DB.
_APPROVAL_ACTION_TYPE_MAP: dict[str, str] = {
    "invoice.approve": "invoice.approve",
    "invoice.reject": "invoice.reject",
    "invoice.bulk_delete": "invoice.bulk_delete",
    "email.send": "email.send",
    "anomaly.resolve": "anomaly.resolve",
    "norm.activate_rule": "norm.activate_rule",
    "compare.decide": "compare.decide",
    "warehouse.confirm_receipt": "warehouse.confirm_receipt",
    "payment.mark_paid": "payment.mark_paid",
    "procurement.send_rfq": "procurement.send_rfq",
    "bom.approve": "bom.approve",
    "bom.create_purchase_request": "bom.create_purchase_request",
    "tech.process_plan_approve": "tech.process_plan_approve",
    "tech.norm_estimate_approve": "tech.norm_estimate_approve",
    "tech.learning_rule_activate": "tech.learning_rule_activate",
}

_CAPABILITY_APPROVAL_ACTION_TYPE_MAP: dict[tuple[str, str], str] = {
    ("invoices", "approve"): "invoice.approve",
    ("invoices", "reject"): "invoice.reject",
    ("invoices", "bulk_delete"): "invoice.bulk_delete",
    ("email", "send"): "email.send",
    ("anomalies", "resolve"): "anomaly.resolve",
    ("normalization", "activate_rule"): "norm.activate_rule",
    ("analytics", "compare_decide"): "compare.decide",
    ("analytics", "table_apply_diff"): "table.apply_diff",
    ("warehouse", "confirm_receipt"): "warehouse.confirm_receipt",
    ("payments", "mark_paid"): "payment.mark_paid",
    ("procurement", "send_rfq"): "procurement.send_rfq",
    ("tech", "bom_approve"): "bom.approve",
    ("tech", "bom_purchase_request"): "bom.create_purchase_request",
    ("tech", "process_plan_approve"): "tech.process_plan_approve",
    ("tech", "norm_estimate_approve"): "tech.norm_estimate_approve",
    ("tech", "learning_rule_activate"): "tech.learning_rule_activate",
}


def _approval_action_type_for(skill_name: str, args: dict) -> str | None:
    action = str(args.get("action") or "")
    return _APPROVAL_ACTION_TYPE_MAP.get(skill_name) or _CAPABILITY_APPROVAL_ACTION_TYPE_MAP.get(
        (skill_name, action)
    )


async def _create_db_approval(skill_name: str, args: dict, card=None) -> str | None:
    """Create an Approval record in DB and return its ID.

    ``card`` — человекочитаемое описание (app.ai.approval_preview). Оно
    сохраняется в context, чтобы список ожидающих решений (/inbox,
    /approvals) показывал «Отправить письмо · Ромекс», а не имя действия и
    набор идентификаторов.
    """
    action_type = _approval_action_type_for(skill_name, args)
    if not action_type:
        return None  # DB enum doesn't support this gate yet (Этап 10)

    entity_id_str = (
        args.get("invoice_id")
        or args.get("document_id")
        or args.get("anomaly_id")
        or args.get("receipt_id")
        or args.get("schedule_id")
        or args.get("request_id")
        or args.get("bom_id")
        or args.get("plan_id")
        or args.get("estimate_id")
        or args.get("rule_id")
        or args.get("entity_id")
        or str(uuid.uuid4())
    )
    try:
        entity_id = str(uuid.UUID(str(entity_id_str)))
    except ValueError:
        entity_id = str(uuid.uuid4())

    entity_type = action_type.split(".", 1)[0]

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{get_builtin_agent_config().backend_url.rstrip('/')}/api/approvals",
            json={
                "action_type": action_type,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "requested_by": "sveta",
                "context": {
                    **args,
                    **(
                        {
                            "title": card.title,
                            "subtitle": card.subtitle,
                            "irreversible": card.irreversible,
                            "preview_card": card.as_dict(),
                        }
                        if card is not None
                        else {}
                    ),
                },
            },
            headers=internal_headers(),
        )
        if resp.status_code == 201:
            return resp.json().get("id")
    return None


async def _decide_db_approval(approval_id: str, approved: bool) -> None:
    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.post(
            f"{get_builtin_agent_config().backend_url.rstrip('/')}/api/approvals/"
            f"{approval_id}/decide",
            json={
                "status": "approved" if approved else "rejected",
                "decided_by": "user",
            },
            headers=internal_headers(),
        )
