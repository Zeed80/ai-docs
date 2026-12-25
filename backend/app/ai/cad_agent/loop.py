"""Main agentic digitization loop with native/JSON tool protocols, checkpoints, and resume."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import structlog

from app.ai.cad_agent.arbiter import (
    ArbiterVerdict,
    evaluate_agent_outcome_async,
)
from app.ai.cad_agent.budget import CadAgentBudget
from app.ai.cad_agent.context import compact_context
from app.ai.cad_agent.methods import format_methods_index
from app.ai.cad_agent.tools import CadToolRegistry, build_default_core_registry
from app.ai.cad_agent.trace import CadAgentTracer
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    ChatMessage,
    ImagePart,
    ProposedToolCall,
    TextPart,
)

logger = structlog.get_logger(__name__)

CheckpointFn = Callable[[CadAgentWorkspace, dict[str, Any]], Awaitable[None]]
CancelCheckFn = Callable[[], Awaitable[bool]]

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


@dataclass
class CadAgentRunResult:
    workspace: CadAgentWorkspace
    verdict: ArbiterVerdict
    steps_executed_this_run: int
    total_steps: int
    stop_reason: str
    trace: list[dict[str, Any]]


def _extract_json_tool_call(text: str) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Parse ``{"tool": "<name>", "arguments": {...}}`` from markdown fence or raw JSON."""
    raw = (text or "").strip()
    if not raw:
        return None, None, "Пустой ответ модели"
    candidates: list[str] = [m.group(1).strip() for m in _JSON_BLOCK_RE.finditer(raw)]
    if not candidates:
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end > start:
            candidates.append(raw[start : end + 1])
    if not candidates:
        return None, None, 'Не найден JSON-блок вида ```json {"tool": ..., "arguments": {...}} ```'

    last_err = "Невалидный JSON"
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError as exc:
            last_err = f"Ошибка JSON: {exc.msg}"
            continue
        if not isinstance(obj, dict):
            last_err = "JSON должен быть объектом"
            continue
        tool_name = obj.get("tool") or obj.get("name")
        args = obj.get("arguments")
        if args is None:
            args = obj.get("args", {})
        if not isinstance(tool_name, str) or not tool_name.strip():
            last_err = "Отсутствует строковое поле 'tool'"
            continue
        if not isinstance(args, dict):
            last_err = "Поле 'arguments' должно быть JSON-объектом"
            continue
        return tool_name.strip(), args, None
    return None, None, last_err


def _build_default_system_prompt(
    registry: CadToolRegistry,
    *,
    tool_protocol: Literal["native", "json"],
) -> str:
    methods_idx = format_methods_index()
    lines = [
        "Ты — ведущий инженер-конструктор CAD. Твоя задача — оцифровать чертёж в точную 3D-модель (1:1 в мм) и чертёж ЕСКД.",
        "Принципы:",
        "- Все числа геометрии бери только из надписей или измерений листа; угаданное фиксируй через note.assumption.",
        "- Не выдумывай PMI и не подделывай проверку: итоговую приёмку всегда выполняет детерминированный арбитр.",
        "- Вызывай инструменты пошагово; когда модель готова — вызови finalize, когда 3D неопределимо (сборка, 2D-схема, один плоский вид без толщины) — вызови refuse.",
        "",
        "Библиотека методик (читай по необходимости через methods.read):",
        methods_idx,
    ]
    if tool_protocol == "json":
        tool_lines = [
            f"- `{t.name}`: {t.description} Схема: {json.dumps(t.to_tool_spec().input_schema, ensure_ascii=False)}"
            for t in registry.list_tools()
        ]
        lines.extend(
            [
                "",
                "ПРОТОКОЛ ВЫЗОВА ИНСТРУМЕНТОВ:",
                'На каждом шаге верни РОВНО ОДИН JSON-блок вида ```json\n{"tool": "<имя>", "arguments": {...}}\n```.',
                "Доступные инструменты:",
                *tool_lines,
            ]
        )
    return "\n".join(lines)


