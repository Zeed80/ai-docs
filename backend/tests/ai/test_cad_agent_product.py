"""Unit tests for P6.1 & P6.2 product integration of cad_agent in cad_trace and API."""

from __future__ import annotations

import base64
import io
import json
import zlib
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from app.ai.schemas import AIResponse, AITask, ProposedToolCall
from app.api.image_generation import Build3dFromIrRequest
from app.tasks.cad_trace import _run_cad_agent_method


def _dummy_png_bytes() -> bytes:
    im = Image.new("RGB", (120, 80), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_p6_1_run_cad_agent_method_cad_native_strips_brep_zlib_and_records_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import storage
    from app.ai.cad_native import runner_client
    from app.services import cad_kernel

    uploaded: dict[str, bytes] = {}
    recorded: list[tuple[str, str, str, dict[str, Any]]] = []

    def fake_upload(data: bytes, path: str, content_type: str) -> None:
        uploaded[path] = data

    async def fake_record(
        stage: str, status: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        recorded.append((stage, status, message, dict(details or {})))

    raw_brep = b"FAKE_OPENCASCADE_BREP_BYTES_12345"
    brep_b64 = base64.b64encode(zlib.compress(raw_brep)).decode("ascii")

    async def fake_create() -> str:
        return "sess-p6"

    async def fake_exec(sid: str, code: str, *, step_name: str | None = None, **kw: Any) -> dict:
        return {
            "ok": True,
            "step_index": 1,
            "objects": [{"name": "result", "type": "Solid", "volume_mm3": 12000.0}],
            "result_measurements": {
                "volume_mm3": 12000.0,
                "bbox": {"x": 40.0, "y": 30.0, "z": 10.0},
            },
            "brep_zlib_b64": brep_b64,
            "assembled_script": f'# STEP("{step_name or "s1"}")\n{code}',
        }

    async def fake_snapshot(sid: str, **kw: Any) -> tuple[Any, str]:
        return (
            SimpleNamespace(
                ok=True,
                brep_zlib_b64=brep_b64,
                brep_bytes=raw_brep,
                brep_sha256="deadbeef",
                measurements={
                    "volume_mm3": 12000.0,
                    "bbox": {"x": 40.0, "y": 30.0, "z": 10.0},
                },
                part_meta={"name": "Пластина"},
                pmi_meta={},
                error="",
            ),
            '# STEP("base")\nresult = Part.makeBox(40, 30, 10)',
        )

    async def fake_delete(sid: str) -> None:
        return None

    async def fake_compile(
        cand: Any, *, confirm_assumptions: bool = True, metadata: dict[str, Any]
    ) -> Any:
        assert isinstance(metadata, dict)
        return SimpleNamespace(
            report={
                "bounds_mm": {"x": 40.0, "y": 30.0, "z": 10.0},
                "volume_mm3": 12000.0,
                "solid_count": 1,
                "bodies": [{"name": "body"}],
                "cosmetic_threads": [],
            },
            step=b"ISO-10303-21;STEP",
            stl=b"solid p\nendsolid p\n",
            iges=None,
            topology={"faces": 6},
        )

    monkeypatch.setattr(storage, "upload_file", fake_upload)
    monkeypatch.setattr(runner_client, "create_freecad_session", fake_create)
    monkeypatch.setattr(runner_client, "exec_freecad_session", fake_exec)
    monkeypatch.setattr(runner_client, "snapshot_freecad_session", fake_snapshot)
    monkeypatch.setattr(runner_client, "delete_freecad_session", fake_delete)
    monkeypatch.setattr(cad_kernel, "compile_candidate", fake_compile)

    scripted = [
        AIResponse(
            task=AITask.CAD_SPEC_READ,
            provider="strata",
            model="mock",
            text="",
            proposed_tool_calls=[
                ProposedToolCall(
                    id="c1",
                    name="build_exec",
                    arguments={
                        "engine": "cad_native",
                        "step_name": "base",
                        "code": "result = Part.makeBox(40, 30, 10)",
                    },
                )
            ],
        ),
        AIResponse(
            task=AITask.CAD_SPEC_READ,
            provider="strata",
            model="mock",
            text="",
            proposed_tool_calls=[
                ProposedToolCall(
                    id="c2",
                    name="finalize",
                    arguments={"build_id": "b1", "summary": "Пластина 40x30x10 готова"},
                )
            ],
        ),
    ]

    class _Router:
        async def run(self, _req: Any) -> AIResponse:
            return scripted.pop(0)

    out = await _run_cad_agent_method(
        _dummy_png_bytes(),
        "gen-p6-native",
        "owner-1",
        fake_record,
        digitization_type="electrical_scheme",  # P6.2: hint only, must NOT short-circuit!
        router_override=_Router(),
    )

    assert out["solid_3d"]["built"] is True
    assert out["solid_3d"]["method"] == "cad_agent"
    assert out["solid_3d"]["engine"] == "cad_native"
    assert "brep" in out["solid_3d"]["paths"]
    assert "step" in out["solid_3d"]["paths"]
    assert "stl" in out["solid_3d"]["paths"]
    # Invariant: brep_zlib_b64 must NEVER leak into persisted feature_tree or cad_agent_state
    assert "brep_zlib_b64" not in json.dumps(out["solid_3d"]["feature_tree"])
    assert "brep_zlib_b64" not in json.dumps(out["cad_agent_state"])
    assert out["views_reading"]["method"] == "cad_agent"
    assert len(out["cad_agent_trace"]) == 2
    assert out["cad_agent_verdict"] is not None
    # Verify _model_output recorded for cad_model_outputs panel
    assert any("_model_output" in det for _st, _s, _m, det in recorded)


def test_p6_2_build_3d_from_ir_accepts_cad_agent() -> None:
    req = Build3dFromIrRequest(method="cad_agent", digitization_type="arbitrary_mechanical_part")
    assert req.method == "cad_agent"
    assert req.digitization_type == "arbitrary_mechanical_part"


class _FakeGen:
    def __init__(self, *, vectorize_method: str = "cad_agent") -> None:
        self.owner_sub = "owner-1"
        self.source_image_paths = ["image-gen-src/owner-1/sheet.png"]
        self.params = {"vectorize_method": vectorize_method}
        self.status: Any = "queued"
        self.celery_task_id: str | None = None
        self.error: str | None = None


def _make_fake_session_factory(gen: _FakeGen):
    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _model: Any, _key: Any) -> _FakeGen:
            return gen

        async def commit(self) -> None:
            return None

    return lambda: _Session()


@pytest.mark.asyncio
async def test_run_cad_agent_task_forwards_cad_agent_2d_to_shared_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid
    from unittest.mock import AsyncMock, MagicMock

    from app.ai.cad_agent import cancel as cancel_mod
    from app.ai.cad_agent import loop as loop_mod
    from app.tasks import cad_trace

    gen_id = str(uuid.uuid4())
    fake_gen = _FakeGen(vectorize_method="cad_agent_2d")

    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_gen),
    )

    cleared: list[str] = []
    released_claims: list[tuple[str, str]] = []
    released_gpu: list[str] = []

    monkeypatch.setattr(cancel_mod, "acquire_cad_agent_claim", lambda gid: "claim-1")
    monkeypatch.setattr(cancel_mod, "is_cad_agent_cancelled", lambda gid: False)
    monkeypatch.setattr(cancel_mod, "acquire_cad_agent_gpu_lock", lambda: "gpu-1")
    monkeypatch.setattr(cancel_mod, "clear_cad_agent_cancel", lambda gid: cleared.append(gid))
    monkeypatch.setattr(
        cancel_mod,
        "release_cad_agent_claim",
        lambda gid, tok: released_claims.append((gid, tok)),
    )
    monkeypatch.setattr(
        cancel_mod,
        "release_cad_agent_gpu_lock",
        lambda tok: released_gpu.append(tok),
    )

    mock_run = AsyncMock(return_value={"ok": True, "cad_agent_2d": True})
    mock_loop = MagicMock(side_effect=AssertionError("run_cad_agent_loop must not be called"))
    monkeypatch.setattr(cad_trace, "_run", mock_run)
    monkeypatch.setattr(loop_mod, "run_cad_agent_loop", mock_loop)

    out = await cad_trace._run_cad_agent_task(gen_id, "celery-task-2d")

    assert out == {"ok": True, "cad_agent_2d": True}
    mock_run.assert_awaited_once_with(gen_id, "celery-task-2d")
    mock_loop.assert_not_called()
    assert cleared == [gen_id]
    assert released_gpu == ["gpu-1"]
    assert released_claims == [(gen_id, "claim-1")]


