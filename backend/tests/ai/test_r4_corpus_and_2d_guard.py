"""Two-sided contract tests for R4.1 (real holdout truth), R4.2 (vector guard), and R4.3 (2D caps & warnings)."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.cad_agent.arbiter import evaluate_2d_arbiter
from app.ai.cad_agent.pipeline import run_cad_agent_2d_pipeline
from app.ai.cad_agent.tools import build_default_2d_registry
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.cad_bench import BenchManifest, validate_manifest_contract, validate_r4_holdout_contract
from app.ai.cad_flat.raster_guard import apply_raster_guard
from app.ai.cad_ir.adapters.from_dxf import dxf_to_ir
from app.ai.cad_ir.png_render import render_ir_to_png
from app.ai.cad_ir.resize import ensure_min_long_side, fit_ir_to_long_side
from app.ai.cad_ir.schema import Arc, Circle, Polyline, Segment
from app.ai.cad_ir.svg_render import render_ir_to_svg

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"
DXF_SHAFT_PATH = REPO_ROOT / "example-drawings" / "threaded_shaft.dxf"
CAD_AGENT_DIR = REPO_ROOT / "backend" / "app" / "ai" / "cad_agent"


# ---------------------------------------------------------------------------
# R4.1 Two-sided holdout manifest contract
# ---------------------------------------------------------------------------


def test_r4_1_manifest_passes_real_truth_and_synthetic_cap() -> None:
    manifest = BenchManifest.model_validate_json(MANIFEST_PATH.read_text(encoding="utf-8"))
    stats = validate_manifest_contract(manifest, REPO_ROOT, check_files_exist=True)
    r4 = validate_r4_holdout_contract(manifest)

    assert stats["holdout_3d_real_bbox"] >= 6
    assert stats["holdout_3d_real_step"] >= 3
    assert stats["holdout_3d_synth_share"] <= 0.50
    assert stats["holdout_2d_real_ir"] >= 4
    assert stats["holdout_2d_synth_share"] <= 0.50
    assert r4["real_3d_step"] >= 3
    assert r4["real_2d_ir"] >= 4


def test_r4_1_manifest_fails_when_corrupted_truth_or_synth_over_50pct() -> None:
    manifest = BenchManifest.model_validate_json(MANIFEST_PATH.read_text(encoding="utf-8"))

    # Corrupt 1: strip STEP truth from real 3D holdout entries -> must fail
    m_no_step = copy.deepcopy(manifest)
    for e in m_no_step.entries:
        if "3d" in e.modes and e.split == "holdout" and e.source in ("test-drawings", "real-web"):
            e.truth.step = None
    with pytest.raises(ValueError, match="STEP truth"):
        validate_r4_holdout_contract(m_no_step)

    # Corrupt 2: remove "2d" mode from real 2D holdout entries so synthetic > 50% -> must fail
    m_synth_heavy = copy.deepcopy(manifest)
    for e in m_synth_heavy.entries:
        if "2d" in e.modes and e.split == "holdout" and e.source in ("test-drawings", "real-web"):
            e.modes = [m for m in e.modes if m != "2d"]
    m_synth_heavy.entries = [e for e in m_synth_heavy.entries if e.modes]
    with pytest.raises(ValueError, match="real 2D holdout"):
        validate_r4_holdout_contract(m_synth_heavy)


# ---------------------------------------------------------------------------
# R4.2 Two-sided clean vector source guard (dxf_threaded_shaft)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_2_vector_guard_allows_safe_add_and_rolls_back_destructive_delete() -> None:
    vec_ir = dxf_to_ir(DXF_SHAFT_PATH.read_bytes())
    vec_ir = fit_ir_to_long_side(ensure_min_long_side(vec_ir, 1400), 2048)
    src_png = render_ir_to_png(vec_ir, keep_raster=None, draw_text=True)

    init_guard = apply_raster_guard(vec_ir, src_png, render_ir_to_svg(vec_ir))
    baseline_recall = round(float(init_guard.recall_4px), 4)
    assert baseline_recall >= 0.90

    ws = CadAgentWorkspace(
        generation_id="test_r4_2_vector_guard",
        mode="2d",
        sheet_width_px=vec_ir.source.image_width,
        sheet_height_px=vec_ir.source.image_height,
        is_vector_source=True,
        baseline_overlay_recall=baseline_recall,
        prepared_png=src_png,
        cleaned_sheet_png=src_png,
        candidate_ir=vec_ir.model_copy(deep=True),
        working_ir=vec_ir.model_copy(deep=True),
    )
    reg = build_default_2d_registry()

    # Side 1 (known-good): adding a text annotation preserves recall -> accepted
    _name1, good_res = await reg.invoke(
        "ir.add_text",
        {"text": "Ø30", "x": 120.0, "y": 120.0, "height": 14.0},
        ws,
    )
    assert good_res.ok is True
    assert "vector_recall_degraded_rolled_back" not in good_res.warnings

    # Side 2 (known-corrupted): deleting half the contour entities drops recall -> rolled back
    geom_ids = [
        e.id for e in ws.working_ir.entities if isinstance(e, (Segment, Polyline, Circle, Arc))
    ]
    assert len(geom_ids) >= 3
    before_count = len(ws.working_ir.entities)
    _name2, bad_res = await reg.invoke(
        "ir.delete", {"ids": geom_ids[: max(2, len(geom_ids) // 2)]}, ws
    )
    assert bad_res.ok is False
    assert "vector_recall_degraded_rolled_back" in bad_res.warnings
    assert bad_res.data.get("rolled_back") is True
    assert len(ws.working_ir.entities) == before_count
    assert any("rolled back vector recall drop" in w for w in ws.run_warnings)

    # Verify recall is still intact after rollback
    after_guard = apply_raster_guard(ws.working_ir, src_png, render_ir_to_svg(ws.working_ir))
    assert float(after_guard.recall_4px) >= baseline_recall - 0.005


# ---------------------------------------------------------------------------
# R4.3 Uncapped 2D budget/steps + zero except:pass + warning surfacing
# ---------------------------------------------------------------------------


def test_r4_3_zero_except_pass_in_cad_agent_package() -> None:
    offenders: list[str] = []
    for py_path in sorted(CAD_AGENT_DIR.glob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    offenders.append(f"{py_path.name}:{node.lineno}")
    assert offenders == [], f"Silent except:pass found in cad_agent: {offenders}"


@pytest.mark.asyncio
async def test_r4_3_2d_pipeline_uncapped_and_surfaces_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vec_ir = dxf_to_ir(DXF_SHAFT_PATH.read_bytes())
    vec_ir = fit_ir_to_long_side(ensure_min_long_side(vec_ir, 1400), 2048)
    src_png = render_ir_to_png(vec_ir, keep_raster=None, draw_text=True)

    captured: dict[str, object] = {}

    async def _fake_loop(ws: CadAgentWorkspace, **kwargs: object) -> SimpleNamespace:
        captured["max_steps"] = kwargs.get("max_steps")
        captured["budget_s"] = kwargs.get("budget_s")
        ws.terminal_action = {"action": "finalize", "summary": "done"}
        verdict = evaluate_2d_arbiter(ws, stop_reason="finalize")
        return SimpleNamespace(verdict=verdict, total_steps=1, trace=[])

    async def _failing_blueprint(_cleaned: bytes) -> object:
        raise RuntimeError("simulated_blueprint_error")

    async def _failing_reader(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("simulated_stage1_error")

    monkeypatch.setattr("app.ai.cad_agent.pipeline.run_cad_agent_loop", _fake_loop)
    monkeypatch.setattr(
        "app.ai.cad_flat.engineer_constructor.read_sheet_blueprint", _failing_blueprint
    )
    monkeypatch.setattr("app.ai.cad_api_constructor.pipeline.read_drawing_sheet", _failing_reader)

    out = await run_cad_agent_2d_pipeline(
        src_png,
        seed_ir=vec_ir,
        is_vector_source=True,
        router=object(),
        generation_id="test_r4_3_uncapped",
    )

    # Uncapped: must use cfg defaults (> 60 steps and > 1800 s), NOT clamped 60 / 1800
    assert int(captured["max_steps"]) > 60
    assert float(captured["budget_s"]) > 1800.0
    # Warnings from failed stages MUST be surfaced in both outcome.warnings and verdict.warnings
    assert any("simulated_blueprint_error" in w for w in out.warnings)
    assert any("simulated_stage1_error" in w for w in out.warnings)
    assert out.verdict is not None
    assert any("simulated_blueprint_error" in w for w in out.verdict.warnings)
    assert "warnings" in out.summary_dict()


# ---------------------------------------------------------------------------
# D-R4b Context window overflow protection (proactive + reactive)
# ---------------------------------------------------------------------------


def test_d_r4b_aggressive_compaction_preserves_tool_pairing_and_shrinks_history() -> None:
    from app.ai.cad_agent.context import compact_context
    from app.ai.schemas import ChatMessage

    msgs: list[ChatMessage] = [
        ChatMessage(role="system", content="system prompt"),
        ChatMessage(role="user", content="start packet"),
    ]
    for i in range(40):
        msgs.append(
            ChatMessage(
                role="assistant",
                content="x" * 1500,
                tool_calls=[{"id": f"c_{i}", "name": "ir.add_text", "arguments": {"text": "10"}}],
            )
        )
        msgs.append(
            ChatMessage(role="tool", name="ir.add_text", tool_call_id=f"c_{i}", content="y" * 1200)
        )

    compacted = compact_context(msgs, max_images=2, step=40, aggressive=True)
    assert len(compacted) < 35
    # Verify NO orphaned role=="tool" message exists after compaction
    for idx, m in enumerate(compacted):
        if m.role == "tool":
            assert idx > 0 and compacted[idx - 1].role == "assistant"


# ---------------------------------------------------------------------------
# R4.5 Kandinsky ImageSR 2.0 workflow structure (two-sided)
# ---------------------------------------------------------------------------


def test_r4_5_kandinsky_imagesr_workflow_and_support_check() -> None:
    from app.ai.cad_recognize.sheet_upscale import (
        build_kandinsky_imagesr_workflow,
        has_kandinsky_imagesr_support,
    )

    graph = build_kandinsky_imagesr_workflow("sheet.png", scale=4, creativity=2.0)
    assert graph["24:1"]["inputs"]["unet_name"] == "Kandinsky-ImageSR-2.0-INT8-ConvRot.safetensors"
    assert graph["24:2"]["inputs"]["vae_name"] == "ae.safetensors"
    assert graph["24:11"]["class_type"] == "KandinskyImageSRScheduler"
    assert graph["24:11"]["inputs"]["scale"] == 4.0
    assert graph["9"]["class_type"] == "SaveImage"
    # Negative check: empty object_info must report unsupported
    assert has_kandinsky_imagesr_support({}) is False
