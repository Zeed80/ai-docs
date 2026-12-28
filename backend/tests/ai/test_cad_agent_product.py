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


def test_r0_drawing_vectorize_bridge_routes_agent_methods_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-R0e two-sided test: cad_agent/cad_agent_2d route to run_cad_agent; others to run_cad_trace."""
    from types import SimpleNamespace

    from app.config import settings
    from app.services import drawing_vectorize_bridge as bridge
    from app.tasks import cad_trace
    from app.tasks.celery_app import celery_app

    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setitem(celery_app.conf, "task_always_eager", False)

    agent_calls: list[list[str]] = []
    trace_calls: list[list[str]] = []

    monkeypatch.setattr(
        cad_trace.run_cad_agent,
        "apply_async",
        lambda args, queue="celery": (
            agent_calls.append(list(args)) or SimpleNamespace(id="agent-tid")
        ),
    )
    monkeypatch.setattr(
        cad_trace.run_cad_trace,
        "apply_async",
        lambda args, queue="celery": (
            trace_calls.append(list(args)) or SimpleNamespace(id="trace-tid")
        ),
    )

    assert bridge._enqueue_cad_trace_task("g-agent-3d", vectorize_method="cad_agent") == "agent-tid"
    assert (
        bridge._enqueue_cad_trace_task("g-agent-2d", vectorize_method="cad_agent_2d") == "agent-tid"
    )
    assert bridge._enqueue_cad_trace_task("g-auto", vectorize_method="auto") == "agent-tid"
    assert bridge._enqueue_cad_trace_task("g-api", vectorize_method="cad_api") == "trace-tid"
    assert bridge._enqueue_cad_trace_task("g-flat", vectorize_method="flat_svg") == "trace-tid"

    assert agent_calls == [["g-agent-3d"], ["g-agent-2d"], ["g-auto"]]
    assert trace_calls == [["g-api"], ["g-flat"]]


@pytest.mark.asyncio
async def test_r0_cad_agent_2d_checkpoint_preserves_dict_trace_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-R0b two-sided test: _checkpoint_2d appends trace dicts (never list(dict) string keys)."""
    import io
    import uuid
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from PIL import Image

    from app.ai.cad_agent import cancel as cancel_mod
    from app.ai.cad_agent import pipeline as agent_pipe
    from app.ai.cad_ir.schema import CadIR
    from app.ai.schemas import AIRequest, AIResponse, AITask, ProposedToolCall, ProviderKind
    from app.db.models import ImageGenStatus
    from app.services import cad_ir_store, studio_queue
    from app.tasks import cad_trace

    buf = io.BytesIO()
    Image.new("RGB", (128, 96), (255, 255, 255)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    gen_uuid = uuid.uuid4()
    gen_id = str(gen_uuid)
    fake_gen = SimpleNamespace(
        id=gen_uuid,
        owner_sub="tester",
        operation="vectorize",
        status=ImageGenStatus.queued,
        prompt="test_2d.png",
        error=None,
        celery_task_id=None,
        source_image_paths=["image-gen/tester/test_2d.png"],
        source_document_id=None,
        params={
            "vectorize_method": "cad_agent_2d",
            "requested_vectorize_method": "cad_agent_2d",
            "digitization_type": "auto",
            "auto_upscale": False,
        },
    )

    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_gen),
    )
    monkeypatch.setattr("app.storage.download_file", lambda _p: png_bytes)
    monkeypatch.setattr("app.storage.upload_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(cancel_mod, "is_cad_agent_cancelled", lambda _gid: False)
    monkeypatch.setattr(cancel_mod, "clear_cad_agent_cancel", lambda _gid: None)

    @asynccontextmanager
    async def _noop_precision(*_a: Any, **_kw: Any):
        yield

    monkeypatch.setattr("app.ai.gpu_auto_switch.precision_task_session", _noop_precision)
    monkeypatch.setattr(
        "app.ai.cad_flat.run_flat_svg_pipeline",
        lambda *_a, **_kw: SimpleNamespace(
            raw_svg_bytes=b'<svg xmlns="http://www.w3.org/2000/svg" width="128" height="96">'
            b'<line x1="10" y1="10" x2="100" y2="10" stroke="black"/></svg>'
        ),
    )

    saved_revisions: list[CadIR] = []

    async def _fake_save_revision(_db: Any, _gen: Any, ir: CadIR, **_kw: Any) -> Any:
        saved_revisions.append(ir)
        return SimpleNamespace(revision=0)

    monkeypatch.setattr(cad_ir_store, "save_revision", _fake_save_revision)

    async def _fake_job_for_gen(_db: Any, _gid: Any) -> Any:
        return None

    async def _fake_mark_running(_db: Any, _job: Any, **_kw: Any) -> None:
        return None

    async def _fake_mark_done(_db: Any, _job: Any) -> None:
        return None

    monkeypatch.setattr(studio_queue, "job_for_generation", _fake_job_for_gen)
    monkeypatch.setattr(studio_queue, "mark_job_running", _fake_mark_running)
    monkeypatch.setattr(studio_queue, "mark_job_done", _fake_mark_done)

    # Scripted 2-step 2D agent: methods_list -> finalize
    step_responses = iter(
        [
            AIResponse(
                task=AITask.CAD_SPEC_READ,
                provider=ProviderKind.STRATA,
                model="strata_nemochonk",
                text=None,
                proposed_tool_calls=[ProposedToolCall(id="c1", name="methods_list", arguments={})],
            ),
            AIResponse(
                task=AITask.CAD_SPEC_READ,
                provider=ProviderKind.STRATA,
                model="strata_nemochonk",
                text=None,
                proposed_tool_calls=[
                    ProposedToolCall(id="c2", name="finalize", arguments={"summary": "ok"})
                ],
            ),
        ]
    )

    class _Fake2DRouter:
        async def run(self, _req: AIRequest) -> AIResponse:
            return next(step_responses)

    monkeypatch.setattr("app.ai.router.ai_router", _Fake2DRouter())

    # Capture intermediate checkpoints written to fake_gen.params["cad_agent_trace"]
    ckpt_snapshots: list[list[Any]] = []
    orig_pipeline = agent_pipe.run_cad_agent_2d_pipeline

    async def _spy_pipeline(*args: Any, **kwargs: Any) -> Any:
        orig_ckpt = kwargs.get("on_checkpoint")

        async def _wrapped_ckpt(ws_obj: Any, entry: dict[str, Any]) -> None:
            assert orig_ckpt is not None
            await orig_ckpt(ws_obj, entry)
            ckpt_snapshots.append(list((fake_gen.params or {}).get("cad_agent_trace") or []))

        kwargs["on_checkpoint"] = _wrapped_ckpt
        return await orig_pipeline(*args, **kwargs)

    monkeypatch.setattr(agent_pipe, "run_cad_agent_2d_pipeline", _spy_pipeline)
    # Bypass heavy VLM blueprint/text/Stage 1 reading in unit test
    monkeypatch.setattr(
        "app.ai.cad_flat.engineer_constructor.read_sheet_blueprint",
        AsyncMock(side_effect=RuntimeError("offline")),
    )
    monkeypatch.setattr(
        "app.ai.cad_flat.engineer_constructor.recover_missed_zones_and_labels",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.ai.cad_api_constructor.pipeline.read_drawing_sheet",
        AsyncMock(side_effect=RuntimeError("offline")),
    )

    res = await cad_trace._run(gen_id, task_id="tid-2d-ckpt")

    assert res.get("cad_agent_2d") is True
    assert fake_gen.status == ImageGenStatus.done
    assert len(saved_revisions) == 1
    assert isinstance(saved_revisions[0], CadIR)
    assert len(ckpt_snapshots) == 2
    assert len(ckpt_snapshots[0]) == 1
    assert len(ckpt_snapshots[1]) == 2
    # Every checkpointed trace entry must be a step dict (never string keys from list(dict))
    for snap in ckpt_snapshots:
        assert all(isinstance(item, dict) and "step" in item and "tool" in item for item in snap)


def _make_vector_pdf_bytes() -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=842, height=595)
    shape = page.new_shape()
    shape.draw_rect(fitz.Rect(56, 14, 828, 581))
    shape.draw_rect(fitz.Rect(304, 425, 828, 581))
    for i in range(18):
        x0 = 120 + i * 20
        shape.draw_line(fitz.Point(x0, 180), fitz.Point(x0, 320))
    for j in range(12):
        y0 = 180 + j * 12
        shape.draw_line(fitz.Point(120, y0), fitz.Point(480, y0))
    shape.draw_circle(fitz.Point(620, 250), 65)
    shape.finish(color=(0, 0, 0), width=1.0)
    shape.commit()
    page.insert_text((520, 460), "АБВГ.711141.002", fontsize=12)
    page.insert_text((260, 165), "Ø40h6", fontsize=10)
    out = doc.tobytes()
    doc.close()
    return out