@pytest.mark.asyncio
async def test_run_cad_agent_task_cancel_during_gpu_wait_stops_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import uuid
    from unittest.mock import AsyncMock, MagicMock

    from app.ai.cad_agent import cancel as cancel_mod
    from app.ai.cad_agent import loop as loop_mod
    from app.db.models import ImageGenStatus
    from app.tasks import cad_trace

    gen_id = str(uuid.uuid4())
    fake_gen = _FakeGen(vectorize_method="cad_agent")

    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_gen),
    )

    cancel_checks = iter([False, True])
    cleared: list[str] = []
    refreshed: list[tuple[str, str]] = []
    released_claims: list[tuple[str, str]] = []
    released_gpu: list[str] = []

    monkeypatch.setattr(cancel_mod, "acquire_cad_agent_claim", lambda gid: "claim-2")
    monkeypatch.setattr(cancel_mod, "is_cad_agent_cancelled", lambda gid: next(cancel_checks))
    monkeypatch.setattr(cancel_mod, "acquire_cad_agent_gpu_lock", lambda: None)
    monkeypatch.setattr(
        cancel_mod,
        "refresh_cad_agent_claim",
        lambda gid, tok: refreshed.append((gid, tok)),
    )
    monkeypatch.setattr(cancel_mod, "clear_cad_agent_cancel", lambda gid: cleared.append(gid))
    monkeypatch.setattr(
        cancel_mod,
        "release_cad_agent_claim",
        lambda gid, tok: released_claims.append((gid, tok)),
    )
    monkeypatch.setattr(
        cancel_mod,
        "release_cad_agent_gpu_lock",
        lambda tok: released_gpu.append(tok),
    )

    async def _noop_sleep(_secs: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    from app.services import studio_queue

    cancelled_jobs: list[str] = []

    async def _fake_job_for_generation(_db, _gen_uuid):
        return "job-1"

    async def _fake_mark_job_cancelled(_db, job, *, error=None):
        cancelled_jobs.append(job)

    monkeypatch.setattr(studio_queue, "job_for_generation", _fake_job_for_generation)
    monkeypatch.setattr(studio_queue, "mark_job_cancelled", _fake_mark_job_cancelled)

    mock_run = AsyncMock(side_effect=AssertionError("_run must not be called"))
    mock_loop = MagicMock(side_effect=AssertionError("run_cad_agent_loop must not be called"))
    monkeypatch.setattr(cad_trace, "_run", mock_run)
    monkeypatch.setattr(loop_mod, "run_cad_agent_loop", mock_loop)

    out = await cad_trace._run_cad_agent_task(gen_id, "celery-task-cancel")

    assert out == {"ok": False, "cancelled": True, "reason": "cancelled_before_start"}
    assert fake_gen.status == ImageGenStatus.cancelled
    assert fake_gen.error == "Агентная оцифровка отменена оператором до старта"
    assert refreshed == [(gen_id, "claim-2")]
    assert cleared == [gen_id]
    assert released_gpu == []
    assert released_claims == [(gen_id, "claim-2")]
    assert cancelled_jobs == ["job-1"]
    mock_run.assert_not_called()
    mock_loop.assert_not_called()