def _build_initial_messages(
    workspace: CadAgentWorkspace,
    system_prompt: str,
) -> list[ChatMessage]:
    msgs: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
    if workspace.step_history:
        # Resume after worker restart without replaying prior model calls
        recent_lines = [
            f"- Шаг {s.get('step')}: {s.get('tool')} (ok={s.get('ok')}) — {str(s.get('summary') or '')[:160]}"
            for s in workspace.step_history[-10:]
        ]
        resume_text = (
            f"Продолжение прогона после перезапуска воркера. Выполнено шагов: {len(workspace.step_history)}.\n"
            f"Лучшая сборка: {workspace.best_build_id or 'нет'}; "
            f"прочитаны методики: {', '.join(workspace.methods_read) or 'нет'}; "
            f"надписей в реестре: {len(workspace.label_registry)}; "
            f"допущений: {len(workspace.assumptions)}.\n"
            "Последние шаги:\n" + "\n".join(recent_lines) + "\n"
            "Продолжи работу с текущего состояния без повтора уже выполненных шагов."
        )
        msgs.append(ChatMessage(role="user", content=resume_text))
    else:
        passport_str = (
            json.dumps(workspace.seed_passport, ensure_ascii=False)
            if workspace.seed_passport
            else "нет"
        )
        hint = (
            f" Подсказка типа оцифровки: {workspace.digitization_type}."
            if workspace.digitization_type
            else ""
        )
        msgs.append(
            ChatMessage(
                role="user",
                content=(
                    f"Начни оцифровку листа (режим {workspace.mode}). Паспорт: {passport_str}.{hint} "
                    "Сначала получи обзор листа (sheet.overview) или изучи доступные данные."
                ),
            )
        )
    return msgs


