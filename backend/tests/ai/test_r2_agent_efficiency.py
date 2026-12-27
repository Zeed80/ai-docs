"""Two-sided tests for R2.1–R2.5 CAD agent efficiency and honesty invariants."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from app.ai.cad_agent.arbiter import evaluate_agent_outcome_async
from app.ai.cad_agent.loop import run_cad_agent_loop
from app.ai.cad_agent.tools import build_default_core_registry
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.schemas import AIRequest, AIResponse, AITask, ImagePart, ProposedToolCall, TextPart

REPO_ROOT = Path(__file__).resolve().parents[3]
PLATE_PNG = (
    REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "assets" / "png" / "synth_plate_0.png"
)
SHAFT_PNG = (
    REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "assets" / "png" / "synth_shaft_0.png"
)


def _make_blank_geometry_png(w: int = 800, h: int = 600) -> bytes:
    """Create a clean drawing with a single rectangle and zero numeric labels."""
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([150, 150, 650, 450], outline=(0, 0, 0), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_r2_1_turn0_start_packet_two_sided() -> None:
    """R2.1: Fresh 3D run gets turn-0 start packet + pinned overview; resumed run skips it."""
    png_bytes = PLATE_PNG.read_bytes() if PLATE_PNG.is_file() else _make_blank_geometry_png()

    # Positive side: fresh 3D run with Stage 1 labels
    ws = CadAgentWorkspace(
        generation_id="r2-1-fresh",
        mode="3d",
        prepared_png=png_bytes,
        label_registry=[
            {"id": "L1", "text": "100", "kind": "linear", "value": 100.0, "origin": "label"},
            {"id": "L2", "text": "50", "kind": "linear", "value": 50.0, "origin": "label"},
            {"id": "L3", "text": "Ø20", "kind": "diameter", "value": 20.0, "origin": "label"},
        ],
    )
    captured_reqs: list[AIRequest] = []

    class _CaptureRouter:
        async def run(self, req: AIRequest) -> AIResponse:
            captured_reqs.append(req)
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="mock-strata",
                provider="strata",
                proposed_tool_calls=[
                    ProposedToolCall(
                        id="c1",
                        name="refuse",
                        arguments={"code": "UNREADABLE", "reason": "test stop"},
                    )
                ],
            )

    await run_cad_agent_loop(ws, router=_CaptureRouter(), max_steps=3)

    assert ws.start_packet, "Turn-0 start packet must be populated on fresh 3D run"
    assert len(ws.start_packet.get("views") or []) >= 1
    assert ws.start_packet.get("label_registry_total") == 3
    if PLATE_PNG.is_file():
        assert (ws.start_packet.get("scale") or {}).get("px_per_mm") is not None
        assert float(ws.start_packet["scale"]["px_per_mm"]) > 0
        assert len(ws.start_packet.get("main_view_contours") or []) >= 1

    # Initial user message carries both JSON start packet and pinned overview ImagePart
    assert captured_reqs, "Router must be called"
    msg1 = captured_reqs[0].messages[1]
    assert isinstance(msg1.content, list)
    assert any(isinstance(p, TextPart) and "Стартовый пакет" in p.text for p in msg1.content)
    assert any(isinstance(p, ImagePart) and bool(p.b64) for p in msg1.content)

    # Serialization must keep start_packet JSON and NEVER leak PNG base64
    state = ws.to_state_dict()
    assert "start_packet" in state and state["start_packet"]
    assert "start_packet_overview_b64" not in state
    assert "iVBORw0KGgo" not in json.dumps(state)

    # Negative / resume side: resumed workspace with existing step_history skips turn-0 generation
    ws_resume = CadAgentWorkspace.from_state_dict(state, prepared_png=png_bytes)
    ws_resume.start_packet = {}
    ws_resume.step_history = [{"step": 1, "tool": "methods.read", "ok": True, "summary": "ok"}]
    ws_resume.terminal_action = None
    captured_resume: list[AIRequest] = []

    class _ResumeRouter:
        async def run(self, req: AIRequest) -> AIResponse:
            captured_resume.append(req)
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="mock-strata",
                provider="strata",
                proposed_tool_calls=[
                    ProposedToolCall(
                        id="c2",
                        name="refuse",
                        arguments={"code": "UNREADABLE", "reason": "resume stop"},
                    )
                ],
            )

    await run_cad_agent_loop(ws_resume, router=_ResumeRouter(), max_steps=5)
    assert ws_resume.start_packet == {}
    assert ws_resume.start_packet_overview_b64 is None
    assert isinstance(captured_resume[0].messages[1].content, str)
    assert "Продолжение прогона" in captured_resume[0].messages[1].content


@pytest.mark.asyncio
async def test_r2_2_auto_scale_and_clear_unresolved_reason_two_sided() -> None:
    """R2.2: measure.* auto-resolves scale in mm; unscaled sheet fails honestly (never 1.0)."""
    reg = build_default_core_registry()

    # Positive side: real synthetic plate with labels, NO prior measure.scale / views.set
    if PLATE_PNG.is_file():
        ws_ok = CadAgentWorkspace(
            generation_id="r2-2-ok",
            prepared_png=PLATE_PNG.read_bytes(),
            label_registry=[
                {"id": "L1", "text": "100", "kind": "linear", "value": 100.0, "origin": "label"},
                {"id": "L2", "text": "50", "kind": "linear", "value": 50.0, "origin": "label"},
                {"id": "L3", "text": "25", "kind": "linear", "value": 25.0, "origin": "label"},
                {"id": "L4", "text": "Ø20", "kind": "diameter", "value": 20.0, "origin": "label"},
            ],
        )
        _, d_env = await reg.invoke(
            "measure.distance",
            {"p1_px": [100, 100], "p2_px": [300, 100]},
            ws_ok,
        )
        assert d_env.ok is True
        assert d_env.data["px_per_mm"] is not None and d_env.data["px_per_mm"] > 0
        assert d_env.data["distance_mm"] is not None and d_env.data["distance_mm"] > 0
        assert "scale_unresolved" not in d_env.warnings

        vid = ws_ok.view_registry[0].view_id
        _, c_env = await reg.invoke("measure.contour", {"view_id": vid}, ws_ok)
        assert c_env.ok is True
        assert c_env.data["px_per_mm"] is not None and c_env.data["px_per_mm"] > 0
        assert c_env.data["contours"] and "width_mm" in c_env.data["contours"][0]

        _, n_env = await reg.invoke(
            "measure.nominals", {"view_id": vid, "axis": "horizontal"}, ws_ok
        )
        assert n_env.ok is True
        assert n_env.data["px_per_mm"] is not None and n_env.data["px_per_mm"] > 0

    # Negative side: blank geometry with ZERO numeric labels and NO stamp scale
    ws_unscaled = CadAgentWorkspace(
        generation_id="r2-2-unscaled",
        prepared_png=_make_blank_geometry_png(),
        label_registry=[],
        seed_passport={},
    )
    _, s_env = await reg.invoke("measure.scale", {}, ws_unscaled)
    assert s_env.ok is False
    assert "scale_unresolved" in s_env.warnings
    assert s_env.data.get("unresolved_reason")
    assert ws_unscaled.scale_unresolved_reason == s_env.data["unresolved_reason"]

    _, d_bad = await reg.invoke(
        "measure.distance",
        {"p1_px": [150, 150], "p2_px": [650, 150]},
        ws_unscaled,
    )
    assert d_bad.ok is True
    assert d_bad.data["px_per_mm"] is None
    assert d_bad.data["distance_mm"] is None
    assert "scale_unresolved" in d_bad.warnings
    assert d_bad.data.get("scale_unresolved_reason")

    vid_u = ws_unscaled.view_registry[0].view_id
    _, n_bad = await reg.invoke(
        "measure.nominals", {"view_id": vid_u, "axis": "horizontal"}, ws_unscaled
    )
    # D-R2b: measure.nominals MUST refuse rather than silently using px_per_mm=1.0
    assert n_bad.ok is False
    assert n_bad.data.get("px_per_mm") is None
    assert "scale_unresolved" in n_bad.warnings
    assert n_bad.data.get("scale_unresolved_reason")


@pytest.mark.asyncio
async def test_r2_3_sheet_zoom_cache_two_sided() -> None:
    """R2.3: First/distinct zoom attaches PNG; overlapping repeat returns cached ref without PNG."""
    reg = build_default_core_registry()
    ws = CadAgentWorkspace(
        generation_id="r2-3-zoom",
        prepared_png=_make_blank_geometry_png(1200, 900),
        label_registry=[
            {
                "id": "L1",
                "text": "Ø40",
                "kind": "diameter",
                "value": 40.0,
                "bbox_px": [220, 200, 280, 230],
            }
        ],
    )

    # First zoom -> cache miss, image attached
    _, z1 = await reg.invoke("sheet.zoom", {"bbox": [100, 100, 500, 400], "scale": 2.0}, ws)
    assert z1.ok is True
    assert z1.image_b64 is not None
    assert z1.data["cached"] is False
    assert z1.data["zoom_id"] == "zoom_1"
    assert len(ws.zoom_cache) == 1

    # Overlapping repeat (IoU >= 0.85, same rotate, same scale) -> cache hit, NO image_b64
    _, z2 = await reg.invoke("sheet.zoom", {"bbox": [105, 102, 498, 398], "scale": 2.0}, ws)
    assert z2.ok is True
    assert z2.image_b64 is None
    assert z2.image_ref == "zoom_1"
    assert z2.data["cached"] is True
    assert "zoom_cache_hit" in z2.warnings
    assert any(item["text"] == "Ø40" for item in z2.data["labels_in_bbox"])

    # Distinct region OR different rotation -> cache miss, new image attached
    _, z3 = await reg.invoke("sheet.zoom", {"bbox": [600, 100, 1050, 450], "scale": 2.0}, ws)
    assert z3.ok is True
    assert z3.image_b64 is not None
    assert z3.data["cached"] is False
    assert z3.data["zoom_id"] == "zoom_2"

    _, z4 = await reg.invoke(
        "sheet.zoom", {"bbox": [100, 100, 500, 400], "scale": 2.0, "rotate": 90}, ws
    )
    assert z4.ok is True
    assert z4.image_b64 is not None
    assert z4.data["cached"] is False
    assert z4.data["zoom_id"] == "zoom_3"

    # Persistence check: zoom_cache serializes cleanly without images
    state = ws.to_state_dict()
    assert len(state["zoom_cache"]) == 3
    assert "iVBORw0KGgo" not in json.dumps(state)


@pytest.mark.asyncio
async def test_r2_4_no_build_after_10_steps_warning_two_sided() -> None:
    """R2.4: Perception tool warns after 10 steps without build.*; quiet before 10 or after build."""
    reg = build_default_core_registry()
    ws = CadAgentWorkspace(
        generation_id="r2-4-warn",
        mode="3d",
        prepared_png=_make_blank_geometry_png(),
    )

    # Compliant side 1: step < 10 -> no warning
    ws.step_history = [
        {"step": i, "tool": "labels.list", "ok": True, "summary": "ok"} for i in range(1, 10)
    ]
    _, env_early = await reg.invoke("labels.list", {}, ws)
    assert env_early.ok is True
    assert "no_build_after_10_steps" not in env_early.warnings
    assert "build_overdue_warning" not in env_early.data

    # Violating side: 10 completed steps with zero build.* -> warning emitted
    ws.step_history.append({"step": 10, "tool": "methods.list", "ok": True, "summary": "ok"})
    _, env_late = await reg.invoke("labels.list", {}, ws)
    assert env_late.ok is True
    assert "no_build_after_10_steps" in env_late.warnings
    assert "build_overdue_warning" in env_late.data
    assert "ПРЕДУПРЕЖДЕНИЕ" in env_late.summary

    # Compliant side 2: once a build.* step exists -> warning clears
    ws.step_history.append({"step": 11, "tool": "build.exec", "ok": True, "summary": "built"})
    _, env_after = await reg.invoke("labels.list", {}, ws)
    assert env_after.ok is True
    assert "no_build_after_10_steps" not in env_after.warnings
    assert "no_rebuild_after_8_perception_steps" not in env_after.warnings
    assert "build_overdue_warning" not in env_after.data

    # D-R2f two-sided: >= 8 perception steps after last build.* triggers rebuild warning; new build resets it
    for idx in range(12, 20):
        ws.step_history.append({"step": idx, "tool": "sheet.zoom", "ok": True, "summary": "zoom"})
    _, env_spiral = await reg.invoke("labels.list", {}, ws)
    assert env_spiral.ok is True
    assert "no_rebuild_after_8_perception_steps" in env_spiral.warnings
    assert "rebuild_overdue_warning" in env_spiral.data

    ws.step_history.append({"step": 20, "tool": "build.exec", "ok": True, "summary": "rebuilt"})
    _, env_reset = await reg.invoke("labels.list", {}, ws)
    assert env_reset.ok is True
    assert "no_rebuild_after_8_perception_steps" not in env_reset.warnings


@pytest.mark.asyncio
async def test_r2_5_lazy_native_build_compile_and_token_reserve_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2.5: build.exec defers snapshot/compile until verify/finalize; bad B-Rep fails honestly."""
    from app.ai.cad_native import runner_client
    from app.services import cad_kernel

    counts = {"snapshot": 0, "compile": 0}
    fail_compile_flag = {"fail": False}

    async def fake_create() -> str:
        return "sess-lazy-1"

    async def fake_exec(
        sid: str, code: str, *, step_name: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "objects": [{"name": "result", "volume_mm3": 12000.0}],
            "step_count": 1,
            "assembled_script": code,
            "result_measurements": {
                "volume_mm3": 12000.0,
                "bbox": {"x": 40.0, "y": 30.0, "z": 10.0},
                "solid_count": 1,
                "cylinder_diameters_mm": [20.0],
                "inner_cylinder_diameters_mm": [10.0],
                "planar_levels_mm": {"z": [0.0, 10.0]},
                "faces_detail": [],
            },
        }

    async def fake_snapshot(sid: str, **kwargs: Any) -> tuple[Any, str]:
        counts["snapshot"] += 1
        return (
            SimpleNamespace(
                ok=True,
                brep_zlib_b64=base64.b64encode(b"fake-brep").decode("ascii"),
                brep_bytes=b"fake-brep",
                measurements={
                    "volume_mm3": 12000.0,
                    "bbox": {"x": 40.0, "y": 30.0, "z": 10.0},
                    "cylinder_diameters_mm": [20.0],
                    "inner_cylinder_diameters_mm": [10.0],
                },
                part_meta={"name": "Box"},
                pmi_meta={},
                error="",
            ),
            "result = Part.makeBox(40, 30, 10)",
        )

    async def fake_compile(
        cand: Any, *, confirm_assumptions: bool = True, metadata: dict[str, Any]
    ) -> Any:
        counts["compile"] += 1
        if fail_compile_flag["fail"]:
            raise RuntimeError("corrupted B-Rep topology")
        return SimpleNamespace(
            report={
                "bounds_mm": {"x": 40.0, "y": 30.0, "z": 10.0},
                "volume_mm3": 12000.0,
                "solid_count": 1,
                "bodies": [{"name": "body"}],
                "cosmetic_threads": [],
            },
            step=b"STEP",
            stl=b"STL",
        )

    monkeypatch.setattr(runner_client, "create_freecad_session", fake_create)
    monkeypatch.setattr(runner_client, "exec_freecad_session", fake_exec)
    monkeypatch.setattr(runner_client, "snapshot_freecad_session", fake_snapshot)
    monkeypatch.setattr(cad_kernel, "compile_candidate", fake_compile)

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="r2-5-lazy")

    # Positive side: 3 consecutive build.exec + build.inspect -> 0 snapshots, 0 compiles!
    for i in range(1, 4):
        _, e = await reg.invoke(
            "build.exec",
            {
                "code": f"result = Part.makeBox({40 + i}, 30, 10)",
                "engine": "cad_native",
                "step_name": f"s{i}",
            },
            ws,
        )
        assert e.ok is True
        assert e.data["compiled"] is False
        assert e.data["bounds_mm"] == [40.0, 30.0, 10.0]

    _, insp = await reg.invoke("build.inspect", {"query": "diameters"}, ws)
    assert insp.ok is True
    assert 20.0 in insp.data["diameters_mm"]
    assert counts["snapshot"] == 0
    assert counts["compile"] == 0

    # Calling verify.envelope triggers snapshot + compile ONCE, cached on second call
    _, v1 = await reg.invoke("verify.envelope", {}, ws)
    assert v1.ok is True
    assert counts["snapshot"] == 1
    assert counts["compile"] == 1

    _, v2 = await reg.invoke("verify.envelope", {}, ws)
    assert v2.ok is True
    assert counts["snapshot"] == 1
    assert counts["compile"] == 1

    # Negative / corrupted side: uncompilable lazy build MUST NOT pass arbiter
    ws_bad = CadAgentWorkspace(generation_id="r2-5-bad-brep")
    _, e_bad = await reg.invoke(
        "build.exec",
        {"code": "result = Part.makeBox(40, 30, 10)", "engine": "cad_native"},
        ws_bad,
    )
    assert e_bad.ok is True
    fail_compile_flag["fail"] = True
    verdict = await evaluate_agent_outcome_async(ws_bad, requested_build_id="b1")
    assert verdict.build_status != "built_verified"
    assert ws_bad.get_build("b1").ok is False

    # Token budget check: thinking=True reserves >= 8192 output tokens after reasoning_budget_tokens
    seen_reqs: list[AIRequest] = []

    class _TokenRouter:
        async def run(self, req: AIRequest) -> AIResponse:
            seen_reqs.append(req)
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="mock-strata",
                provider="strata",
                proposed_tool_calls=[
                    ProposedToolCall(
                        id="t1",
                        name="refuse",
                        arguments={"code": "SCHEME", "reason": "token check"},
                    )
                ],
            )

    ws_tok = CadAgentWorkspace(generation_id="r2-5-tok")
    await run_cad_agent_loop(ws_tok, router=_TokenRouter(), thinking=True, max_steps=2)
    req0 = seen_reqs[0]
    assert req0.max_output_tokens is not None and req0.max_output_tokens >= 12288
    rb = int((req0.inference_params or {}).get("reasoning_budget_tokens") or 0)
    assert rb >= 2048
    assert (req0.max_output_tokens - rb) >= 8192