def _make_scanned_pdf_bytes() -> bytes:
    import io

    import fitz
    from PIL import Image

    doc = fitz.open()
    page = doc.new_page(width=842, height=595)
    buf = io.BytesIO()
    Image.new("RGB", (1200, 850), color=(250, 250, 250)).save(buf, format="PNG")
    page.insert_image(page.rect, stream=buf.getvalue())
    out = doc.tobytes()
    doc.close()
    return out


@pytest.mark.asyncio
async def test_r6_0_1_auto_vector_pdf_and_scheme_bypass_gpu_lock_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6.0.1 two-sided: vector PDF & schematic in auto skip GPU lock; scanned PDF & detail wait."""
    import asyncio
    import uuid
    from unittest.mock import AsyncMock

    from app.ai.cad_agent import cancel as cancel_mod
    from app.tasks import cad_trace

    vec_pdf = _make_vector_pdf_bytes()
    scanned_pdf = _make_scanned_pdf_bytes()

    # Side 1A: vector PDF in auto MUST NOT acquire agent GPU lock
    gen_vec_id = str(uuid.uuid4())
    fake_vec = _FakeGen(vectorize_method="auto")
    fake_vec.source_image_paths = ["image-gen-src/owner-1/part.pdf"]
    fake_vec.params = {"vectorize_method": "auto", "source_filename": "part.pdf"}

    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_vec),
    )
    monkeypatch.setattr("app.storage.download_file", lambda _path: vec_pdf)
    monkeypatch.setattr(cancel_mod, "acquire_cad_agent_claim", lambda _gid: "claim-vec")
    monkeypatch.setattr(cancel_mod, "is_cad_agent_cancelled", lambda _gid: False)
    monkeypatch.setattr(
        cancel_mod,
        "acquire_cad_agent_gpu_lock",
        lambda: (_ for _ in ()).throw(AssertionError("must not acquire GPU lock for vector PDF")),
    )
    monkeypatch.setattr(cancel_mod, "clear_cad_agent_cancel", lambda _gid: None)
    monkeypatch.setattr(cancel_mod, "release_cad_agent_claim", lambda _gid, _tok: None)
    monkeypatch.setattr(cancel_mod, "release_cad_agent_gpu_lock", lambda _tok: None)

    mock_run = AsyncMock(return_value={"pdf_vector": True})
    monkeypatch.setattr(cad_trace, "_run", mock_run)

    out_vec = await cad_trace._run_cad_agent_task(gen_vec_id, "tid-vec")
    assert out_vec == {"pdf_vector": True}
    mock_run.assert_awaited_once_with(gen_vec_id, "tid-vec")

    # Side 1B: schematic digitization_type in auto MUST NOT acquire agent GPU lock
    gen_sch_id = str(uuid.uuid4())
    fake_sch = _FakeGen(vectorize_method="auto")
    fake_sch.params = {"vectorize_method": "auto", "digitization_type": "pid_scheme"}
    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_sch),
    )
    mock_run_sch = AsyncMock(return_value={"flat_svg": True})
    monkeypatch.setattr(cad_trace, "_run", mock_run_sch)

    out_sch = await cad_trace._run_cad_agent_task(gen_sch_id, "tid-sch")
    assert out_sch == {"flat_svg": True}
    mock_run_sch.assert_awaited_once_with(gen_sch_id, "tid-sch")

    # Side 2: scanned PDF and raster mechanical detail in auto MUST wait for GPU lock
    needs_scan, _ = cad_trace._requires_cad_agent_gpu_lock(
        "auto",
        {"source_filename": "scan.pdf"},
        "image-gen-src/owner-1/scan.pdf",
        download_fn=lambda _p: scanned_pdf,
    )
    assert needs_scan is True

    needs_detail, _ = cad_trace._requires_cad_agent_gpu_lock(
        "auto",
        {"digitization_type": "rotation_body", "source_filename": "shaft.png"},
        "image-gen-src/owner-1/shaft.png",
        download_fn=lambda _p: (_ for _ in ()).throw(AssertionError("raster should not download")),
    )
    assert needs_detail is True

    # Confirm scanned PDF actually hits acquire_cad_agent_gpu_lock and respects cancellation
    gen_scan_id = str(uuid.uuid4())
    fake_scan = _FakeGen(vectorize_method="auto")
    fake_scan.source_image_paths = ["image-gen-src/owner-1/scan.pdf"]
    fake_scan.params = {"vectorize_method": "auto", "source_filename": "scan.pdf"}
    gpu_attempts: list[int] = []
    cancel_iter = iter([False, True])

    monkeypatch.setattr(
        "app.db.session._get_session_factory",
        lambda: _make_fake_session_factory(fake_scan),
    )
    monkeypatch.setattr("app.storage.download_file", lambda _path: scanned_pdf)
    monkeypatch.setattr(cancel_mod, "is_cad_agent_cancelled", lambda _gid: next(cancel_iter))
    monkeypatch.setattr(
        cancel_mod,
        "acquire_cad_agent_gpu_lock",
        lambda: gpu_attempts.append(1) or None,
    )
    monkeypatch.setattr(cancel_mod, "refresh_cad_agent_claim", lambda _gid, _tok: None)

    async def _noop_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)
    from app.services import studio_queue

    monkeypatch.setattr(studio_queue, "job_for_generation", AsyncMock(return_value="job-scan"))
    monkeypatch.setattr(studio_queue, "mark_job_cancelled", AsyncMock(return_value=None))

    out_scan = await cad_trace._run_cad_agent_task(gen_scan_id, "tid-scan")
    assert out_scan == {"ok": False, "cancelled": True, "reason": "cancelled_before_start"}
    assert len(gpu_attempts) == 1


def test_r6_0_1_bridge_routes_non_agent_digitization_types_to_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6.0.1 bridge: explicit schematic/assembly/construction types go straight to run_cad_trace."""
    from types import SimpleNamespace

    from app.config import settings
    from app.services import drawing_vectorize_bridge as bridge
    from app.tasks import cad_trace
    from app.tasks.celery_app import celery_app

    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setitem(celery_app.conf, "task_always_eager", False)

    agent_calls: list[list[str]] = []
    trace_calls: list[list[str]] = []
    monkeypatch.setattr(
        cad_trace.run_cad_agent,
        "apply_async",
        lambda args, queue="celery": (
            agent_calls.append(list(args)) or SimpleNamespace(id="agent-tid")
        ),
    )
    monkeypatch.setattr(
        cad_trace.run_cad_trace,
        "apply_async",
        lambda args, queue="celery": (
            trace_calls.append(list(args)) or SimpleNamespace(id="trace-tid")
        ),
    )

    assert (
        bridge._enqueue_cad_trace_task(
            "g-pid", vectorize_method="auto", digitization_type="pid_scheme"
        )
        == "trace-tid"
    )
    assert (
        bridge._enqueue_cad_trace_task(
            "g-asm", vectorize_method="cad_agent", digitization_type="mechanical_assembly"
        )
        == "trace-tid"
    )
    assert (
        bridge._enqueue_cad_trace_task(
            "g-rot", vectorize_method="auto", digitization_type="rotation_body"
        )
        == "agent-tid"
    )
    assert trace_calls == [["g-pid"], ["g-asm"]]
    assert agent_calls == [["g-rot"]]


