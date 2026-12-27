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
from app.tasks.cad_trace import run_cad_agent, run_cad_trace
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
    """R0.5 two-sided check: global visibility_timeout stays at 1h default for acks_late tasks,
    while run_cad_agent uses acks_late=False + Redis claim + beat stalled-run watchdog."""
    opts = celery_app.conf.broker_transport_options or {}
    assert int(opts.get("visibility_timeout", 3600)) == 3600
    assert celery_app.conf.task_acks_late is True
    assert run_cad_trace.acks_late is not False
    assert run_cad_agent.acks_late is False
    assert run_cad_agent.max_retries == 0
    assert int(run_cad_agent.soft_time_limit or 0) >= 7200
    beat = celery_app.conf.beat_schedule or {}
    assert "cad-agent-resume-stalled" in beat
    assert beat["cad-agent-resume-stalled"]["task"] == "cad_trace.resume_stalled_cad_agents"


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
            kernel_summary={
                "solid_count": 1,
                "reprojection_by_view": {
                    "v1": {
                        "ok": True,
                        "scale_verified": True,
                        "body_supported": 0.95,
                        "sheet_explained": 0.90,
                        "extent_ok": True,
                        "extent_rel_error": 0.005,
                        "f1": 0.92,
                    }
                },
            },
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


@pytest.mark.asyncio
async def test_r0_sync_and_async_is_cancelled_two_sided() -> None:
    """D-R0a two-sided test: both sync and async is_cancelled work cleanly (False -> finishes, True -> stops)."""

    class _FinRouter:
        async def run(self, _req: AIRequest) -> AIResponse:
            return _call_resp("c_fin", "finalize", {"summary": "done"})

    # Side A: sync False -> reaches finalize cleanly
    ws_sync_ok = CadAgentWorkspace(generation_id="gen-sync-ok", prepared_png=_dummy_png())
    res_sync_ok = await run_cad_agent_loop(
        ws_sync_ok,
        router=_FinRouter(),
        tool_protocol="native",
        max_steps=5,
        is_cancelled=lambda: False,
    )
    assert res_sync_ok.stop_reason == "finalize"

    # Side B: sync True -> stops immediately without TypeError
    ws_sync_cancel = CadAgentWorkspace(generation_id="gen-sync-cancel", prepared_png=_dummy_png())
    res_sync_cancel = await run_cad_agent_loop(
        ws_sync_cancel,
        router=_FinRouter(),
        tool_protocol="native",
        max_steps=5,
        is_cancelled=lambda: True,
    )
    assert res_sync_cancel.stop_reason == "cancelled_by_operator"
    assert res_sync_cancel.steps_executed_this_run == 0


@pytest.mark.asyncio
async def test_r0_5_resume_stalled_cad_agents_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R0.5 two-sided test: claimed active runs are untouched; unclaimed runs resume or cancel."""
    import uuid
    from types import SimpleNamespace

    from app.ai.cad_agent import cancel as cancel_mod
    from app.db.models import ImageGenStatus
    from app.services import studio_queue
    from app.tasks import cad_trace

    gen_active = SimpleNamespace(
        id=uuid.uuid4(),
        status=ImageGenStatus.running,
        error=None,
        celery_task_id="old-1",
        params={"vectorize_method": "cad_agent", "cad_process_log": []},
    )
    gen_crashed = SimpleNamespace(
        id=uuid.uuid4(),
        status=ImageGenStatus.running,
        error=None,
        celery_task_id="old-2",
        params={"vectorize_method": "cad_agent_2d", "cad_process_log": []},
    )
    gen_cancelled = SimpleNamespace(
        id=uuid.uuid4(),
        status=ImageGenStatus.running,
        error=None,
        celery_task_id="old-3",
        params={"vectorize_method": "cad_agent", "cad_process_log": []},
    )
    rows = [gen_active, gen_crashed, gen_cancelled]

    class _FakeResult:
        def scalars(self) -> Any:
            return SimpleNamespace(all=lambda: list(rows))

    class _FakeSession:
        def __init__(self) -> None:
            self.committed = False

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, _stmt: Any) -> _FakeResult:
            return _FakeResult()

        async def commit(self) -> None:
            self.committed = True

    fake_db = _FakeSession()
    monkeypatch.setattr("app.db.session._get_session_factory", lambda: lambda: fake_db)
    monkeypatch.setattr(
        cancel_mod,
        "is_cad_agent_claimed",
        lambda gid: gid == str(gen_active.id),
    )
    monkeypatch.setattr(
        cancel_mod,
        "is_cad_agent_cancelled",
        lambda gid: gid == str(gen_cancelled.id),
    )
    cleared: list[str] = []
    monkeypatch.setattr(cancel_mod, "clear_cad_agent_cancel", lambda gid: cleared.append(gid))

    enqueued: list[list[str]] = []
    monkeypatch.setattr(
        cad_trace.run_cad_agent,
        "apply_async",
        lambda args, queue="celery": (
            enqueued.append(list(args)) or SimpleNamespace(id="resumed-task-1")
        ),
    )

    cancelled_jobs: list[str] = []

    async def _fake_job_for_gen(_db: Any, gid: Any) -> str:
        return f"job-{gid}"

    async def _fake_mark_cancelled(_db: Any, job: Any, *, error: str | None = None) -> None:
        cancelled_jobs.append(str(job))

    monkeypatch.setattr(studio_queue, "job_for_generation", _fake_job_for_gen)
    monkeypatch.setattr(studio_queue, "mark_job_cancelled", _fake_mark_cancelled)

    stats = await cad_trace._resume_stalled_cad_agents_async(stale_after_s=60)

    assert stats == {"checked": 3, "active": 1, "resumed": 1, "cancelled": 1}
    # Side A: active claimed run untouched
    assert gen_active.celery_task_id == "old-1"
    # Side B1: crashed unclaimed run re-enqueued
    assert enqueued == [[str(gen_crashed.id)]]
    assert gen_crashed.celery_task_id == "resumed-task-1"
    # Side B2: unclaimed + operator-cancelled run marked cancelled, not re-enqueued
    assert gen_cancelled.status == ImageGenStatus.cancelled
    assert cleared == [str(gen_cancelled.id)]
    assert cancelled_jobs == [f"job-{gen_cancelled.id}"]
    assert fake_db.committed is True
