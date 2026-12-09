"""Celery scheduler and executor for durable autonomous work orders."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import structlog
from sqlalchemy import select, update

from app.ai.chat_checkpoint import ChatNonterminalToolResult, ChatWaitingApprovalToolResult
from app.ai.work_budget_context import BudgetExecutionStopped, WorkBudgetContext
from app.domain.work_orders import (
    WorkStateError,
    append_event,
    attempt_owns_lease,
    claim_ready_step,
    complete_attempt,
    enforce_budgets,
    enter_waiting_for_children,
    fail_attempt,
    owner_instructions,
    promote_ready_dependents,
    promote_waiting_parents,
    ready_step_ids,
    reclaim_expired_leases,
    record_verifier_verdict,
    recorded_recipient_action_digest,
    stop_attempt_for_nonterminal_tool_result,
    transition_step,
    transition_work_order,
    utcnow,
    validate_recorded_recipient_binding,
    verify_nonempty_result,
)
from app.domain.work_planning import resolve_step_input, tool_call_digest
from app.tasks.async_runner import run_async
from app.tasks.celery_app import celery_app

logger = structlog.get_logger()


def _worker_id() -> str:
    return f"{socket.gethostname()}:{uuid.uuid4()}"


class ApprovalRequiredError(RuntimeError):
    def __init__(
        self,
        capability: str,
        action: str,
        arguments: dict[str, Any],
        *,
        tool_result: dict[str, Any] | None = None,
        budget_stop: BudgetExecutionStopped | None = None,
        recipient_output: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"Approval required for {capability}.{action}")
        self.capability = capability
        self.action = action
        self.arguments = arguments
        self.tool_result = tool_result
        self.budget_stop = budget_stop
        self.recipient_output = recipient_output


class PartialProgressError(RuntimeError):
    """Ф1.B: a capability failed partway through but made real progress worth
    keeping — e.g. an exploratory discovery step that fetched 6 of 10 sources
    before timing out. Raised instead of a plain RuntimeError/ConnectionError
    when the capability's error response includes a ``checkpoint`` object;
    execute_claimed_step persists it (WorkStepAttempt.checkpoint) and merges
    it into the next retry's input as ``_resume_checkpoint`` so the capability
    can resume rather than redo already-done work. Always retryable — that's
    the point of reporting a checkpoint at all.
    """

    def __init__(
        self,
        message: str,
        *,
        checkpoint: dict[str, Any],
        budget_stop: BudgetExecutionStopped | None = None,
        recipient_output: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.checkpoint = checkpoint
        self.budget_stop = budget_stop
        self.recipient_output = recipient_output


class NonterminalToolResultError(RuntimeError):
    """A validated v1 ToolResult that must stop, not retry, a WorkOrder."""

    def __init__(
        self,
        result: dict[str, Any],
        *,
        budget_stop: BudgetExecutionStopped | None = None,
        recipient_output: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(str(result.get("status")))
        self.result = result
        self.budget_stop = budget_stop
        self.recipient_output = recipient_output


class CapabilityBudgetExecutionStopped(BudgetExecutionStopped):
    """Budget stop after a capability transport crossed its dispatch boundary.

    Recipient evidence is deliberately an attribute rather than part of
    ``details``: callers persist it in the attempt/tool-call output, while the
    blocker and logs keep arbitrary response bodies out of error payloads.
    """

    def __init__(
        self,
        stop: BudgetExecutionStopped,
        *,
        recipient_output: dict[str, Any],
    ) -> None:
        super().__init__(stop.code, stop.message, details=dict(stop.details))
        self.recipient_output = recipient_output


def _budget_stop(context: Any) -> BudgetExecutionStopped | None:
    try:
        context.raise_if_stopped()
    except BudgetExecutionStopped as exc:
        return exc
    return None


def _capability_response_output(response: httpx.Response) -> dict[str, Any]:
    # ``recipient_confirmed`` means only that an HTTP response was received.
    # It never asserts that the requested business effect happened.
    output: dict[str, Any] = {
        "executor": "capability",
        "http_status": response.status_code,
        "recipient_confirmed": True,
    }
    if not response.content:
        output["result"] = {}
        return output
    try:
        output["result"] = response.json()
    except Exception:
        output["response_text"] = response.text[:8000]
    return output


def _action_digest(capability: str, action: str, arguments: dict[str, Any]) -> str:
    return recorded_recipient_action_digest(capability, action, arguments)


async def _notify_computer_use_needs_grant(
    db: Any, *, order: Any, capability_action: str, reason: str
) -> None:
    """Ф2.B (AGENT_AUTONOMY_ROADMAP.md): notify-before-scope for computer_use,
    not an approval — deciding the digest-Approval created alongside this
    (see the caller) never creates a ComputerUseGrant, which only the owner or
    a manager can (W3: the «Доступ браузера» block of the work order; reading
    gets an automatic grant and never lands here). Best-effort: a notification
    failure must never break the step-failure path that's already in
    progress when this is called.
    """
    from app.db.models import NotificationType
    from app.services.notifications import create_notification

    try:
        await create_notification(
            db,
            user_sub=order.owner_key,
            type=NotificationType.system,
            title="Сотруднику нужен доступ к действиям на сайте",
            body=(
                f"Поручение «{order.objective[:200]}» хочет выполнить "
                f"computer_use.{capability_action}: это уже не чтение, а действие "
                "на сайте (отправка формы, вход, файлы). Выдайте доступ в блоке "
                "«Доступ браузера» на странице поручения — вы или руководитель. "
                f"({reason[:200]})"
            ),
            entity_type="work_order",
            entity_id=order.id,
            action_url=f"/work-orders?id={order.id}",
            source_task="workorder.needs_computer_use_grant",
        )
    except Exception as exc:  # noqa: BLE001 - never break step-failure handling
        logger.warning(
            "computer_use_grant_notification_failed", work_order_id=str(order.id), error=str(exc)
        )


async def _heartbeat_step(
    *,
    work_order_id: uuid.UUID,
    step_id: uuid.UUID,
    attempt_id: uuid.UUID,
    worker_id: str,
    stop: asyncio.Event,
    interval_seconds: int = 30,
    lease_seconds: int = 120,
    session_factory: Any | None = None,
) -> None:
    """Extend execution leases until the executor stops.

    Heartbeats run in independent short transactions, so a long external tool
    call never holds database locks and cannot be reclaimed as abandoned while
    its worker is still alive.
    """
    from app.db.models import WorkOrder, WorkStep, WorkStepAttempt
    from app.db.session import _get_session_factory
    from app.domain.work_orders import utcnow

    factory = session_factory or _get_session_factory()
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            return
        except TimeoutError:
            pass
        async with factory() as db:
            # FOR NO KEY UPDATE, not FOR UPDATE: the checkpoint writer locks
            # the order and then inserts a journal row whose foreign key needs
            # KEY SHARE on this attempt. FOR UPDATE blocked that while this
            # heartbeat waited for the order — a deadlock (E50 live run);
            # NO KEY UPDATE lets the key check pass and breaks the cycle.
            step = await db.get(WorkStep, step_id, with_for_update={"key_share": True})
            attempt = await db.get(WorkStepAttempt, attempt_id, with_for_update={"key_share": True})
            # Ф4-re (AGENT_AUTONOMY_ROADMAP.md): found live on the
            # persistence re-verification pilot — a real Postgres deadlock
            # among 4 concurrently executing sibling steps of the same
            # plan, all raising DeadlockDetectedError. step/attempt rows
            # are per-step-unique (no cross-sibling contention), but
            # work_orders is the ONE row every concurrently-running
            # sibling's heartbeat (every 30s, one per active step) plus
            # its own execute_claimed_step/claim_ready_step/complete_
            # attempt/fail_attempt flow all reach for — with_for_update
            # here reserved an exclusive lock on it well before the write
            # that actually needed one, for no correctness benefit this
            # heartbeat requires (order.lease_expires_at is an informational
            # timestamp, not a value anything depends on being strictly
            # serialized against a concurrent sibling's own heartbeat).
            # Dropped here specifically — the update below still commits
            # safely under Postgres's normal implicit per-statement lock,
            # held only for the instant of the UPDATE instead of reserved
            # for the whole transaction, which is what was creating the
            # circular-wait window across concurrent siblings.
            if (
                step is None
                or attempt is None
                or step.state != "running"
                or attempt.status != "running"
                or step.lease_owner != worker_id
                or not attempt_owns_lease(step, attempt)
            ):
                return
            now = utcnow()
            lease_expires_at = now + timedelta(seconds=lease_seconds)
            step.lease_expires_at = lease_expires_at
            attempt.heartbeat_at = now
            await db.commit()
            # The order in its own transaction, holding nothing else: the
            # checkpoint writer locks the order and then updates this step's
            # rows, so waiting for the order while holding them is a cycle
            # (E52 run 8: «deadlock detected» on UPDATE work_orders, two turns
            # lost as errors). The order's lease is informational.
            await db.execute(
                update(WorkOrder)
                .where(WorkOrder.id == work_order_id)
                .values(lease_expires_at=lease_expires_at)
            )
            await db.commit()


async def _execute_capability(
    capability: str,
    action: str,
    input_data: dict[str, Any],
    timeout_seconds: int,
    idempotency_key: str | None = None,
    budget_context: Any | None = None,
) -> dict[str, Any]:
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.orchestrator import _agent_headers

    arguments = dict(input_data)
    if capability == "workspace" and action == "sql_table":
        # The generic capability proxy has no recipient-bound handoff. Its
        # WorkToolCall was already committed by execute_claimed_step, preserving
        # historic evidence, but it must not cross the SQL recipient's LLM edge.
        raise BudgetExecutionStopped(
            "workspace_sql_table_recipient_handoff_required",
            "Generic workspace.sql_table execution is disabled until it can issue "
            "the verified direct HTTP recipient handoff",
        )
    approval = arguments.pop("approval", None)
    headers = _agent_headers()
    if idempotency_key:
        headers["X-Agent-Idempotency-Key"] = idempotency_key
    if isinstance(approval, dict):
        expected = _action_digest(capability, action, arguments)
        if approval.get("action_digest") == expected:
            headers["X-Agent-Approval"] = "granted"
            from app.ai.agent_loop import capability_args_digest

            headers["X-Agent-Approval-Digest"] = capability_args_digest(
                {"action": action, **arguments}
            )
    payload = {"action": action, **arguments}
    base_url = get_builtin_agent_config().backend_url.rstrip("/")
    url = f"{base_url}/api/agent/cap/{capability}"
    operation_key: str | None = None
    settlement_ok = True
    response: httpx.Response | None = None
    try:
        async with httpx.AsyncClient(timeout=float(timeout_seconds)) as client:
            if budget_context is not None:
                operation_key = await budget_context.prepare_tool_attempt(
                    method="POST",
                    url=url,
                    request={
                        "body": payload,
                        "approval_granted": headers.get("X-Agent-Approval") == "granted",
                        "idempotency_key": idempotency_key,
                    },
                )
                headers.update(budget_context.effect_fence_headers(operation_key))
            from app.utils.crash_barrier import crash_barrier

            crash_barrier("before_dispatch")
            try:
                response = await client.post(url, json=payload, headers=headers)
                crash_barrier("after_response")
            except BaseException as exc:
                if budget_context is not None and operation_key is not None:
                    settlement_ok = await budget_context.charge_tool_attempt(
                        operation_key,
                        recipient_outcome="unconfirmed",
                    )
                    if not settlement_ok:
                        stop = _budget_stop(budget_context)
                        if stop is not None:
                            raise CapabilityBudgetExecutionStopped(
                                stop,
                                recipient_output={
                                    "executor": "capability",
                                    "recipient_confirmed": False,
                                    "transport_error_type": type(exc).__name__,
                                },
                            ) from exc
                raise
            else:
                if budget_context is not None and operation_key is not None:
                    settlement_ok = await budget_context.charge_tool_attempt(
                        operation_key,
                        recipient_outcome="responded",
                    )
    except BaseException:
        if response is None or settlement_ok:
            raise
        # The response is stronger evidence than a later client-cleanup
        # failure. Continue into normal response classification so validated
        # nonterminal/approval lifecycle is not flattened into a budget error.
    assert response is not None
    recipient_output = _capability_response_output(response)
    pending_budget_stop = None if settlement_ok else _budget_stop(budget_context)
    from app.ai.tool_result import normalize_tool_result, result_failed

    if response.status_code == 423:
        tool_result = None
        candidate = recipient_output.get("result")
        if isinstance(candidate, dict) and "version" in candidate:
            try:
                normalized = normalize_tool_result(candidate)
            except Exception:
                pass
            else:
                if normalized.status == "waiting_approval":
                    tool_result = normalized.model_dump(mode="json")
        raise ApprovalRequiredError(
            capability,
            action,
            arguments,
            tool_result=tool_result if isinstance(tool_result, dict) else None,
            budget_stop=pending_budget_stop,
            recipient_output=recipient_output,
        )
    if response.status_code >= 400:
        # A capability that made real progress before failing may report it
        # as {"error": ..., "checkpoint": {...}} in its response body — a
        # convention, not a contract every capability has to implement;
        # absent or malformed, this behaves exactly as before (plain
        # RuntimeError/ConnectionError, retry starts clean).
        checkpoint = None
        try:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("checkpoint"), dict):
                checkpoint = body["checkpoint"]
        except Exception:
            pass
        if response.status_code >= 500:
            if checkpoint:
                raise PartialProgressError(
                    f"Capability {capability}.{action} failed with HTTP {response.status_code}",
                    checkpoint=checkpoint,
                    budget_stop=pending_budget_stop,
                    recipient_output=recipient_output,
                )
            if pending_budget_stop is not None:
                raise CapabilityBudgetExecutionStopped(
                    pending_budget_stop,
                    recipient_output=recipient_output,
                )
            raise ConnectionError(
                f"Capability {capability}.{action} failed with HTTP {response.status_code}"
            )
        message = (
            f"Capability {capability}.{action} rejected with HTTP {response.status_code}: "
            f"{response.text[:500]}"
        )
        if checkpoint:
            raise PartialProgressError(
                message,
                checkpoint=checkpoint,
                budget_stop=pending_budget_stop,
                recipient_output=recipient_output,
            )
        if pending_budget_stop is not None:
            raise CapabilityBudgetExecutionStopped(
                pending_budget_stop,
                recipient_output=recipient_output,
            )
        raise RuntimeError(message)
    if "result" in recipient_output:
        result = recipient_output["result"]
    elif pending_budget_stop is not None:
        raise CapabilityBudgetExecutionStopped(
            pending_budget_stop,
            recipient_output=recipient_output,
        )
    else:
        result = response.json()
    # Legacy maps keep their historical behaviour: E05 intentionally leaves
    # deferred operations raw.  Only a validated v1 envelope has enough
    # lifecycle meaning to stop the durable consumer before it retries,
    # verifies, releases dependents, or replans.
    if isinstance(result, dict) and "version" in result:
        normalized = normalize_tool_result(result)
        if normalized.status == "waiting_approval":
            raise ApprovalRequiredError(
                capability,
                action,
                arguments,
                tool_result=normalized.model_dump(mode="json"),
                budget_stop=pending_budget_stop,
                recipient_output=recipient_output,
            )
        if normalized.status in {"partial", "outcome_unknown"}:
            raise NonterminalToolResultError(
                normalized.model_dump(mode="json"),
                budget_stop=pending_budget_stop,
                recipient_output=recipient_output,
            )
        if normalized.status == "failed":
            result = normalized.model_dump(mode="json")
            if pending_budget_stop is not None:
                raise CapabilityBudgetExecutionStopped(
                    pending_budget_stop,
                    recipient_output=recipient_output,
                )
            message = str(result.get("error") or result.get("message") or result)
            # A versioned failure is not the legacy checkpoint convention.
            # Its retryability cannot broaden WorkOrder's conservative retry
            # policy; explicit recipient retry support needs its own contract.
            raise RuntimeError(message)

    if result_failed(result):
        recipient_output["result"] = result
        message = str(result.get("error") or result.get("message") or result)
        checkpoint = result.get("checkpoint")
        if isinstance(checkpoint, dict):
            raise PartialProgressError(
                message,
                checkpoint=checkpoint,
                budget_stop=pending_budget_stop,
                recipient_output=recipient_output,
            )
        if pending_budget_stop is not None:
            raise CapabilityBudgetExecutionStopped(
                pending_budget_stop,
                recipient_output=recipient_output,
            )
        raise RuntimeError(message)
    summary = json.dumps(result, ensure_ascii=False, default=str)[:8000]
    output = {"result": result, "result_summary": summary, "executor": "capability"}
    if pending_budget_stop is not None:
        recipient_output["result_summary"] = summary
        raise CapabilityBudgetExecutionStopped(
            pending_budget_stop,
            recipient_output=recipient_output,
        )
    return output


async def _execute_step_kind(
    kind: str,
    input_data: dict[str, Any],
    timeout_seconds: int,
    *,
    capability: str | None,
    action: str | None,
    idempotency_key: str | None = None,
    work_order_id: uuid.UUID | None = None,
    budget_context: Any | None = None,
) -> dict:
    if kind == "agent_turn":
        # Production durable chat is dispatched before this helper. Any other
        # agent_turn used to instantiate a bare AgentSession without the
        # WorkOrder ledger or recipient checkpoint. Keep direct/internal calls
        # fail-closed as defense in depth.
        raise RuntimeError("headless_agent_turn_requires_durable_intake")
    if kind == "synthesize":
        if work_order_id is None:
            raise ValueError("synthesize step requires its work order")
        return await _execute_synthesize(work_order_id, input_data, budget_context=budget_context)
    if kind == "capability":
        if not capability or not action:
            raise ValueError("capability step requires capability and action")
        return await _execute_capability(
            capability,
            action,
            input_data,
            timeout_seconds,
            idempotency_key,
            budget_context,
        )
    if kind == "decompose":
        if work_order_id is None:
            raise ValueError("decompose step requires work_order_id")
        return await _execute_decompose(work_order_id, input_data)
    raise ValueError(f"Unsupported durable work-step kind: {kind}")


async def _attempt_reserved_tool_dispatch(
    db: Any, work_order_id: uuid.UUID, attempt_id: Any
) -> bool:
    """True when this attempt reserved a tool dispatch.

    A reservation precedes every physical tool call, so its absence proves
    the attempt never crossed a boundary with an external effect. A
    reservation without a confirmed call still counts (conservative). Model
    calls (``llm:``) are left out: their output is discarded with the
    attempt, and what they cost is already on the ledger with its receipt.
    """
    from sqlalchemy import select

    from app.db.work_budget_models import WorkBudgetReservation

    found = await db.scalar(
        select(WorkBudgetReservation.id)
        .where(
            WorkBudgetReservation.work_order_id == work_order_id,
            WorkBudgetReservation.reserved_units > 0,
            WorkBudgetReservation.operation_key.like(f"tool:{attempt_id}%"),
        )
        .limit(1)
    )
    return found is not None


_SYNTHESIS_MAX_INPUT_CHARS = 12_000
# execute_work_step's Celery time_limit: no step outlives it. A chat turn is
# one step; with up to 40 tool steps it ran past the old 700 s (one turn took
# 746 s on 10 steps), so the ceiling is 45 minutes. Each step's own
# timeout_seconds (600 by default) still bounds everything else.
_STEP_HARD_LIMIT_SECONDS = 2700
_STEP_SOFT_LIMIT_SECONDS = _STEP_HARD_LIMIT_SECONDS - 60
_VERIFIER_EVIDENCE_CHARS = 24_000
_SYNTHESIS_ROW_CHARS = 300
_LIST_KEYS = ("items", "rows", "results", "data")


def _compact_for_synthesis(output: Any, budget: int) -> Any:
    """Bounded view of a step output that never hides how much was left out.

    Plain truncation fed the model the first 1500 characters of a 25 KB
    supplier list and a 728 KB invoice list; it counted 7 suppliers instead
    of 39 and invented a per-supplier invoice count (live 2026-10-06). Lists
    keep their true total, a few compact rows and an explicit omitted count.
    """
    value = output
    for _ in range(3):  # unwrap {"result": ...} and the ToolResult v1 envelope
        if (
            isinstance(value, dict)
            and set(value) & {"result", "data"}
            and not any(isinstance(value.get(k), list) for k in _LIST_KEYS)
        ):
            inner = value.get("result", value.get("data"))
            if isinstance(inner, dict):
                value = inner
                continue
        break
    if isinstance(value, dict):
        list_key = next((k for k in _LIST_KEYS if isinstance(value.get(k), list)), None)
        if list_key is not None:
            rows = value[list_key]
            declared = value.get("total")
            total = (
                declared
                if isinstance(declared, int) and not isinstance(declared, bool)
                else len(rows)
            )
            shown: list[str] = []
            used = 0
            for row in rows:
                text = json.dumps(row, ensure_ascii=False, default=str)[:_SYNTHESIS_ROW_CHARS]
                if used + len(text) > budget:
                    break
                shown.append(text)
                used += len(text)
            omitted = max(0, total - len(shown))
            return {
                "total": total,
                "items_shown": shown,
                "items_omitted": omitted,
                **(
                    {
                        "note": "Показаны не все строки: максимум, минимум, сумму или "
                        "подсчёт по полю по ним определить нельзя."
                    }
                    if omitted
                    else {}
                ),
                **{
                    k: v
                    for k, v in value.items()
                    if k != list_key and isinstance(v, (str, int, float, bool))
                },
            }
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= budget:
        return value
    return {"truncated_text": text[:budget], "truncated": True, "full_length": len(text)}


async def _execute_synthesize(
    work_order_id: uuid.UUID, input_data: dict[str, Any], *, budget_context: Any | None
) -> dict:
    """E21.3c: write the final answer of a work order from its step results.

    One local model call without tools, through the direct-text budget
    boundary of the claimed attempt (shared ledger, usage receipt, fail-closed
    for non-local providers). Only completed step results are supplied, each
    already bounded by ``_summarize_step_output``.
    """
    from sqlalchemy import select

    from app.ai import ollama_client
    from app.ai.model_resolver import get_reasoning_model
    from app.ai.work_budget_context import bind_airouter_budget_context
    from app.db.models import WorkOrder, WorkStep
    from app.db.session import _get_session_factory
    from app.domain.work_orders import is_exploratory

    if budget_context is None:
        raise RuntimeError("synthesize_requires_budget_context")
    async with _get_session_factory()() as db:
        order = await db.get(WorkOrder, work_order_id)
        if order is None:
            raise ValueError(f"work order {work_order_id} not found")
        steps = list(
            await db.scalars(
                select(WorkStep)
                .where(
                    WorkStep.work_order_id == work_order_id,
                    WorkStep.state == "succeeded",
                    WorkStep.kind != "synthesize",
                )
                .order_by(WorkStep.finished_at, WorkStep.id)
            )
        )
        objective = order.objective
        instructions = owner_instructions(order)
        exploratory = is_exploratory(order)
        per_step = max(1500, _SYNTHESIS_MAX_INPUT_CHARS // max(1, len(steps)))
        results = [
            {
                "step_key": s.step_key,
                "title": s.title,
                "output": _compact_for_synthesis(s.output, per_step),
            }
            for s in steps
        ]
    results_json = json.dumps(results, ensure_ascii=False, default=str)
    shape = (
        '{"text": <ответ>, "coverage": {"covered": [...], "partial": [...], '
        '"not_found": [{"item": ..., "reason": ..., "attempts": [...]}]}}'
        if exploratory
        else '{"text": <ответ>}'
    )
    system = (
        "Ты пишешь итоговый ответ по завершённой задаче на русском языке. Используй "
        "только переданные результаты шагов; ничего не выдумывай, недостающее назови "
        "прямо. Списки могут быть показаны частично: «total» — полное число записей, "
        "«items_omitted» — сколько строк не показано. Время в результатах хранится в UTC: "
        "показывай его в часовом поясе из «now» и не называй расхождением одно и то же "
        "время в разных поясах. Никогда не считай записи по "
        "показанным строкам, если items_omitted > 0: бери total. Если для ответа нужны "
        "все строки (например, подсчёт или сравнение по полю), а они показаны не все, "
        f"прямо скажи, что данных для этого недостаточно. Верни только JSON вида {shape}."
    )
    from app.domain.work_planning import _planner_now

    prompt = json.dumps(
        {
            # The local clock: stored times are UTC, and without the zone the
            # answer called a correct 09:00 Moscow reminder "06:00 UTC instead
            # of 09:00" (live 2026-10-10).
            "now": _planner_now(),
            "objective": objective,
            # Owner revisions of the objective; the later one wins.
            "owner_instructions": instructions,
            "instruction": str(input_data.get("instruction") or "Сформулируй итог"),
            "step_results": results_json,
        },
        ensure_ascii=False,
    )
    from app.ai import gpu_auto_switch
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.model_resolver import ModelConfig

    model = get_reasoning_model(confidential=True)
    if getattr(model, "is_local", False) and gpu_auto_switch.needs_switch(
        model.provider, model.model
    ):
        cfg = get_builtin_agent_config()
        worker_model = cfg.worker_model or cfg.model
        worker_provider = cfg.worker_provider or cfg.provider
        if worker_model and worker_provider:
            candidate = ModelConfig(model=worker_model, provider=worker_provider)
            if candidate.is_local and not gpu_auto_switch.needs_switch(
                candidate.provider, candidate.model
            ):
                model = candidate
    with bind_airouter_budget_context(budget_context):
        raw = await ollama_client.generate_json(
            prompt,
            model=model.model,
            provider=model.provider,
            system=system,
            temperature=0.1,
            max_tokens=4096,
            timeout_seconds=300,
        )
    budget_context.raise_if_stopped()
    text = raw.get("text") if isinstance(raw, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("synthesis returned no text")
    output: dict[str, Any] = {"text": text.strip(), "executor": "synthesize"}
    coverage = raw.get("coverage")
    if exploratory and isinstance(coverage, dict):
        output["coverage"] = coverage
    return output


def _split_child_budgets(
    parent_budgets: dict[str, Any], child_count: int, child_override: dict[str, Any] | None
) -> dict[str, Any]:
    """Б11/Б15: a child never inherits the parent's full token_budget unsplit
    — summed across N children that would let the group spend N times what
    the parent was allowed. An explicit per-child override (PlannedChildSpec.
    budgets) always wins; otherwise the parent's token_budget (if any) is
    split evenly. max_replans is NOT divided — each child gets its own full
    replanning allowance, that budget is about retry depth, not spend."""
    if child_override:
        return dict(child_override)
    budgets: dict[str, Any] = {}
    parent_token_budget = parent_budgets.get("token_budget")
    if parent_token_budget is not None and child_count > 0:
        budgets["token_budget"] = max(1, int(parent_token_budget) // child_count)
    return budgets


async def _execute_decompose(work_order_id: uuid.UUID, input_data: dict[str, Any]) -> dict:
    """Б11: create one child WorkOrder per input.children entry.

    Runs in its own transaction (unlike agent_turn/capability steps, this one
    needs direct DB access to create rows) — commits before returning so the
    children exist and are dispatchable the moment this step is observed as
    succeeded. The parent order's own transition to "waiting_external" (not
    "completed" — a decompose step succeeding is not the parent's objective
    being done) happens separately in verify_completed_step, which is the
    existing hook for "what happens after the last step of a plan succeeds".
    """
    from sqlalchemy import select

    from app.db.models import WorkOrder
    from app.db.session import _get_session_factory
    from app.domain.work_budget_ledger import bind_child_to_parent_ledger
    from app.domain.work_orders import create_work_order

    children_spec = list(input_data.get("children") or [])
    if not children_spec:
        raise ValueError("decompose step requires a non-empty children list")
    # Children are committed before this step settles; a crash in between
    # retries the step. The digest makes that retry return the same children
    # instead of spawning a second set.
    spec_digest = hashlib.sha256(
        json.dumps(children_spec, sort_keys=True, ensure_ascii=True, default=str).encode()
    ).hexdigest()

    factory = _get_session_factory()
    child_ids: list[str] = []
    async with factory() as db:
        parent = await db.get(WorkOrder, work_order_id, with_for_update=True)
        if parent is None:
            raise ValueError(f"parent work order {work_order_id} not found")
        existing = [
            row
            for row in await db.scalars(select(WorkOrder).where(WorkOrder.parent_id == parent.id))
            if (row.metadata_ or {}).get("decompose_spec_digest") == spec_digest
        ]
        if existing:
            # Same order as the first run: the spec order of objectives.
            position = {
                str(spec.get("objective") or "").strip(): index
                for index, spec in enumerate(children_spec)
            }
            existing.sort(key=lambda row: (position.get(row.objective, len(position)), str(row.id)))
            return {
                "text": f"Создано дочерних поручений: {len(existing)}",
                "executor": "decompose",
                "child_order_ids": [str(row.id) for row in existing],
            }
        parent_budgets = dict(parent.budgets or {})
        for spec in children_spec:
            objective = str(spec.get("objective") or "").strip()
            if not objective:
                continue
            child_budgets = _split_child_budgets(
                parent_budgets, len(children_spec), spec.get("budgets")
            )
            child = await create_work_order(
                db,
                owner_key=parent.owner_key,
                objective=objective,
                description=spec.get("description"),
                source="decompose",
                # A child never outranks the parent that spawned it — same
                # ceiling, never higher, for both priority and risk gating.
                priority=parent.priority,
                risk_level=parent.risk_level,
                budgets=child_budgets,
                # Ф4: inherit constraints (notably mode="exploratory") — a
                # child decomposed from an exploratory objective is itself
                # still exploratory and should get the same planner guidance.
                constraints=dict(parent.constraints or {}),
                parent_id=parent.id,
                metadata={"decompose_spec_digest": spec_digest},
            )
            # E21: the child spends from the parent's shared ledger, and it is
            # left "received" for the durable capability planner. It used to
            # get a single agent_turn step, which E21.2b5 retired for headless
            # work, so no decomposed child could ever run.
            await bind_child_to_parent_ledger(db, parent, child)
            child_ids.append(str(child.id))
        await db.commit()

    return {
        "text": f"Создано дочерних поручений: {len(child_ids)}",
        "executor": "decompose",
        "child_order_ids": child_ids,
    }


async def verify_completed_step(step_id: uuid.UUID, *, session_factory: Any | None = None) -> bool:
    """Verify a succeeded step in a fresh transaction and execution context."""
    from app.db.models import WorkOrder, WorkPlan, WorkStep
    from app.db.session import _get_session_factory

    factory = session_factory or _get_session_factory()
    async with factory() as db:
        step = await db.get(WorkStep, step_id, with_for_update=True)
        if step is None or step.state != "succeeded":
            return False
        order = await db.get(WorkOrder, step.work_order_id, with_for_update=True)
        if order is None:
            return False
        if order.status == "completed":
            return True
        plan = await db.get(WorkPlan, step.plan_id)
        if plan is None or plan.status != "active":
            # E23: a late verification of a superseded revision's step would
            # judge old output against the current order and could charge a
            # replan or flip the state of the revision now executing.
            return False
        if order.status == "ready":
            # Ф4 (AGENT_AUTONOMY_ROADMAP.md): found live on the Ф4 pilot — a
            # succeeded step whose order ends up "ready" instead of
            # "running" (e.g. it was the last claimable step, so nothing
            # was left to keep the order in "running" until verification
            # ran) used to be stuck forever here: this function required
            # exactly "running", and nothing elsewhere ever transitions a
            # "ready" order back to "running" on its own — claim_ready_step
            # only does that when there's a ready/retry_wait step left to
            # claim, and there isn't one once everything has succeeded.
            # domain.work_orders.unstick_ready_orders_with_stalled_active_plan
            # (called from _dispatch_ready_work, before this function is ever
            # queued) is the primary fix for that starvation; this is
            # defense-in-depth for any other caller that reaches
            # verify_completed_step directly. "ready"->"running" is itself a
            # legal transition (the same one claim_ready_step performs when
            # picking up work), so recover it here before falling through to
            # the normal path below, whose first step
            # (verify_nonempty_result's own transition to "verifying") is
            # only a legal move from "running"/"waiting_external", not from
            # "ready".
            await transition_work_order(db, order, "running", actor="scheduler")
        elif order.status != "running":
            return False
        if await promote_ready_dependents(
            db,
            order=order,
            plan_id=step.plan_id,
            actor="scheduler",
        ):
            await db.commit()
            return True
        # Б11: a succeeded decompose step's "result" is the children it
        # spawned, not a business result of its own — the parent order isn't
        # done, it's waiting on them. Enters "waiting_external" instead of
        # the normal verify_nonempty_result path; promote_waiting_parents
        # (called from _dispatch_ready_work, same periodic-housekeeping
        # pattern as reclaim_expired_leases/enforce_budgets) completes the
        # parent once every child reaches a terminal state.
        if (
            step.kind == "decompose"
            and isinstance(step.output, dict)
            and step.output.get("child_order_ids")
        ):
            await enter_waiting_for_children(db, order=order, actor="scheduler")
            await db.commit()
            return False
        passed = await verify_nonempty_result(db, order=order, step=step)
        await db.commit()
    if not passed and session_factory is None and await _verifier_should_wait():
        verify_order_semantics.apply_async(
            args=[str(step.work_order_id), 1],
            countdown=_VERIFY_DEFER_SECONDS,
            queue="scheduler",
        )
        return False
    completed = passed or await verify_semantic_criteria(
        step.work_order_id, session_factory=factory
    )
    if completed and session_factory is None:
        learn_work_order.apply_async(args=[str(step.work_order_id)], queue="scheduler")
    return completed


async def process_pending_work_learnings(limit: int = 20) -> int:
    """Retry durable learning jobs left pending or failed by transient services."""
    from sqlalchemy import and_, or_, select

    from app.db.models import WorkLearning
    from app.db.session import _get_session_factory
    from app.domain.work_learning import process_work_learning

    factory = _get_session_factory()
    async with factory() as db:
        order_ids = list(
            (
                await db.execute(
                    select(WorkLearning.work_order_id)
                    .where(
                        or_(
                            WorkLearning.status.in_(["pending", "failed"]),
                            and_(
                                WorkLearning.status == "processing",
                                WorkLearning.updated_at < utcnow() - timedelta(minutes=5),
                            ),
                        ),
                        WorkLearning.extraction_attempts < 5,
                    )
                    .order_by(WorkLearning.created_at)
                    .limit(limit)
                )
            ).scalars()
        )
    processed = 0
    for order_id in order_ids:
        if await process_work_learning(order_id):
            processed += 1
    return processed


@dataclass(frozen=True)
class _VerifierSnapshot:
    work_order_id: uuid.UUID
    owner_key: str
    plan_id: uuid.UUID
    plan_revision: int
    criterion_ids: tuple[uuid.UUID, ...]
    evidence: dict[str, Any]
    digest: str


async def _read_verifier_snapshot(
    db: Any, work_order_id: uuid.UUID, *, lock_order: bool
) -> _VerifierSnapshot | None:
    """Read the complete server-owned verifier input under the order lock."""
    from app.db.models import WorkAcceptanceCriterion, WorkOrder, WorkPlan, WorkStep

    order = await db.get(WorkOrder, work_order_id, with_for_update=lock_order)
    if order is None or order.status not in {"blocked", "verifying"}:
        return None
    plans = list(
        (
            await db.execute(
                select(WorkPlan)
                .where(
                    WorkPlan.work_order_id == order.id,
                    WorkPlan.revision == order.plan_revision,
                    WorkPlan.status == "active",
                )
                .order_by(WorkPlan.id)
            )
        ).scalars()
    )
    if len(plans) != 1:
        return None
    plan = plans[0]
    criteria = list(
        (
            await db.execute(
                select(WorkAcceptanceCriterion)
                .where(
                    WorkAcceptanceCriterion.work_order_id == order.id,
                    WorkAcceptanceCriterion.required.is_(True),
                    WorkAcceptanceCriterion.status == "pending",
                )
                .order_by(WorkAcceptanceCriterion.criterion_key, WorkAcceptanceCriterion.id)
            )
        ).scalars()
    )
    if not criteria:
        return None
    criterion_keys = [row.criterion_key for row in criteria]
    if order.status == "blocked":
        blocker = order.blocker or {}
        if blocker.get("code") != "independent_verification_required" or sorted(
            blocker.get("criteria") or []
        ) != sorted(criterion_keys):
            return None
    steps = list(
        (
            await db.execute(
                select(WorkStep)
                .where(
                    WorkStep.work_order_id == order.id,
                    WorkStep.plan_id == plan.id,
                    WorkStep.state == "succeeded",
                )
                .order_by(WorkStep.finished_at, WorkStep.id)
            )
        ).scalars()
    )
    # E23: results an earlier revision completed and the current plan reuses
    # instead of repeating (the planner is told they are done; dataflow
    # references resolve to them). Without them a plan that only finishes the
    # remainder looks unsupported to the verifier.
    current_keys = {row.step_key for row in steps}
    earlier: dict[str, Any] = {}
    for row in await db.scalars(
        select(WorkStep)
        .join(WorkPlan, WorkPlan.id == WorkStep.plan_id)
        .where(
            WorkStep.work_order_id == order.id,
            WorkStep.state == "succeeded",
            WorkPlan.id != plan.id,
            WorkStep.kind != "synthesize",
        )
        .order_by(WorkStep.finished_at.desc(), WorkStep.id)
    ):
        if row.step_key not in current_keys and row.step_key not in earlier:
            earlier[row.step_key] = row
    carried = sorted(earlier.values(), key=lambda row: (row.finished_at, str(row.id)))
    per_output = max(2000, _VERIFIER_EVIDENCE_CHARS // max(1, len(steps) + len(carried)))
    evidence = {
        "objective": order.objective,
        "owner_instructions": owner_instructions(order),
        "description": order.description,
        "constraints": order.constraints,
        "criteria": [
            {
                "id": str(row.id),
                "key": row.criterion_key,
                "description": row.description,
                "predicate": row.predicate,
            }
            for row in criteria
        ],
        # Full outputs reached hundreds of KB (a 728 KB invoice list) and the
        # local model judged whatever fit its window; a wrong count passed.
        # Same bounded, omission-explicit view the synthesize step uses.
        "outputs": [
            {"step": row.step_key, "output": _compact_for_synthesis(row.output, per_output)}
            for row in steps
        ],
        "outputs_from_earlier_revisions": [
            {"step": row.step_key, "output": _compact_for_synthesis(row.output, per_output)}
            for row in carried
        ],
    }
    identity = {
        "work_order_id": str(order.id),
        "owner_key": order.owner_key,
        "status": order.status,
        "blocker": order.blocker,
        "plan_id": str(plan.id),
        "plan_revision": order.plan_revision,
        "evidence": evidence,
    }
    digest = hashlib.sha256(
        json.dumps(
            identity,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            default=str,
        ).encode()
    ).hexdigest()
    return _VerifierSnapshot(
        work_order_id=order.id,
        owner_key=order.owner_key,
        plan_id=plan.id,
        plan_revision=order.plan_revision,
        criterion_ids=tuple(row.id for row in criteria),
        evidence=evidence,
        digest=digest,
    )


async def _verifier_snapshot_is_current(factory: Any, snapshot: _VerifierSnapshot) -> bool:
    async with factory() as db:
        current = await _read_verifier_snapshot(db, snapshot.work_order_id, lock_order=True)
        return current is not None and current.digest == snapshot.digest


async def _persist_verifier_stop(
    factory: Any, snapshot: _VerifierSnapshot, stop: BudgetExecutionStopped
) -> bool:
    if stop.code == "verification_execution_already_started":
        # A concurrent loser must not mutate the winner's authoritative state.
        return False
    async with factory() as db:
        current = await _read_verifier_snapshot(db, snapshot.work_order_id, lock_order=True)
        if current is None or current.digest != snapshot.digest:
            return False
        from app.db.models import WorkOrder

        order = await db.get(WorkOrder, snapshot.work_order_id)
        if order is None:
            return False
        order.blocker = stop.as_error()
        if order.status == "verifying":
            await transition_work_order(
                db,
                order,
                "blocked",
                actor="automatic-semantic-verifier",
                payload={"reason": stop.code},
            )
        await append_event(
            db,
            order.id,
            "verification.budget_stopped",
            actor="automatic-semantic-verifier",
            payload={"code": stop.code, "plan_revision": snapshot.plan_revision},
        )
        await db.commit()
        return True


# The verdict is not on the person's path: the chat answer is saved before it.
# On Strata it takes one of the two batch slots, so it waits for a quiet GPU
# instead of halving someone's turn; after ten minutes it runs regardless.
_VERIFY_DEFER_SECONDS = 5
_VERIFY_MAX_DEFERRALS = 120


async def _verifier_should_wait() -> bool:
    from app.ai.model_resolver import get_reasoning_model

    if get_reasoning_model(confidential=True).provider != "strata":
        return False
    from app.ai.providers import strata_manager

    return await strata_manager.busy()


async def verify_order_semantics_later(work_order_id: uuid.UUID, deferrals: int) -> bool:
    """The deferred semantic verdict of an order already in ``verifying``."""
    if deferrals < _VERIFY_MAX_DEFERRALS and await _verifier_should_wait():
        verify_order_semantics.apply_async(
            args=[str(work_order_id), deferrals + 1],
            countdown=_VERIFY_DEFER_SECONDS,
            queue="scheduler",
        )
        return False
    logger.info("work_verifier_quiet_gpu", work_order_id=str(work_order_id), deferrals=deferrals)
    completed = await verify_semantic_criteria(work_order_id)
    if completed:
        learn_work_order.apply_async(args=[str(work_order_id)], queue="scheduler")
    return completed


async def verify_semantic_criteria(
    work_order_id: uuid.UUID, *, session_factory: Any | None = None
) -> bool:
    """Use a separate model call to judge unresolved semantic criteria."""
    from app.ai import gpu_auto_switch
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.model_resolver import ModelConfig, get_reasoning_model
    from app.ai.ollama_client import generate_json
    from app.ai.work_budget_context import DetachedVerifierBudgetContext
    from app.db.models import WorkAcceptanceCriterion, WorkOrder
    from app.db.session import _get_session_factory

    factory = session_factory or _get_session_factory()
    async with factory() as db:
        snapshot = await _read_verifier_snapshot(db, work_order_id, lock_order=True)
    if snapshot is None:
        return False
    model = get_reasoning_model(confidential=True)
    evidence_json = json.dumps(snapshot.evidence, ensure_ascii=False, default=str)
    ev_lower = evidence_json.lower()
    is_engineering_order = any(
        marker in ev_lower
        for marker in ('"tech.', '"cad.', '"ntd.', "analyze_drawing", "drawing_id", "гост", "ескд")
    )
    use_auto_switch = False
    if getattr(model, "is_local", False) and gpu_auto_switch.needs_switch(
        model.provider, model.model
    ):
        if is_engineering_order:
            use_auto_switch = True
        else:
            # Routine non-engineering turns stay on the resident fast local model
            # instead of thrashing GPU after every ordinary chat message.
            cfg = get_builtin_agent_config()
            worker_model = cfg.worker_model or cfg.model
            worker_provider = cfg.worker_provider or cfg.provider
            if worker_model and worker_provider:
                candidate = ModelConfig(model=worker_model, provider=worker_provider)
                if candidate.is_local:
                    model = candidate
    scope = f"{snapshot.work_order_id.hex}:r{snapshot.plan_revision}:{snapshot.digest[:24]}"
    budget_context = DetachedVerifierBudgetContext(
        work_order_id=snapshot.work_order_id,
        owner_key=snapshot.owner_key,
        snapshot_digest=snapshot.digest,
        operation_scope=scope,
        session_factory=factory,
        snapshot_is_current=lambda: _verifier_snapshot_is_current(factory, snapshot),
    )
    try:
        verdict = await generate_json(
            evidence_json,
            model=model.model,
            provider=model.provider,
            auto_switch_gpu=use_auto_switch,
            system="""You are an independent acceptance verifier. Judge only from supplied evidence.
