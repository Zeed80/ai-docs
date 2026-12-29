"""Main agentic digitization loop with native/JSON tool protocols, checkpoints, and resume."""

from __future__ import annotations

import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import structlog

from app.ai.cad_agent.arbiter import (
    ArbiterVerdict,
    check_ready_to_finalize,
    evaluate_agent_outcome_async,
    run_full_r1_checks_for_build,
)
from app.ai.cad_agent.budget import CadAgentBudget
from app.ai.cad_agent.context import compact_context, count_images_in_messages
from app.ai.cad_agent.prompts import (
    build_cad_agent_initial_user_message,
    build_cad_agent_system_prompt,
)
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
    mode: Literal["3d", "2d"] = "3d",
) -> str:
    return build_cad_agent_system_prompt(registry, tool_protocol=tool_protocol, mode=mode)


def _build_initial_messages(
    workspace: CadAgentWorkspace,
    system_prompt: str,
) -> list[ChatMessage]:
    user_text = build_cad_agent_initial_user_message(workspace)
    user_content: str | list[TextPart | ImagePart] = user_text
    if not workspace.step_history and workspace.start_packet_overview_b64:
        user_content = [
            TextPart(text=user_text),
            ImagePart(b64=workspace.start_packet_overview_b64, media_type="image/png"),
        ]
    return [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=user_content),
    ]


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
    max_output_tokens: int = 12288,
    stagnation_k: int = 25,
    on_checkpoint: CheckpointFn | None = None,
    is_cancelled: CancelCheckFn | None = None,
) -> CadAgentRunResult:
    """Execute the multi-step multimodal CAD digitization agent loop."""
    reg = registry or build_default_core_registry(router=router)
    tr = tracer or CadAgentTracer(generation_id=workspace.generation_id)
    sys_prompt = system_prompt or _build_default_system_prompt(
        reg, tool_protocol=tool_protocol, mode=workspace.mode
    )

    # R2.1: Deterministic turn-0 start packet without LLM calls for fresh 3D runs
    if (
        not workspace.step_history
        and workspace.prepared_png
        and workspace.mode == "3d"
        and not workspace.start_packet
    ):
        from app.ai.cad_agent.perception import prepare_turn0_start_packet

        try:
            prepare_turn0_start_packet(workspace)
        except Exception as exc:  # noqa: BLE001 — degrade gracefully with warning
            logger.warning("cad_agent.start_packet_failed", error=str(exc))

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
    last_prompt_tokens = 0

    try:
        while True:
            if is_cancelled is not None:
                _cancel_flag = is_cancelled()
                if inspect.isawaitable(_cancel_flag):
                    _cancel_flag = await _cancel_flag
                if _cancel_flag:
                    stop_reason = "cancelled_by_operator"
                    break

            exhausted, reason = budget.is_exhausted()
            if exhausted:
                stop_reason = reason
                break

            # Block-wise compaction (Section 4.8.1) + D-R4b token-budget guard: keep messages
            # append-only between boundaries for Strata KV-cache reuse, but compact aggressively
            # before approaching Strata's 256K context ceiling on long 150-200 step runs.
            image_high_water = max(max_images + 3, max_images * 2)
            periodic_compact = (
                budget.steps_used > 0
                and compact_every > 0
                and (budget.steps_used % compact_every == 0)
            )
            token_pressure = last_prompt_tokens >= 140_000 or len(messages) > 100
            if (
                periodic_compact
                or token_pressure
                or count_images_in_messages(messages) > image_high_water
            ):
                messages = compact_context(
                    messages,
                    max_images=max_images,
                    compact_every=compact_every,
                    step=budget.steps_used,
                    pin_first_overview=True,
                    aggressive=token_pressure,
                )

            # R2.5: Ensure >= 8192 tokens remain for code/tool output after thinking reserve
            if thinking is False:
                eff_max_output_tokens = max(8192, int(max_output_tokens))
                inf_params: dict[str, Any] = {"temperature": 0.0}
            else:
                eff_max_output_tokens = max(12288, int(max_output_tokens))
                reasoning_reserve = min(4096, max(2048, eff_max_output_tokens - 8192))
                inf_params = {"reasoning_budget_tokens": reasoning_reserve}

            req = AIRequest(
                task=AITask.CAD_SPEC_READ,
                messages=messages,
                tools=tool_specs,
                confidential=True,
                allow_cloud=False,
                thinking=thinking,
                thinking_level=thinking_level,
                max_output_tokens=eff_max_output_tokens,
                inference_params=inf_params,
            )
            t_call = time.monotonic()
            try:
                resp: AIResponse = await router.run(req)
            except Exception as exc:  # noqa: BLE001 — D-R4b emergency context compaction retry
                err_low = str(exc).lower()
                if "exceeds the context window" in err_low or "context length" in err_low:
                    messages = compact_context(
                        messages,
                        max_images=max(1, max_images - 1),
                        compact_every=1,
                        step=max(1, budget.steps_used),
                        max_old_tool_chars=240,
                        pin_first_overview=True,
                        aggressive=True,
                    )
                    workspace.add_warning("context_window_emergency_compaction")
                    req = req.model_copy(update={"messages": messages})
                    resp = await router.run(req)
                else:
                    raise
            call_elapsed = time.monotonic() - t_call

            if resp.usage is not None:
                last_prompt_tokens = int(resp.usage.input_tokens or 0)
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

            # R6.1.1: Convergence check (ready-to-finalize hint + K/2K stagnation detector)
            ready_hint = ""
            stagnation_warning = ""
            auto_finalize_now = False
            if workspace.terminal_action is None:
                _ready_ok, _ready_bid, ready_hint = check_ready_to_finalize(workspace)

                if workspace.mode == "3d" and workspace.best_so_far is not None:
                    curr_best_score = max(
                        (float(b.deterministic_score or 0.0) for b in workspace.builds if b.ok),
                        default=0.0,
                    )
                    if (
                        workspace.last_score_improvement_step == 0
                        or curr_best_score >= workspace.best_verified_score + 0.005
                    ):
                        workspace.best_verified_score = round(curr_best_score, 4)
                        workspace.last_score_improvement_step = next_step

                    steps_stagnant = next_step - workspace.last_score_improvement_step
                    latest_ok = max(
                        (b for b in workspace.builds if b.ok),
                        key=lambda b: b.step_index,
                        default=None,
                    )
                    latest_ks = (latest_ok.kernel_summary or {}) if latest_ok is not None else {}
                    has_unverified_recent_build = (
                        latest_ok is not None
                        and (next_step - int(latest_ok.step_index or 0)) <= 3
                        and (
                            not isinstance(latest_ks.get("reprojection_by_view"), dict)
                            or not latest_ks.get("reprojection_by_view")
                            or (
                                bool(workspace.label_registry)
                                and not isinstance(latest_ks.get("label_verification"), dict)
                            )
                        )
                    )
                    if stagnation_k > 0 and workspace.last_score_improvement_step > 0:
                        if steps_stagnant >= 2 * stagnation_k and not has_unverified_recent_build:
                            # R6.4: Before auto-finalizing, verify latest_ok if it lacks full R1 checks;
                            # if it genuinely improves best_verified_score, reset stagnation instead of stopping.
                            if latest_ok is not None and (
                                not isinstance(latest_ks.get("reprojection_by_view"), dict)
                                or not latest_ks.get("reprojection_by_view")
                                or (
                                    bool(workspace.label_registry)
                                    and not isinstance(latest_ks.get("label_verification"), dict)
                                )
                                or not isinstance(latest_ks.get("envelope_verification"), dict)
                            ):
                                await run_full_r1_checks_for_build(workspace, latest_ok)
                                curr_best_score = max(
                                    (
                                        float(b.deterministic_score or 0.0)
                                        for b in workspace.builds
                                        if b.ok
                                    ),
                                    default=0.0,
                                )
                                if curr_best_score >= workspace.best_verified_score + 0.005:
                                    workspace.best_verified_score = round(curr_best_score, 4)
                                    workspace.last_score_improvement_step = next_step
                                    steps_stagnant = 0
                            if steps_stagnant >= 2 * stagnation_k:
                                workspace.add_warning(
                                    f"auto_finalized_after_{steps_stagnant}_stagnant_steps"
                                )
                                auto_finalize_now = True
                        elif steps_stagnant >= stagnation_k and (
                            steps_stagnant == stagnation_k
                            or (steps_stagnant - stagnation_k) % 10 == 0
                        ):
                            best_bid = workspace.best_so_far.build_id
                            rem = max(1, 2 * stagnation_k - steps_stagnant)
                            stagnation_warning = (
                                f"[СТАГНАЦИЯ СХОДИМОСТИ] Оценка лучшей сборки ({best_bid}, "
                                f"score={workspace.best_verified_score:.3f}) не улучшалась "
                                f"{steps_stagnant} шагов. Если существенных правок геометрии "
                                f"больше нет — вызови finalize(build_id='{best_bid}', ...); "
                                f"через {rem} шагов без улучшения прогон завершится автоматически "
                                f"с лучшей сборкой {best_bid}."
                            )
                elif workspace.mode == "2d" and (
                    workspace.last_texts_check
                    or workspace.last_dimensions_check
                    or workspace.last_overlay_metrics
                ):
                    parts_2d: list[float] = []
                    if isinstance(workspace.last_texts_check.get("exact_share"), (int, float)):
                        parts_2d.append(float(workspace.last_texts_check["exact_share"]))
                    if isinstance(
                        workspace.last_dimensions_check.get("agreement_share"), (int, float)
                    ):
                        parts_2d.append(float(workspace.last_dimensions_check["agreement_share"]))
                    if isinstance(workspace.last_overlay_metrics.get("recall_4px"), (int, float)):
                        parts_2d.append(float(workspace.last_overlay_metrics["recall_4px"]))
                    curr_2d = sum(parts_2d) / len(parts_2d) if parts_2d else 0.0
                    if (
                        workspace.last_score_improvement_step == 0
                        or curr_2d >= workspace.best_verified_score + 0.005
                    ):
                        workspace.best_verified_score = round(curr_2d, 4)
                        workspace.last_score_improvement_step = next_step
                    steps_stagnant = next_step - workspace.last_score_improvement_step
                    if stagnation_k > 0 and workspace.last_score_improvement_step > 0:
                        if steps_stagnant >= 2 * stagnation_k:
                            workspace.add_warning(
                                f"auto_finalized_after_{steps_stagnant}_stagnant_steps"
                            )
                            auto_finalize_now = True
                        elif steps_stagnant >= stagnation_k and (
                            steps_stagnant == stagnation_k
                            or (steps_stagnant - stagnation_k) % 10 == 0
                        ):
                            rem = max(1, 2 * stagnation_k - steps_stagnant)
                            stagnation_warning = (
                                f"[СТАГНАЦИЯ СХОДИМОСТИ] Оценка 2D-чертежа "
                                f"(score={workspace.best_verified_score:.3f}) не улучшалась "
                                f"{steps_stagnant} шагов — вызови finalize; через {rem} шагов "
                                "без улучшения прогон завершится автоматически."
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
                if ready_hint:
                    payload_text += f"\n{ready_hint}"
                if stagnation_warning:
                    payload_text += f"\n{stagnation_warning}"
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
                if ready_hint:
                    payload_text += f"\n{ready_hint}"
                if stagnation_warning:
                    payload_text += f"\n{stagnation_warning}"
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

            if auto_finalize_now:
                stop_reason = "converged_stagnation_auto_finalize"
                break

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
