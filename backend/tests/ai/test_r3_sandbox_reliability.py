"""Two-sided tests for R3.3 atomic accepted_steps + session rollback on compile failure."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from app.ai.cad_agent.tools import build_default_core_registry
from app.ai.cad_agent.workspace import CadAgentWorkspace


@pytest.mark.asyncio
async def test_r3_3_compile_failure_rolls_back_accepted_steps_and_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3.3 two-sided: valid step stays accepted; failed cad-kernel compile rolls back session + accepted_steps."""
    from app.ai.cad_native import runner_client
    from app.services import cad_kernel

    state: dict[str, Any] = {
        "steps": [],
        "undo_calls": [],
        "fail_compile": False,
    }

    async def fake_create() -> str:
        return "sess-r3-3"

    async def fake_exec(
        sid: str, code: str, *, step_name: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        state["steps"].append(step_name or "s")
        return {
            "ok": True,
            "objects": [{"name": "result", "volume_mm3": 10000.0}],
            "step_count": len(state["steps"]),
            "assembled_script": code,
            "result_measurements": {
                "volume_mm3": 10000.0,
                "bbox": {"x": 20.0, "y": 20.0, "z": 25.0},
                "solid_count": 1,
            },
        }

    async def fake_undo(sid: str, *, steps: int = 1) -> dict[str, Any]:
        state["undo_calls"].append((sid, steps))
        del state["steps"][-steps:]
        return {
            "ok": True,
            "undone": steps,
            "step_count": len(state["steps"]),
            "objects": [{"name": "result", "volume_mm3": 10000.0}],
        }

    async def fake_snapshot(sid: str, **kwargs: Any) -> tuple[Any, str]:
        return (
            SimpleNamespace(
                ok=True,
                brep_zlib_b64=base64.b64encode(b"fake-brep").decode("ascii"),
                brep_bytes=b"fake-brep",
                measurements={
                    "volume_mm3": 10000.0,
                    "bbox": {"x": 20.0, "y": 20.0, "z": 25.0},
                },
                part_meta={"name": "Part"},
                pmi_meta={},
                error="",
            ),
            "result = Part.makeBox(20, 20, 25)",
        )

    async def fake_compile(
        cand: Any, *, confirm_assumptions: bool = True, metadata: dict[str, Any]
    ) -> Any:
        if state["fail_compile"]:
            raise RuntimeError("cad-kernel rejected invalid B-Rep")
        return SimpleNamespace(
            report={
                "bounds_mm": {"x": 20.0, "y": 20.0, "z": 25.0},
                "volume_mm3": 10000.0,
                "solid_count": 1,
                "bodies": [{"name": "body"}],
                "cosmetic_threads": [],
            },
            step=b"STEP",
            stl=b"STL",
        )

    monkeypatch.setattr(runner_client, "create_freecad_session", fake_create)
    monkeypatch.setattr(runner_client, "exec_freecad_session", fake_exec)
    monkeypatch.setattr(runner_client, "undo_freecad_session", fake_undo)
    monkeypatch.setattr(runner_client, "snapshot_freecad_session", fake_snapshot)
    monkeypatch.setattr(cad_kernel, "compile_candidate", fake_compile)

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="r3-3-atomic")

    # Positive side: Step 1 builds & compiles cleanly -> stays in accepted_steps
    _, e1 = await reg.invoke(
        "build.exec",
        {"code": "result = Part.makeBox(20, 20, 25)", "engine": "cad_native", "step_name": "base"},
        ws,
    )
    assert e1.ok is True
    _, v1 = await reg.invoke("verify.envelope", {}, ws)
    assert v1.ok is True
    assert len(ws.accepted_steps) == 1
    assert ws.current_build_id == "b1"
    assert state["undo_calls"] == []

    # Negative side: Step 2 runs in session, then cad-kernel rejects B-Rep on verify -> atomic rollback!
    _, e2 = await reg.invoke(
        "build.exec",
        {"code": "result = result.cut(bad_tool)", "engine": "cad_native", "step_name": "bad_cut"},
        ws,
    )
    assert e2.ok is True
    assert len(ws.accepted_steps) == 2
    assert ws.current_build_id == "b2"

    state["fail_compile"] = True
    _, v2 = await reg.invoke("verify.envelope", {}, ws)
    assert v2.ok is False
    # Both ws.accepted_steps and the live FreeCAD session must be rolled back atomically to Step 1
    assert state["undo_calls"] == [("sess-r3-3", 1)]
    assert len(ws.accepted_steps) == 1
    assert ws.accepted_steps[0]["step_name"] == "base"
    assert len(state["steps"]) == 1
    assert ws.current_build_id == "b1"
    assert ws.get_build("b2") is not None and ws.get_build("b2").ok is False