owner_instructions revise the objective; a later instruction overrides an earlier one.
When description holds the preceding conversation, the objective is a reply within it
(«2», «так ищи», «выбери сама»): judge it as the task that conversation sets.
A polite closing or thanks with nothing to do is met by a short reply.
Return JSON: {verdicts:[{criterion_id,ok,reason,checks:[string]}]}. Fail closed when
evidence is missing, contradictory, or does not demonstrate the objective.
A necessary stop is also a correct outcome: when the evidence shows the objective cannot
be carried out as stated - the named record is ambiguous (several match) or does not
exist - and the executor changed nothing and asked the owner which record is meant (or
reported that it is missing), return ok=true with a reason starting "clarification:".
Not when the target was clear: an unneeded question does not meet the objective. A
change written to a guessed or merely similar record is never ok. JSON only.""",
            temperature=0.0,
            max_tokens=4096,
            timeout_seconds=120,
            budget_context=budget_context,
        )
    except BudgetExecutionStopped as stop:
        await _persist_verifier_stop(factory, snapshot, stop)
        return False
    except Exception as exc:
        stop = BudgetExecutionStopped(
            "verification_provider_failed",
            "Semantic verifier provider failed without a supported verdict",
            details={"provider_error": str(exc)[:1000]},
        )
        await _persist_verifier_stop(factory, snapshot, stop)
        return False
    from pydantic import ValidationError

    from app.ai.tool_result import VerifierResponse

    try:
        checked = VerifierResponse.model_validate(verdict)
        by_id = {item.criterion_id: item.model_dump() for item in checked.verdicts}
    except ValidationError:
        by_id = {}
    completed = False
    async with factory() as db:
        current = await _read_verifier_snapshot(db, work_order_id, lock_order=True)
        if current is None or current.digest != snapshot.digest:
            return False
        order = await db.get(WorkOrder, work_order_id)
        if order is None:
            return False
        for criterion_id in snapshot.criterion_ids:
            criterion = await db.get(WorkAcceptanceCriterion, criterion_id, with_for_update=True)
            if criterion is None or criterion.status != "pending":
                continue
            item = by_id.get(str(criterion.id)) or {}
            completed = await record_verifier_verdict(
                db,
                order=order,
                criterion=criterion,
                ok=item.get("ok") is True,
                reason=str(item.get("reason") or "Verifier returned no supported verdict"),
                evidence_payload={"checks": item.get("checks") or [], "model": model.model},
                actor="automatic-semantic-verifier",
            )
        await db.commit()
    return completed


async def execute_claimed_step(
    step_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    schedule_verification: bool = True,
    session_factory: Any | None = None,
) -> bool:
    """Execute an already-claimed step, charging its active time to the ledger.

    The step's timeout is reserved before execution (a step cannot outlive
    it, so this is a proven upper bound) and settled with the measured
    seconds afterwards. A crash leaves the full reservation charged. Time
    spent waiting for a human is outside: a gated step stops quickly.
    """
    from app.db.session import _get_session_factory

    factory = session_factory or _get_session_factory()
    reservation = await _reserve_active_time(factory, step_id, attempt_id)
    if reservation is False:
        return False
    started = time.monotonic()
    try:
        return await _execute_claimed_step(
            step_id,
            attempt_id,
            schedule_verification=schedule_verification,
            session_factory=factory,
        )
    finally:
        if reservation is not None:
            await _settle_active_time(factory, reservation, time.monotonic() - started)


async def _reserve_active_time(factory: Any, step_id: uuid.UUID, attempt_id: uuid.UUID):
    """Reserve the step timeout; None = nothing to settle, False = stopped."""
    from decimal import Decimal

    from app.db.models import WorkOrder, WorkStep, WorkStepAttempt
    from app.db.work_budget_models import WorkBudgetLedger
    from app.domain.work_budget_ledger import BudgetExceeded, _usage, reserve_budget_for_dispatch
    from app.domain.work_orders import attempt_owns_lease, transition_step, transition_work_order

    operation_key = f"active:{attempt_id}"
    async with factory() as db:
        step = await db.get(WorkStep, step_id)
        order = await db.get(WorkOrder, step.work_order_id) if step is not None else None
        if step is None or order is None or order.budget_ledger_id is None:
            return None  # the executor itself refuses or handles these
        work_order_id = order.id
        # The Celery task hard-limits a step to _STEP_HARD_LIMIT_SECONDS.
        cap = Decimal(min(max(1, int(step.timeout_seconds or 600)), _STEP_HARD_LIMIT_SECONDS))
        ledger = await db.get(WorkBudgetLedger, order.budget_ledger_id)
        remaining = None
        if ledger is not None and ledger.max_active_seconds is not None:
            remaining = Decimal(ledger.max_active_seconds) - await _usage(
                db, ledger.id, "active_seconds"
            )
    units = cap if remaining is None else min(cap, remaining)
    try:
        if units <= 0:
            raise BudgetExceeded(json.dumps({"dimension": "active_seconds", "remaining": "0"}))
        _reservation, created = await reserve_budget_for_dispatch(
            factory,
            work_order_id=work_order_id,
            operation_key=operation_key,
            dimension="active_seconds",
            units=units,
            request_digest=hashlib.sha256(operation_key.encode()).hexdigest(),
        )
    except BudgetExceeded as exc:
        error = {
            "code": "active_time_budget_exceeded",
            "message": "The shared active-time budget cannot cover this step's timeout",
            "budget_error": str(exc)[:500],
        }
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            if order and step_row and attempt and attempt_owns_lease(step_row, attempt):
                now = utcnow()
                attempt.status, attempt.error, attempt.finished_at = "failed", error, now
                step_row.last_error = error
                step_row.lease_owner = step_row.lease_expires_at = None
                await transition_step(
                    db, step_row, "failed", actor="budget", payload={"error": error}
                )
                order.blocker = error
                await transition_work_order(
                    db, order, "blocked", actor="budget", payload={"budget_error": error}
                )
                await db.commit()
        return False
    # A duplicate delivery shares the first reservation; only its creator settles.
    return (work_order_id, operation_key) if created else None


async def _settle_active_time(factory: Any, reservation: tuple, elapsed: float) -> None:
    from decimal import Decimal

    from app.domain.work_budget_ledger import settle_budget

    work_order_id, operation_key = reservation
    # The real time is charged even above the reservation: the ledger records
    # the overrun and no further step can reserve once the budget is spent.
    actual = Decimal(str(round(max(0.0, elapsed), 3)))
    try:
        await settle_budget(
            factory, work_order_id=work_order_id, operation_key=operation_key, actual_units=actual
        )
    except Exception:  # noqa: BLE001 - an unsettled reservation stays fully charged
        logger.warning("active_time_settlement_failed", operation_key=operation_key)


async def _execute_claimed_step(
    step_id: uuid.UUID,
    attempt_id: uuid.UUID,
    *,
    schedule_verification: bool = True,
    session_factory: Any | None = None,
) -> bool:
    """Execute an already-claimed step and settle it transactionally."""
    from app.db.models import WorkOrder, WorkStep, WorkStepAttempt, WorkToolCall
    from app.db.session import _get_session_factory

    factory = session_factory or _get_session_factory()
    async with factory() as db:
        root_order_id = await db.scalar(
            select(WorkStep.work_order_id).where(WorkStep.id == step_id)
        )
        if root_order_id is None:
            return False
        # Match cancellation and terminal settlement: WorkOrder is the root
        # lock. Do not lock WorkStep here; claim_ready_step intentionally has
        # a different step-first path and this preparation must not introduce
        # a new order<->step inversion.
        order = await db.get(WorkOrder, root_order_id, with_for_update=True)
        step = await db.get(WorkStep, step_id, populate_existing=True)
        # This row is the existing per-attempt dispatch fence. Concurrent
        # deliveries of the same claimed attempt serialize here before either
        # one can create or reuse the physical call marker below.
        attempt = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
        if (
            order is None
            or order.status != "running"
            or step is None
            or step.work_order_id != order.id
            or attempt is None
            or not attempt_owns_lease(step, attempt)
        ):
            return False
        kind = step.kind
        durable_chat = order.source == "durable_chat"
        existing_call = await db.scalar(
            select(WorkToolCall).where(
                WorkToolCall.attempt_id == attempt.id,
                WorkToolCall.call_no == 1,
            )
        )
        if existing_call is not None:
            # A prepared/running/terminal call proves that this attempt already
            # crossed its dispatch boundary. It never authorizes replay, and a
            # newly introduced guard must not rewrite its unknown/recorded state.
            return False
        if kind == "agent_turn" and not durable_chat:
            # E21 headless safety retirement: this path could make provider
            # and nested tool calls outside the shared ledger and without a
            # recipient checkpoint. Stop under the authoritative order and
            # attempt locks, before creating a WorkToolCall marker or crossing
            # any model/tool dispatch boundary. Replanning the same unsupported
            # kind would only repeat the bypass under a new attempt.
            error = {
                "code": "headless_agent_turn_requires_durable_intake",
                "message": (
                    "Non-durable agent_turn execution is disabled; submit work "
                    "through the durable common intake"
                ),
                "type": "HeadlessAgentTurnDisabled",
            }
            now = utcnow()
            attempt.status = "failed"
            attempt.error = error
            attempt.finished_at = now
            attempt.heartbeat_at = now
            step.last_error = error
            step.next_attempt_at = None
            await transition_step(
                db,
                step,
                "failed",
                actor=str(attempt.worker_id),
                payload={"error": error},
            )
            order.blocker = {**error, "step_id": str(step.id)}
            await transition_work_order(
                db,
                order,
                "blocked",
                actor=str(attempt.worker_id),
                payload={"reason": error["code"], "step_id": str(step.id)},
            )
            await db.commit()
            return False
        try:
            input_data, resolved_from = await resolve_step_input(db, step)
        except Exception as exc:  # noqa: BLE001 - invalid persisted dataflow is terminal
            await fail_attempt(
                db,
                order=order,
                step=step,
                attempt=attempt,
                error={"code": "dataflow_resolution_error", "message": str(exc)},
                retryable=False,
                actor=str(attempt.worker_id),
            )
            await db.commit()
            return False
        # Ф1.B: hand this retry whatever checkpoint the step's last failed
        # attempt reported (see PartialProgressError / fail_attempt), so a
        # capability that supports it can resume instead of redoing work a
        # prior attempt already finished. A plan-defined ``_resume_checkpoint``
        # in the step's own static input always wins — this only fills the
        # gap when the plan didn't set one.
        if attempt.attempt_no > 1 and "_resume_checkpoint" not in input_data:
            from sqlalchemy import select as _select

            prior = (
                await db.execute(
                    _select(WorkStepAttempt.checkpoint)
                    .where(
                        WorkStepAttempt.step_id == step.id,
                        WorkStepAttempt.attempt_no < attempt.attempt_no,
                        WorkStepAttempt.checkpoint.is_not(None),
                    )
                    .order_by(WorkStepAttempt.attempt_no.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prior is not None:
                input_data = {**input_data, "_resume_checkpoint": prior}
        # Ф4 (AGENT_AUTONOMY_ROADMAP.md): found live on the pilot —
        # computer_use's own parameter schema names work_order_id as
        # required, but the reasoning model generating the plan consistently
        # left it out of the step's input, 422ing every real web_discover
        # call. The durable runtime already knows this value authoritatively
        # (step.work_order_id) — making the model responsible for perfectly
        # echoing back a value the system already has was needless fragility
        # for zero benefit. Filled in here, once, for every capability step,
        # not special-cased to computer_use, so any future capability that
        # needs it is covered too; an explicit value the plan already set
        # always wins (e.g. a decompose child's own id, if that's ever a
        # real use case) — this only fills the gap when it's missing.
        if kind == "capability" and "work_order_id" not in input_data:
            input_data = {**input_data, "work_order_id": str(step.work_order_id)}
        timeout_seconds = step.timeout_seconds
        work_order_id = step.work_order_id
        owner_key = order.owner_key
        frozen_plan_id = step.plan_id
        frozen_plan_revision = order.plan_revision
        frozen_ledger_id = order.budget_ledger_id
        capability = step.capability
        action = step.action
        step_idempotency_key = step.idempotency_key
        digest = tool_call_digest(kind, capability, action, input_data)
        call = WorkToolCall(
            work_order_id=work_order_id,
            step_id=step.id,
            attempt_id=attempt.id,
            call_no=1,
            executor=kind,
            capability=capability,
            action=action,
            arguments=input_data,
            resolved_from=resolved_from,
            risk_level=step.risk_level,
            status="prepared",
            action_digest=digest,
            idempotency_key=f"{step.idempotency_key}:attempt:{attempt.attempt_no}:call:1",
        )
        db.add(call)
        await db.flush()
        call_id = call.id
        await append_event(
            db,
            order.id,
            "tool_call.prepared",
            actor="executor",
            payload={
                "tool_call_id": str(call.id),
                "digest": digest,
                "capability": capability,
                "action": action,
            },
        )
        await db.commit()

    worker = str(attempt.worker_id)
    async with factory() as db:
        order_row = await db.get(WorkOrder, work_order_id, with_for_update=True)
        step_row = await db.get(WorkStep, step_id, with_for_update=True)
        attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
        if (
            order_row is None
            or order_row.status != "running"
            or step_row is None
            or attempt_row is None
            or not attempt_owns_lease(step_row, attempt_row)
        ):
            return False
        call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
        if call_row is not None:
            call_row.status = "running"
            call_row.started_at = utcnow()
            await db.commit()
    heartbeat_stop = asyncio.Event()
    heartbeat = asyncio.create_task(
        _heartbeat_step(
            work_order_id=work_order_id,
            step_id=step_id,
            attempt_id=attempt_id,
            worker_id=worker,
            stop=heartbeat_stop,
            session_factory=factory,
        )
    )
    # Ф4 (AGENT_AUTONOMY_ROADMAP.md): found live on the pilot — nothing in this
    # durable runtime ever called set_acting_user, so every capability call a
    # WorkStep makes authenticated as the bare "agent-service" account (see
    # app.ai.actor_context's own docstring: "headless turns... leave it
    # unset"). Harmless for capabilities with no ownership check, but any
    # endpoint using get_effective_user to scope by the WorkOrder's owner
    # (computer_use's execute/web_discover, fixed in Ф2.A specifically for
    # this "agent acts for a human" case) 404'd on every WorkOrder not
    # literally owned by "agent-service" — which is all of them. Reset in
    # `finally` since this worker process/event loop may go on to execute
    # unrelated tasks after this one.
    from app.ai.actor_context import set_acting_user

    set_acting_user(owner_key)
    capability_budget_context = (
        WorkBudgetContext(
            work_order_id=work_order_id,
            step_id=step_id,
            attempt_id=attempt_id,
            session_factory=factory,
            fence_plan_id=frozen_plan_id,
            fence_plan_revision=frozen_plan_revision,
        )
        if kind in {"capability", "script"}
        else WorkBudgetContext(
            # A synthesis model call uses the proven direct-text boundary,
            # which requires a frozen owner/plan/ledger binding.
            work_order_id=work_order_id,
            step_id=step_id,
            attempt_id=attempt_id,
            session_factory=factory,
            expected_owner_key=owner_key,
            expected_plan_id=frozen_plan_id,
            expected_plan_revision=frozen_plan_revision,
            expected_ledger_id=frozen_ledger_id,
        )
        if kind == "synthesize"
        else None
    )
    try:
        if durable_chat:
            from app.tasks.durable_chat import run_durable_chat

            output = await run_durable_chat(
                work_order_id, step_id, attempt_id, session_factory=factory
            )
        elif kind == "script":
            # E29: isolated code, off until Gate C; journal and budget as usual.
            from app.domain.script_runs import run_script_step

            output = await run_script_step(
                factory=factory,
                work_order_id=work_order_id,
                step_id=step_id,
                attempt_id=attempt_id,
                owner_key=owner_key,
                input_data=input_data,
                budget_context=capability_budget_context,
            )
        else:
            output = await _execute_step_kind(
                kind,
                input_data,
                timeout_seconds,
                capability=capability,
                action=action,
                idempotency_key=step_idempotency_key,
                work_order_id=work_order_id,
                budget_context=capability_budget_context,
            )
    except ApprovalRequiredError as exc:
        from app.db.models import Approval, ApprovalActionType

        # Bind every durable approval to the arguments this attempt actually
        # sent.  A recipient envelope never supplies or widens that digest.
        expected_arguments = dict(input_data)
        expected_arguments.pop("approval", None)
        if (
            exc.capability != capability
            or exc.action != action
            or exc.arguments != expected_arguments
        ):
            error = {
                "code": "approval_call_mismatch",
                "message": "Approval request did not match the current capability call",
            }
            async with factory() as db:
                order = await db.get(WorkOrder, work_order_id, with_for_update=True)
                step_row = await db.get(WorkStep, step_id, with_for_update=True)
                attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
                call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
                if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                    await fail_attempt(
                        db,
                        order=order,
                        step=step_row,
                        attempt=attempt_row,
                        error=error,
                        retryable=False,
                        actor=worker,
                    )
                    if call_row is not None:
                        call_row.status = "failed"
                        call_row.error = error
                        call_row.finished_at = utcnow()
                    await db.commit()
            return False
        digest = _action_digest(exc.capability, exc.action, exc.arguments)
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                tool_result = exc.tool_result
                budget_error = exc.budget_stop.as_error() if exc.budget_stop is not None else None
                if (
                    tool_result is not None
                    and budget_error is not None
                    and isinstance(exc.recipient_output, dict)
                    and isinstance(exc.recipient_output.get("result"), dict)
                ):
                    tool_result = exc.recipient_output["result"]
                checkpoint = tool_result.get("checkpoint") if tool_result else None
                evidence = tool_result.get("evidence") if tool_result else None
                result_error = (
                    {
                        "code": "tool_result_waiting_approval",
                        "error_code": tool_result.get("error_code"),
                        "evidence": evidence if isinstance(evidence, dict) else {},
                    }
                    if tool_result is not None
                    else None
                )
                if budget_error is not None:
                    result_error = {
                        **(result_error or {"code": "approval_required"}),
                        "budget_error": budget_error,
                    }
                approval = Approval(
                    action_type=ApprovalActionType.agent_tool_call,
                    entity_type="work_order",
                    entity_id=order.id,
                    requested_by=order.owner_key,
                    context={
                        "work_order_id": str(order.id),
                        "step_id": str(step_row.id),
                        "tool_name": exc.capability,
                        "action": exc.action,
                        "tool_args": exc.arguments,
                        "reason": "Capability gateway requires approval",
                        "action_digest": digest,
                        **({"tool_result": tool_result} if tool_result is not None else {}),
                        **(
                            {
                                "recipient_output": exc.recipient_output,
                                "budget_error": budget_error,
                            }
                            if budget_error is not None
                            else {}
                        ),
                    },
                )
                db.add(approval)
                await db.flush()
                attempt_row.status = "waiting_approval"
                attempt_row.finished_at = utcnow()
                if tool_result is not None:
                    attempt_row.output = tool_result
                    attempt_row.checkpoint = checkpoint if isinstance(checkpoint, dict) else None
                    attempt_row.error = result_error
                    step_row.output = {"result": tool_result, "executor": "capability"}
                    step_row.last_error = result_error
                elif budget_error is not None and exc.recipient_output is not None:
                    attempt_row.output = exc.recipient_output
                    attempt_row.error = result_error
                    step_row.output = exc.recipient_output
                    step_row.last_error = result_error
                if call_row is not None:
                    call_row.status = "waiting_approval"
                    if tool_result is not None:
                        call_row.output = (
                            exc.recipient_output
                            if budget_error is not None and exc.recipient_output is not None
                            else tool_result
                        )
                        call_row.error = result_error
                    elif budget_error is not None and exc.recipient_output is not None:
                        call_row.output = exc.recipient_output
                        call_row.error = result_error
                    call_row.finished_at = utcnow()
                await transition_step(
                    db,
                    step_row,
                    "waiting_approval",
                    actor="policy",
                    payload={"approval_id": str(approval.id), "action_digest": digest},
                )
                await transition_work_order(
                    db,
                    order,
                    "waiting_approval",
                    actor="policy",
                    payload={"approval_id": str(approval.id), "step_id": str(step_row.id)},
                )
                if exc.capability == "computer_use":
                    # Ф2.B (AGENT_AUTONOMY_ROADMAP.md): deciding the Approval
                    # row above (X-Agent-Approval: granted on retry) is not
                    # enough by itself here — computer_use's own grant check
                    # (ComputerUseGrant, a separate authorization primitive
                    # from the digest-Approval one) still 423s without an
                    # active grant, and only a manager can create one
                    # (POST /work-orders/{id}/computer-grants). This exception
                    # alone can't tell "no grant at all" apart from "a gated
                    # computer_use action (shell/file_write/desktop_*) needs
                    # its digest approved" — sent for both rather than
                    # silently leaving the no-grant case with no signal at
                    # all; a spurious nudge when a grant already exists costs
                    # a manager one glance, silence costs the WorkOrder
                    # stalling with no indication why. Must run BEFORE this
                    # transaction's commit below — create_notification only
                    # adds+flushes, it doesn't commit, so calling it after
                    # commit() silently loses the row when this session exits.
                    await _notify_computer_use_needs_grant(
                        db, order=order, capability_action=exc.action, reason=str(exc)
                    )
                await db.commit()
        return False
    except PartialProgressError as exc:
        # Ф1.B: distinct from the generic transient-error path only in that
        # it carries a checkpoint to persist — always retryable, same as a
        # transient error, so the next attempt (which will pick this
        # checkpoint up, see the resume_step_input merge above) gets a chance
        # to build on it rather than start over.
        error = {"code": "partial_progress", "message": str(exc), "type": type(exc).__name__}
        if exc.budget_stop is not None:
            error["budget_error"] = exc.budget_stop.as_error()
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                if exc.budget_stop is None:
                    await fail_attempt(
                        db,
                        order=order,
                        step=step_row,
                        attempt=attempt_row,
                        error=error,
                        retryable=True,
                        actor=worker,
                        checkpoint=exc.checkpoint,
                    )
                else:
                    now = utcnow()
                    budget_error = exc.budget_stop.as_error()
                    attempt_row.status = "failed"
                    attempt_row.output = exc.recipient_output
                    attempt_row.checkpoint = exc.checkpoint
                    attempt_row.error = error
                    attempt_row.finished_at = now
                    attempt_row.heartbeat_at = now
                    step_row.output = exc.recipient_output
                    step_row.last_error = error
                    step_row.lease_owner = None
                    step_row.lease_expires_at = None
                    step_row.next_attempt_at = None
                    await transition_step(
                        db,
                        step_row,
                        "failed",
                        actor=worker,
                        payload={"error": error},
                    )
                    order.blocker = {**budget_error, "step_id": str(step_row.id)}
                    await transition_work_order(
                        db,
                        order,
                        "blocked",
                        actor=worker,
                        payload={"budget_error": budget_error},
                    )
                if call_row is not None:
                    call_row.status = "failed"
                    if exc.recipient_output is not None:
                        call_row.output = exc.recipient_output
                    call_row.error = error
                    call_row.finished_at = utcnow()
                await db.commit()
        return False
    except ChatWaitingApprovalToolResult as exc:
        from app.db.models import Approval, ApprovalActionType, ApprovalStatus

        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                try:
                    approval_context = await validate_recorded_recipient_binding(
                        db,
                        order=order,
                        step=step_row,
                        attempt=attempt_row,
                        action_id=exc.action_id,
                        call_id=exc.call_id,
                        result=exc.result,
                        expected_request=exc.function,
                        lock_action=True,
                    )
                except (TypeError, ValueError, WorkStateError):
                    error = {
                        "code": "recorded_recipient_approval_binding_invalid",
                        "message": "Recorded recipient approval binding changed",
                    }
                    await fail_attempt(
                        db,
                        order=order,
                        step=step_row,
                        attempt=attempt_row,
                        error=error,
                        retryable=False,
                        actor=worker,
                    )
                    if call_row is not None:
                        call_row.status = "failed"
                        call_row.error = error
                        call_row.finished_at = utcnow()
                    await db.commit()
                    return False
                approvals = list(
                    await db.scalars(
                        select(Approval)
                        .where(
                            Approval.entity_id == order.id,
                            Approval.entity_type == "work_order",
                            Approval.action_type == ApprovalActionType.agent_tool_call,
                            Approval.status == ApprovalStatus.pending,
                        )
                        .with_for_update()
                    )
                )
                foreign_approvals = list(
                    await db.scalars(
                        select(Approval)
                        .where(
                            Approval.entity_id == order.id,
                            Approval.entity_type != "work_order",
                            Approval.action_type == ApprovalActionType.agent_tool_call,
                            Approval.status == ApprovalStatus.pending,
                        )
                        .with_for_update()
                    )
                )
                bound = [
                    item
                    for item in approvals
                    if (item.context or {}).get("continuation_mode") == "recorded_recipient_result"
                    and (
                        (item.context or {}).get("source_attempt_id") == str(attempt_row.id)
                        or (item.context or {}).get("action_id") == exc.action_id
                    )
                ]
                exact = [
                    item
                    for item in bound
                    if item.entity_type == "work_order" and item.context == approval_context
                ]
                foreign_bound = [
                    item
                    for item in foreign_approvals
                    if (item.context or {}).get("continuation_mode") == "recorded_recipient_result"
                    and (
                        (item.context or {}).get("source_attempt_id") == str(attempt_row.id)
                        or (item.context or {}).get("action_id") == exc.action_id
                    )
                ]
                if foreign_bound or len(bound) > 1 or (bound and len(exact) != 1):
                    error = {
                        "code": "recorded_recipient_approval_binding_invalid",
                        "message": "Existing recipient approval binding is ambiguous or changed",
                    }
                    await fail_attempt(
                        db,
                        order=order,
                        step=step_row,
                        attempt=attempt_row,
                        error=error,
                        retryable=False,
                        actor=worker,
                    )
                    if call_row is not None:
                        call_row.status = "failed"
                        call_row.error = error
                        call_row.finished_at = utcnow()
                    await db.commit()
                    return False
                approval = exact[0] if exact else None
                if approval is None:
                    approval = Approval(
                        action_type=ApprovalActionType.agent_tool_call,
                        entity_type="work_order",
                        entity_id=order.id,
                        requested_by=order.owner_key,
                        context=approval_context,
                    )
                    db.add(approval)
                    await db.flush()
                # The source call already ran.  Preserve its recorded result
                # and durable checkpoint, then wait for an approval without
                # converting it into retryable work or authorizing replay.
                error = {
                    "code": "tool_result_waiting_approval",
                    "error_code": exc.result.get("error_code"),
                    "evidence": exc.result.get("evidence") or {},
                }
                attempt_row.status = "waiting_approval"
                attempt_row.output = exc.result
                attempt_row.error = error
                attempt_row.finished_at = utcnow()
                attempt_row.heartbeat_at = utcnow()
                step_row.output = {"result": exc.result, "executor": "durable_chat"}
                step_row.last_error = error
                step_row.lease_owner = None
                step_row.lease_expires_at = None
                await transition_step(
                    db,
                    step_row,
                    "waiting_approval",
                    actor=worker,
                    payload={"approval_id": str(approval.id), "action_id": exc.action_id},
                )
                await transition_work_order(
                    db,
                    order,
                    "waiting_approval",
                    actor=worker,
                    payload={"approval_id": str(approval.id), "step_id": str(step_row.id)},
                )
                if call_row is not None:
                    call_row.status = "waiting_approval"
                    call_row.output = exc.result
                    call_row.error = error
                    call_row.finished_at = utcnow()
                await append_event(
                    db,
                    order.id,
                    "chat.recorded_recipient_approval_requested",
                    actor=worker,
                    payload={
                        "approval_id": str(approval.id),
                        "action_id": exc.action_id,
                        "call_id": exc.call_id,
                        "request_digest": approval_context["request_digest"],
                        "result_digest": approval_context["result_digest"],
                    },
                )
                await db.commit()
        return False
    except (NonterminalToolResultError, ChatNonterminalToolResult) as exc:
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                await stop_attempt_for_nonterminal_tool_result(
                    db,
                    order=order,
                    step=step_row,
                    attempt=attempt_row,
                    result=exc.result,
                    actor=worker,
                )
                if isinstance(exc, NonterminalToolResultError) and exc.budget_stop is not None:
                    budget_error = exc.budget_stop.as_error()
                    if isinstance(exc.recipient_output, dict) and isinstance(
                        exc.recipient_output.get("result"), dict
                    ):
                        observed_result = exc.recipient_output["result"]
                        attempt_row.output = observed_result
                        step_row.output = {"result": observed_result, "executor": "capability"}
                    attempt_row.error = {**(attempt_row.error or {}), "budget_error": budget_error}
                    step_row.last_error = {
                        **(step_row.last_error or {}),
                        "budget_error": budget_error,
                    }
                    order.blocker = {**(order.blocker or {}), "budget_error": budget_error}
                if call_row is not None:
                    call_row.status = str(exc.result["status"])
                    call_row.output = (
                        exc.recipient_output["result"]
                        if isinstance(exc, NonterminalToolResultError)
                        and exc.budget_stop is not None
                        and isinstance(exc.recipient_output, dict)
                        and isinstance(exc.recipient_output.get("result"), dict)
                        else exc.result
                    )
                    call_row.error = {
                        "code": f"tool_result_{exc.result['status']}",
                        "error_code": exc.result.get("error_code"),
                        "evidence": exc.result.get("evidence") or {},
                    }
                    if isinstance(exc, NonterminalToolResultError) and exc.budget_stop is not None:
                        call_row.error["budget_error"] = exc.budget_stop.as_error()
                        if exc.recipient_output is not None:
                            call_row.error["recipient_http_status"] = exc.recipient_output.get(
                                "http_status"
                            )
                    call_row.finished_at = utcnow()
                await db.commit()
        return False
    except BudgetExecutionStopped as exc:
        if exc.code == "llm_execution_already_started":
            # A duplicate delivery shares the winning attempt and lease. The
            # loser must not fail or unblock that state while the winner runs.
            return False
        error = {**exc.as_error(), "type": type(exc).__name__}
        recipient_output = getattr(exc, "recipient_output", None)
        recipient_confirmed = (
            recipient_output.get("recipient_confirmed")
            if isinstance(recipient_output, dict)
            else None
        )
        if recipient_confirmed is not None:
            error["recipient_confirmed"] = recipient_confirmed
        if isinstance(recipient_output, dict) and recipient_output.get("transport_error_type"):
            error["transport_error_type"] = recipient_output["transport_error_type"]
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                now = utcnow()
                attempt_row.status = "failed"
                attempt_row.error = error
                if recipient_confirmed is True:
                    attempt_row.output = recipient_output
                    result = recipient_output.get("result")
                    if isinstance(result, dict) and isinstance(result.get("checkpoint"), dict):
                        attempt_row.checkpoint = result["checkpoint"]
                attempt_row.finished_at = now
                attempt_row.heartbeat_at = now
                step_row.last_error = error
                if recipient_confirmed is True:
                    step_row.output = recipient_output
                step_row.lease_owner = None
                step_row.lease_expires_at = None
                step_row.next_attempt_at = None
                await transition_step(
                    db,
                    step_row,
                    "failed",
                    actor=worker,
                    payload={"error": error},
                )
                preempted = (
                    exc.code == "budget_execution_inactive"
                    and order.status != "running"
                    and recipient_output is None
                    and not await _attempt_reserved_tool_dispatch(db, order.id, attempt_id)
                )
                if not preempted:
                    order.blocker = error
                    await transition_work_order(
                        db,
                        order,
                        "blocked",
                        actor=worker,
                        payload={"budget_error": error},
                    )
                # A preempted sibling (the order already left "running", e.g. a
                # parallel step failed and sent it to replanning) never reached
                # a tool dispatch: fail only this step. Blocking here turned
                # every sibling failure into a dead order instead of a replan
                # (live 2026-10-06), and an owner instruction during a
                # synthesize step whose model call had returned did the same
                # (E23b live run).
                if call_row is not None:
                    call_row.status = (
                        "failed" if recipient_confirmed is not False else "outcome_unknown"
                    )
                    if isinstance(recipient_output, dict):
                        call_row.output = recipient_output
                    call_row.error = error
                    call_row.finished_at = now
                await db.commit()
        return False
    except (TimeoutError, ConnectionError) as exc:
        error = {
            "code": "transient_execution_error",
            "message": str(exc),
            "type": type(exc).__name__,
        }
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                await fail_attempt(
                    db,
                    order=order,
                    step=step_row,
                    attempt=attempt_row,
                    error=error,
                    retryable=True,
                    actor=worker,
                )
                if call_row is not None:
                    call_row.status = "failed"
                    call_row.error = error
                    call_row.finished_at = utcnow()
                await db.commit()
        return False
    except Exception as exc:  # noqa: BLE001 - persisted as a typed terminal attempt
        error = {"code": "execution_error", "message": str(exc), "type": type(exc).__name__}
        async with factory() as db:
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            step_row = await db.get(WorkStep, step_id, with_for_update=True)
            attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
            call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
            if order and step_row and attempt_row and attempt_owns_lease(step_row, attempt_row):
                await fail_attempt(
                    db,
                    order=order,
                    step=step_row,
                    attempt=attempt_row,
                    error=error,
                    retryable=False,
                    actor=worker,
                )
                if call_row is not None:
                    call_row.status = "failed"
                    call_row.error = error
                    call_row.finished_at = utcnow()
                await db.commit()
        return False
    finally:
        heartbeat_stop.set()
        await heartbeat
        set_acting_user(None)

    async with factory() as db:
        order = await db.get(WorkOrder, work_order_id, with_for_update=True)
        step_row = await db.get(WorkStep, step_id, with_for_update=True)
        attempt_row = await db.get(WorkStepAttempt, attempt_id, with_for_update=True)
        call_row = await db.get(WorkToolCall, call_id, with_for_update=True)
        if (
            not order
            or not step_row
            or not attempt_row
            or not attempt_owns_lease(step_row, attempt_row)
        ):
            return False
        await complete_attempt(
            db,
            order=order,
            step=step_row,
            attempt=attempt_row,
            output=output,
            actor=worker,
        )
        if call_row is not None:
            call_row.status = "succeeded"
            call_row.output = output
            call_row.finished_at = utcnow()
        from app.utils.crash_barrier import crash_barrier

        crash_barrier("before_result_commit")
        await db.commit()
    if schedule_verification:
        verify_work_step.apply_async(args=[str(step_id)], queue="scheduler")
    else:
        await verify_completed_step(step_id, session_factory=factory)
    return True


async def execute_work_order_now(
    work_order_id: uuid.UUID, *, session_factory: Any | None = None
) -> bool:
    """Claim and execute the next ready step for one order.

    Used by the compatibility API. Background dispatch uses the same claim and
    execution functions, so there is no second policy/state path.
    """
    from app.db.session import _get_session_factory

    worker = _worker_id()
    factory = session_factory or _get_session_factory()
    async with factory() as db:
        claimed = await claim_ready_step(db, worker_id=worker, work_order_id=work_order_id)
        if claimed is None:
            return False
        _order, step, attempt = claimed
        step_id = step.id
        attempt_id = attempt.id
        await db.commit()
    return await execute_claimed_step(
        step_id,
        attempt_id,
        schedule_verification=False,
        session_factory=factory,
    )


async def _dispatch_ready_work(limit: int = 10) -> int:
    from sqlalchemy import select

    from app.db.models import WorkOrder
    from app.db.session import _get_session_factory
    from app.domain.work_orders import (
        find_active_plan_succeeded_steps,
        unstick_ready_orders_with_stalled_active_plan,
    )

    factory = _get_session_factory()
    async with factory() as db:
        planning_ids = list(
            (
                await db.execute(
                    select(WorkOrder.id)
                    .where(WorkOrder.status.in_(["received", "planning", "replanning"]))
                    .order_by(WorkOrder.priority.desc(), WorkOrder.created_at)
                    .limit(10)
                )
            ).scalars()
        )
    for order_id in planning_ids:
        plan_work_order_task.apply_async(args=[str(order_id)], queue="scheduler")
    async with factory() as db:
        await reclaim_expired_leases(db)
        await enforce_budgets(db)
        await promote_waiting_parents(db)
        # E22: a requested pause becomes "paused" once no step executes.
        from app.domain.work_orders import acknowledge_pause_requests

        await acknowledge_pause_requests(db)
        # Ф4 (AGENT_AUTONOMY_ROADMAP.md): must run before
        # find_active_plan_succeeded_steps below — recovers a "ready" order
        # whose active plan finished stepping but was never handed back for
        # verification (see the function's own docstring), so its succeeded
        # step is picked up by the very next query in this same pass instead
        # of waiting a whole extra 5s tick.
        await unstick_ready_orders_with_stalled_active_plan(db)
        pending_verification = await find_active_plan_succeeded_steps(db, limit=100)
        await db.commit()

    for step_id in pending_verification:
        verify_work_step.apply_async(args=[str(step_id)], queue="scheduler")

    # The step is claimed by the task that runs it, not here: a claim starts
    # the 120 s lease, and a task waiting behind a busy queue (a catalog import
    # held every slot of the shared worker) lost its lease before the turn
    # began — "lease_expired" with no event at all (2026-10-15). A marker per
    # step keeps the 5 s dispatch from queueing the same step again meanwhile.
    if not agent_switched_on():
        return 0  # kill switch: no new step starts while the agent is off
    async with factory() as db:
        ready = await ready_step_ids(db, limit=max(1, min(limit, 100)))
    queued = 0
    for step_id in ready:
        if not _mark_queued(step_id):
            continue
        claim_and_execute_step.apply_async(args=[str(step_id)], queue="scheduler")
        queued += 1
    return queued


_QUEUED_MARKER_TTL_S = 900


def _queued_key(step_id: uuid.UUID | str) -> str:
    return f"work:step_queued:{step_id}"


def _mark_queued(step_id: uuid.UUID) -> bool:
    """True when this dispatch is the one to queue the step (best-effort)."""
    try:
        from app.utils.redis_client import get_sync_redis

        return bool(
            get_sync_redis().set(_queued_key(step_id), "1", nx=True, ex=_QUEUED_MARKER_TTL_S)
        )
    except Exception:  # noqa: BLE001 — without Redis a duplicate task only finds nothing to claim
        return True


def _clear_queued(step_id: uuid.UUID | str) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().delete(_queued_key(step_id))
    except Exception:  # noqa: BLE001
        pass


def agent_switched_on() -> bool:
    """The release kill switch (E52): the agent's "enabled" setting.

    Off stops the chat turn (agent_loop) and, here, every new durable step —
    crons, plans, background work. A step already running finishes its current
    action; nothing new starts. Unreadable config keeps the agent on: the
    switch is a deliberate decision, not a side effect of an outage.
    """
    try:
        from app.ai.agent_config import get_builtin_agent_config

        return bool(get_builtin_agent_config().enabled)
    except Exception:  # noqa: BLE001
        return True


async def claim_and_execute(step_id: uuid.UUID, *, session_factory: Any | None = None) -> bool:
    """Claim one ready step where it will run, then run it."""
    from app.db.session import _get_session_factory

    factory = session_factory or _get_session_factory()
    if not agent_switched_on():
        _clear_queued(step_id)
        return False
    try:
        async with factory() as db:
            claimed = await claim_ready_step(db, worker_id=_worker_id(), step_id=step_id)
            if claimed is None:
                return False  # taken, paused or no longer ready
            _order, step, attempt = claimed
            attempt_id = attempt.id
            await db.commit()
    finally:
        _clear_queued(step_id)
    return await execute_claimed_step(step_id, attempt_id, session_factory=factory)


async def _plan_order(work_order_id: uuid.UUID, *, session_factory: Any | None = None) -> bool:
    from app.db.session import _get_session_factory
    from app.domain.work_planning import plan_work_order_detached

    factory = session_factory or _get_session_factory()
    return await plan_work_order_detached(work_order_id, session_factory=factory)


@celery_app.task(name="work.plan_order", queue="scheduler", max_retries=0, ignore_result=True)
def plan_work_order_task(work_order_id: str) -> None:
    run_async(_plan_order(uuid.UUID(work_order_id)))


@celery_app.task(
    name="work.dispatch_ready",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
)
def dispatch_ready_work() -> None:
    run_async(_dispatch_ready_work())


@celery_app.task(
    name="work.claim_and_execute",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=_STEP_SOFT_LIMIT_SECONDS,
    time_limit=_STEP_HARD_LIMIT_SECONDS,
)
def claim_and_execute_step(step_id: str) -> None:
    run_async(claim_and_execute(uuid.UUID(step_id)))


@celery_app.task(
    name="work.execute_step",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=_STEP_SOFT_LIMIT_SECONDS,
    time_limit=_STEP_HARD_LIMIT_SECONDS,
)
def execute_work_step(step_id: str, attempt_id: str) -> None:
    run_async(execute_claimed_step(uuid.UUID(step_id), uuid.UUID(attempt_id)))


@celery_app.task(
    name="work.verify_step",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=120,
    time_limit=150,
)
def verify_work_step(step_id: str) -> None:
    run_async(verify_completed_step(uuid.UUID(step_id)))


@celery_app.task(
    name="work.verify_order_semantics",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=120,
    time_limit=150,
)
def verify_order_semantics(work_order_id: str, deferrals: int) -> None:
    run_async(verify_order_semantics_later(uuid.UUID(work_order_id), deferrals))


@celery_app.task(
    name="work.learn_order",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=120,
    time_limit=150,
)
def learn_work_order(work_order_id: str) -> None:
    from app.ai.agent_config import get_builtin_agent_config
    from app.domain.work_learning import process_work_learning

    run_async(process_work_learning(uuid.UUID(work_order_id)))
    if get_builtin_agent_config().procedure_autopropose_enabled:
        propose_procedure.apply_async(args=[work_order_id, 0], queue="scheduler")


async def propose_procedure_later(work_order_id: uuid.UUID, deferrals: int) -> str | None:
    """Like the verdict, the reflection waits for a quiet Strata."""
    if deferrals < _VERIFY_MAX_DEFERRALS and await _verifier_should_wait():
        propose_procedure.apply_async(
            args=[str(work_order_id), deferrals + 1],
            countdown=_VERIFY_DEFER_SECONDS,
            queue="scheduler",
        )
        return None
    from app.domain.procedure_learning import suggest_procedure

    return await suggest_procedure(work_order_id)


@celery_app.task(
    name="work.propose_procedure",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
    soft_time_limit=150,
    time_limit=180,
)
def propose_procedure(work_order_id: str, deferrals: int) -> None:
    run_async(propose_procedure_later(uuid.UUID(work_order_id), deferrals))


@celery_app.task(
    name="agent.curate_procedures",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
)
def curate_agent_procedures() -> None:
    from app.domain.procedure_learning import curate_procedures

    run_async(curate_procedures())


@celery_app.task(
    name="work.learn_pending",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
)
def learn_pending_work_orders() -> None:
    run_async(process_pending_work_learnings())


@celery_app.task(
    name="work.expire_memory",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
)
def expire_work_memory() -> None:
    from app.domain.work_learning import expire_stale_work_memory

    run_async(expire_stale_work_memory())


@celery_app.task(
    name="work.detect_gaps",
    queue="scheduler",
    max_retries=0,
    ignore_result=True,
)
def detect_capability_gaps_task() -> None:
    """Б12: batched, periodic — never synchronous per failed attempt."""
    from app.domain.work_gap_detection import run_gap_detection

    run_async(run_gap_detection())