def test_r6_0_2_vector_context_and_detected_regions_seed_workspace_two_sided() -> None:
    """R6.0.2 two-sided: DXF vector context seeds views/labels/scale/notes; raster preserves detected_regions."""
    from pathlib import Path
    from types import SimpleNamespace

    from app.ai.cad_agent.pipeline import seed_workspace_from_reading
    from app.ai.cad_agent.prompts import build_cad_agent_initial_user_message
    from app.ai.cad_agent.workspace import CadAgentWorkspace
    from app.ai.cad_api_constructor.vector_context import reading_from_cad_ir
    from app.ai.cad_ir.adapters.from_dxf import dxf_to_ir

    dxf_path = (
        Path(__file__).resolve().parents[3]
        / "cad-dataset-out"
        / "digitization-bench"
        / "assets"
        / "dxf"
        / "synth_flange_2.dxf"
    )
    ir = dxf_to_ir(dxf_path.read_bytes())
    reading = reading_from_cad_ir(ir)

    # Side 1: lossless DXF vector reading seeds views, coordinate-bound labels, scale, and notes
    ws_vec = CadAgentWorkspace(generation_id="vec-flange", mode="3d")
    seed_workspace_from_reading(ws_vec, reading)
    assert ws_vec.is_vector_source is True
    assert ws_vec.sheet_px_per_mm is not None and ws_vec.sheet_px_per_mm > 0
    assert len(ws_vec.view_registry) >= 1
    assert len(ws_vec.label_registry) >= 1
    assert all(
        isinstance(item.get("bbox_px"), list) and len(item["bbox_px"]) == 4
        for item in ws_vec.label_registry
    )
    assert "ТОЧНЫЕ ВЕКТОРНЫЕ ДАННЫЕ" in ws_vec.vector_context_notes
    init_msg = build_cad_agent_initial_user_message(ws_vec)
    assert "Точные векторные данные исходного чертежа" in init_msg
    # Round-trip serialization preserves vector_context_notes
    restored = CadAgentWorkspace.from_state_dict(ws_vec.to_state_dict())
    assert restored.vector_context_notes == ws_vec.vector_context_notes
    assert restored.is_vector_source is True

    # Side 2: raster Stage-1 reading (no vector_mm_per_px) preserves detected_regions without vector flag
    raster_reading = SimpleNamespace(
        detected_regions=[
            {"id": "v1", "bbox_px": [10, 20, 400, 300], "role": "front", "has_hatch": True}
        ],
        extracted_labels=["Ø80"],
        label_registry=[],
        merged_notes="OCR notes",
        vector_mm_per_px=None,
    )
    ws_ras = CadAgentWorkspace(generation_id="ras-part", mode="3d")
    seed_workspace_from_reading(ws_ras, raster_reading)
    assert ws_ras.is_vector_source is False
    assert ws_ras.vector_context_notes == ""
    assert len(ws_ras.view_registry) == 1
    assert ws_ras.view_registry[0].view_id == "v1"
    assert ws_ras.view_registry[0].has_hatch is True

    # Two-sided DPI stamp scale adjustment for scaled vector PDFs (1:2 vs 1:1 / manual)
    ir_pdf_half = ir.model_copy(
        update={
            "scale": 25.4 / 300.0,
            "scale_source": "dpi",
            "sheet": ir.sheet.model_copy(
                update={"title_block": {**(ir.sheet.title_block or {}), "scale": "1:2"}}
            ),
        }
    )
    reading_half = reading_from_cad_ir(ir_pdf_half)
    assert reading_half.vector_mm_per_px is not None
    assert abs(reading_half.vector_mm_per_px - 2.0 * (25.4 / 300.0)) < 1e-6
    ws_half = CadAgentWorkspace(generation_id="vec-half", mode="3d")
    seed_workspace_from_reading(ws_half, reading_half)
    assert ws_half.sheet_px_per_mm is not None
    assert abs(ws_half.sheet_px_per_mm - (300.0 / 25.4) * 0.5) < 1e-3

    ir_pdf_one = ir_pdf_half.model_copy(
        update={
            "sheet": ir.sheet.model_copy(
                update={"title_block": {**(ir.sheet.title_block or {}), "scale": "1:1"}}
            )
        }
    )
    reading_one = reading_from_cad_ir(ir_pdf_one)
    assert reading_one.vector_mm_per_px is not None
    assert abs(reading_one.vector_mm_per_px - (25.4 / 300.0)) < 1e-6