async def run_cad_agent_loop(
    workspace: CadAgentWorkspace,
    *,
    router: Any,
    registry: CadToolRegistry | None = None,
    tracer: CadAgentTracer | None = None,
    system_prompt: str | None = None,
    tool_protocol: Literal["native", "json"] = "native",
    max_steps: int = 200,
    budget_s: float = 7200.0,
    max_images: int = 3,
    compact_every: int = 15,
    thinking: bool | None = None,
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None,
    max_output_tokens: int = 2048,
    on_checkpoint: CheckpointFn | None = None,
    is_cancelled: CancelCheckFn | None = None,
) -> CadAgentRunResult:
    """Execute the multi-step multimodal CAD digitization agent loop."""
    reg = registry or build_default_core_registry(router=router)
    tr = tracer or CadAgentTracer(generation_id=workspace.generation_id)
    sys_prompt = system_prompt or _build_default_system_prompt(reg, tool_protocol=tool_protocol)

    budget = CadAgentBudget(
        max_steps=max_steps,
        budget_s=budget_s,
        steps_used=workspace.completed_steps,
        elapsed_prior_s=workspace.elapsed_prior_s,
        input_tokens=workspace.total_input_tokens,
        output_tokens=workspace.total_output_tokens,
    )
    messages = _build_initial_messages(workspace, sys_prompt)
    tool_specs = reg.to_tool_specs() if tool_protocol == "native" else []

    steps_this_run = 0
    stop_reason = ""
    parse_retries = 0

    try:
        while True:
            if is_cancelled is not None and await is_cancelled():
                stop_reason = "cancelled_by_operator"
                break

            exhausted, reason = budget.is_exhausted()
            if exhausted:
                stop_reason = reason
                break

            messages = compact_context(
                messages,
                max_images=max_images,
                compact_every=compact_every,
                step=budget.steps_used,
            )

            req = AIRequest(
                task=AITask.CAD_SPEC_READ,
                messages=messages,
                tools=tool_specs,
                confidential=True,
                allow_cloud=False,
                thinking=thinking,
                thinking_level=thinking_level,
                max_output_tokens=max_output_tokens,
                inference_params={"temperature": 0.1 if thinking else 0.0},
            )
            t_call = time.monotonic()
            resp: AIResponse = await router.run(req)
            call_elapsed = time.monotonic() - t_call

            if resp.usage is not None:
                budget.record_usage(resp.usage.input_tokens, resp.usage.output_tokens)
                workspace.total_input_tokens = budget.input_tokens
                workspace.total_output_tokens = budget.output_tokens

            # Extract tool call according to protocol (native with JSON fallback, or pure JSON)
            selected_name: str | None = None
            selected_args: dict[str, Any] = {}
            selected_call_id = f"call_{budget.steps_used + 1}"
            parse_error: str | None = None

            if tool_protocol == "native" and resp.proposed_tool_calls:
                tc = resp.proposed_tool_calls[0]
                selected_name = tc.name
                selected_args = dict(tc.arguments or {})
                selected_call_id = tc.id or selected_call_id
            else:
                p_name, p_args, p_err = _extract_json_tool_call(resp.text or "")
                if p_name is not None and p_args is not None:
                    selected_name = p_name
                    selected_args = p_args
                else:
                    parse_error = p_err or "Не удалось распознать вызов инструмента"

            if selected_name is None:
                parse_retries += 1
                messages.append(ChatMessage(role="assistant", content=resp.text or ""))
                if parse_retries <= 2:
                    messages.append(
                        ChatMessage(
                            role="user",
                            content=(
                                f"Ошибка разбора вызова инструмента ({parse_error}). "
                                'Повтори ответ строго одним JSON-блоком ```json\n{"tool": "<имя>", "arguments": {...}}\n```.'
                            ),
                        )
                    )
                    continue
                stop_reason = f"tool_parse_failed: {parse_error}"
                break

            parse_retries = 0
            next_step = budget.steps_used + 1

            canonical_name, env = await reg.invoke(selected_name, selected_args, workspace)
            soft_warning = budget.record_step(
                tool_name=canonical_name,
                arguments=selected_args,
                ok=env.ok,
                error_head="" if env.ok else env.summary,
            )
            steps_this_run += 1
            workspace.elapsed_prior_s = budget.elapsed_s()

            trace_entry = await tr.record_step(
                step_index=next_step,
                tool_name=canonical_name,
                arguments=selected_args,
                ok=env.ok,
                summary=env.summary,
                warnings=env.warnings,
                image_b64=env.image_b64,
                elapsed_s=call_elapsed,
            )
            workspace.step_history.append(
                {
                    "step": next_step,
                    "tool": canonical_name,
                    "ok": env.ok,
                    "summary": env.summary[:300],
                    "thumbnail_ref": trace_entry.get("thumbnail_ref"),
                }
            )

            # Append assistant turn + tool response to conversation history
            if tool_protocol == "native" and resp.proposed_tool_calls:
                messages.append(
                    ChatMessage(
                        role="assistant",
                        content=resp.text or "",
                        tool_calls=[
                            ProposedToolCall(
                                id=selected_call_id,
                                name=resp.proposed_tool_calls[0].name,
                                arguments=selected_args,
                            )
                        ],
                    )
                )
                payload_text = json.dumps(env.to_public_dict(), ensure_ascii=False)
                if soft_warning:
                    payload_text += f"\n[ПРЕДУПРЕЖДЕНИЕ] {soft_warning}"
                payload_text += f"\n{budget.status_footer()}"
                tool_parts: list[TextPart | ImagePart] = [TextPart(text=payload_text)]
                if env.image_b64:
                    tool_parts.append(ImagePart(b64=env.image_b64, media_type="image/png"))
                messages.append(
                    ChatMessage(
                        role="tool",
                        tool_call_id=selected_call_id,
                        name=canonical_name,
                        content=tool_parts if env.image_b64 else payload_text,
                    )
                )
            else:
                messages.append(ChatMessage(role="assistant", content=resp.text or ""))
                payload_text = (
                    f"Результат `{canonical_name}`:\n"
                    f"{json.dumps(env.to_public_dict(), ensure_ascii=False)}"
                )
                if soft_warning:
                    payload_text += f"\n[ПРЕДУПРЕЖДЕНИЕ] {soft_warning}"
                payload_text += f"\n{budget.status_footer()}"
                if env.image_b64:
                    messages.append(
                        ChatMessage(
                            role="user",
                            content=[
                                TextPart(text=payload_text),
                                ImagePart(b64=env.image_b64, media_type="image/png"),
                            ],
                        )
                    )
                else:
                    messages.append(ChatMessage(role="user", content=payload_text))

            if on_checkpoint is not None:
                await on_checkpoint(workspace, trace_entry)

            if workspace.terminal_action is not None:
                stop_reason = str(workspace.terminal_action.get("action") or "terminal")
                break

        requested_build_id = (
            workspace.terminal_action.get("build_id")
            if isinstance(workspace.terminal_action, dict)
            and workspace.terminal_action.get("action") == "finalize"
            else None
        )
        verdict = await evaluate_agent_outcome_async(
            workspace,
            requested_build_id=requested_build_id,
            stop_reason=stop_reason,
        )
        return CadAgentRunResult(
            workspace=workspace,
            verdict=verdict,
            steps_executed_this_run=steps_this_run,
            total_steps=budget.steps_used,
            stop_reason=stop_reason,
            trace=list(tr.entries),
        )
    finally:
        if workspace.native_session_id:
            sid = workspace.native_session_id
            workspace.native_session_id = None
            try:
                from app.ai.cad_native.runner_client import delete_freecad_session

                await delete_freecad_session(sid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_agent.session_cleanup_failed", session_id=sid, error=str(exc))
