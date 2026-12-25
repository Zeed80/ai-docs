"""Unit tests for P2.5 long-running CAD agent checkpoints, resume after restart, and cancel."""

from __future__ import annotations

import io
from typing import Any

import pytest
from PIL import Image

from app.ai.cad_agent import (
    BuildRecord,
    CadAgentWorkspace,
    run_cad_agent_loop,
)
from app.ai.schemas import AIRequest, AIResponse, AITask, ProposedToolCall, ProviderKind
from app.tasks.cad_trace import run_cad_agent
from app.tasks.celery_app import celery_app


def _dummy_png() -> bytes:
    im = Image.new("RGB", (64, 64), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _call_resp(cid: str, name: str, args: dict[str, Any]) -> AIResponse:
    return AIResponse(
        task=AITask.CAD_SPEC_READ,
        provider=ProviderKind.STRATA,
        model="strata_nemochonk",
        text=None,
        proposed_tool_calls=[ProposedToolCall(id=cid, name=name, arguments=args)],
    )


class _SimulatedWorkerCrash(RuntimeError):
    pass


def test_p2_5_celery_visibility_timeout_and_task_limits() -> None:
    opts = celery_app.conf.broker_transport_options or {}
    assert int(opts.get("visibility_timeout", 0)) >= 14400
    assert run_cad_agent.max_retries == 0
    assert int(run_cad_agent.soft_time_limit or 0) >= 7200


@pytest.mark.asyncio
async def test_p2_5_checkpoint_kill_at_step_n_and_resume_without_duplicate_calls() -> None:
    """Kill loop after step 2 checkpoint, restart from saved state, continue at step 3 with 0 repeats."""
    persisted_state: dict[str, Any] = {}
    calls_made: list[int] = []

    class _CountingRouter:
        def __init__(self, script: list[AIResponse]) -> None:
            self._script = list(script)

        async def run(self, _req: AIRequest) -> AIResponse:
            calls_made.append(len(calls_made) + 1)
            return self._script.pop(0)

    # First run: steps 1 & 2 succeed, checkpoint after step 2 simulates worker crash
    ws1 = CadAgentWorkspace(generation_id="gen-resume-1", prepared_png=_dummy_png())
    ws1.register_build(
        BuildRecord(
            build_id="b1",
            step_index=1,
            ok=True,
            kernel_summary={"solid_count": 1},
            deterministic_score=0.9,
        )
    )

    async def _ckpt_and_crash(ws: CadAgentWorkspace, _entry: dict[str, Any]) -> None:
        persisted_state.clear()
        persisted_state.update(ws.to_state_dict())
        # Verify zero binary blobs leaked into serialized checkpoint
        assert "prepared_png" not in persisted_state
        if ws.completed_steps == 2:
            raise _SimulatedWorkerCrash("worker killed mid-run")

    router1 = _CountingRouter(
        [
            _call_resp("c1", "sheet_overview", {}),
            _call_resp("c2", "methods_list", {}),
            _call_resp(
                "c3", "finalize", {"build_id": "b1", "summary": "should not run before crash"}
            ),
        ]
    )
    with pytest.raises(_SimulatedWorkerCrash):
        await run_cad_agent_loop(
            ws1,
            router=router1,
            tool_protocol="native",
            on_checkpoint=_ckpt_and_crash,
        )

    assert len(calls_made) == 2
    assert len(persisted_state["step_history"]) == 2

    # Second run (worker restarted): restore workspace from persisted_state and resume at step 3
    ws2 = CadAgentWorkspace.from_state_dict(persisted_state, prepared_png=_dummy_png())
    router2 = _CountingRouter(
        [
            _call_resp("c3", "finalize", {"build_id": "b1", "summary": "Завершено после рестарта"}),
        ]
    )
    res = await run_cad_agent_loop(ws2, router=router2, tool_protocol="native")

    # Only 1 new LLM call (step 3); steps 1..2 were NOT repeated!
    assert len(calls_made) == 3
    assert res.steps_executed_this_run == 1
    assert res.total_steps == 3
    assert res.verdict.build_status == "built_verified"
    assert res.verdict.selected_build_id == "b1"


@pytest.mark.asyncio
async def test_p2_5_operator_cancel_stops_loop_and_finalizes_best_so_far() -> None:
    ws = CadAgentWorkspace(generation_id="gen-cancel-1", prepared_png=_dummy_png())
    ws.register_build(
        BuildRecord(
            build_id="b_best",
            step_index=1,
            ok=True,
            kernel_summary={"solid_count": 1},
            deterministic_score=0.88,
        )
    )
    cancelled = {"flag": False}

    class _Router:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, _req: AIRequest) -> AIResponse:
            self.calls += 1
            return _call_resp(f"c{self.calls}", "methods_list", {})

    async def _ckpt(w: CadAgentWorkspace, _entry: dict[str, Any]) -> None:
        if w.completed_steps >= 2:
            cancelled["flag"] = True

    async def _is_cancelled() -> bool:
        return cancelled["flag"]

    router = _Router()
    res = await run_cad_agent_loop(
        ws,
        router=router,
        tool_protocol="native",
        max_steps=20,
        on_checkpoint=_ckpt,
        is_cancelled=_is_cancelled,
    )
    assert router.calls == 2
    assert res.stop_reason == "cancelled_by_operator"
    assert res.verdict.selected_build_id == "b_best"
    assert res.verdict.build_status == "preview_review_required"
    assert any(b["code"] == "CANCELLED_BY_OPERATOR" for b in res.verdict.blockers)
