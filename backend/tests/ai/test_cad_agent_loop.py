"""Unit tests for P2.3 / P2.4 CAD digitization agent loop, budget, context, and methods."""

from __future__ import annotations

import io

import pytest
from PIL import Image
from pydantic import BaseModel

from app.ai.agent_config import (
    BuiltinAgentConfig,
    thinking_enabled_for,
    with_thinking_enabled_for,
)
from app.ai.cad_agent import (
    BuildRecord,
    CadAgentWorkspace,
    CadToolDef,
    ToolEnvelope,
    build_default_core_registry,
    compact_context,
    count_images_in_messages,
    run_cad_agent_loop,
)
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    AIUsage,
    ChatMessage,
    ImagePart,
    ProposedToolCall,
    ProviderKind,
    TextPart,
)


def _dummy_png(w: int = 120, h: int = 80) -> bytes:
    im = Image.new("RGB", (w, h), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeRouter:
    def __init__(self, responses: list[AIResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[AIRequest] = []

    async def run(self, request: AIRequest) -> AIResponse:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("Unexpected extra router.run() call")
        return self._responses.pop(0)


def _resp(
    *,
    text: str | None = None,
    tool_calls: list[ProposedToolCall] | None = None,
) -> AIResponse:
    return AIResponse(
        task=AITask.CAD_SPEC_READ,
        provider=ProviderKind.STRATA,
        model="strata_nemochonk",
        text=text,
        proposed_tool_calls=list(tool_calls or []),
        usage=AIUsage(input_tokens=100, output_tokens=40, total_tokens=140),
    )


def test_p2_4_agent_config_cad_agent_settings_and_thinking_accessor() -> None:
    cfg = BuiltinAgentConfig()
    assert cfg.cad_agent_max_steps == 200
    assert cfg.cad_agent_budget_s == 7200
    assert cfg.cad_agent_max_images == 3
    assert cfg.cad_agent_compact_every == 15
    assert cfg.cad_agent_tool_protocol in ("native", "json")
    assert thinking_enabled_for(cfg, "cad_agent") is None

    cfg_on = with_thinking_enabled_for(cfg, "cad_agent", True)
    assert thinking_enabled_for(cfg_on, "cad_agent") is True
    assert cfg_on.cad_agent_disable_thinking is False

    cfg_off = with_thinking_enabled_for(cfg, "cad_agent", False)
    assert thinking_enabled_for(cfg_off, "cad_agent") is False
    assert cfg_off.cad_agent_disable_thinking is True


@pytest.mark.asyncio
async def test_cad_agent_loop_native_flow_and_methods_read() -> None:
    ws = CadAgentWorkspace(generation_id="gen-1", prepared_png=_dummy_png())
    ws.register_build(
        BuildRecord(
            build_id="b1",
            step_index=1,
            engine="cad_api",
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
            deterministic_score=0.85,
        )
    )
    router = _FakeRouter(
        [
            _resp(tool_calls=[ProposedToolCall(id="c1", name="sheet_overview", arguments={})]),
            _resp(
                tool_calls=[
                    ProposedToolCall(
                        id="c2", name="methods_read", arguments={"name": "split-housings"}
                    )
                ]
            ),
            _resp(
                tool_calls=[
                    ProposedToolCall(
                        id="c3",
                        name="finalize",
                        arguments={"build_id": "b1", "summary": "Корпус готов"},
                    )
                ]
            ),
        ]
    )
    res = await run_cad_agent_loop(ws, router=router, tool_protocol="native")
    assert res.total_steps == 3
    assert res.stop_reason == "finalize"
    assert "split-housings" in res.workspace.methods_read
    assert res.verdict.build_status == "built_verified"
    assert res.verdict.selected_build_id == "b1"
    # Verify local-only confidential routing
    assert all(r.confidential is True and r.allow_cloud is False for r in router.requests)


@pytest.mark.asyncio
async def test_cad_agent_loop_json_protocol_parse_error_retry_and_recovery() -> None:
    ws = CadAgentWorkspace(generation_id="gen-2", prepared_png=_dummy_png())
    router = _FakeRouter(
        [
            _resp(text="Просто текст без JSON"),
            _resp(
                text='```json\n{"tool": "refuse", "arguments": {"code": "SCHEME", "reason": "2D-схема"}}\n```'
            ),
        ]
    )
    res = await run_cad_agent_loop(ws, router=router, tool_protocol="json")
    assert len(router.requests) == 2
    assert "Ошибка разбора" in router.requests[1].messages[-1].text_content()
    assert res.total_steps == 1
    assert res.verdict.build_status == "refused"
    assert res.verdict.blockers[0]["code"] == "SCHEME"


def test_context_compaction_pins_first_overview_when_enabled() -> None:
    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(
            role="tool",
            tool_call_id="c0",
            name="sheet.overview",
            content=[TextPart(text="overview"), ImagePart(b64="OV", media_type="image/png")],
        ),
        *[
            ChatMessage(
                role="tool",
                tool_call_id=f"c{i}",
                name="sheet.zoom",
                content=[
                    TextPart(text=f"zoom {i}"),
                    ImagePart(b64=f"Z{i}", media_type="image/png"),
                ],
            )
            for i in range(1, 6)
        ],
    ]
    out = compact_context(msgs, max_images=3, pin_first_overview=True)
    assert count_images_in_messages(out) == 3
    kept_b64 = [p.b64 for m in out for p in m.image_parts()]
    assert kept_b64 == ["OV", "Z4", "Z5"]


def test_context_compaction_caps_images_to_k_newest() -> None:
    msgs = [
        ChatMessage(role="system", content="sys"),
        *[
            ChatMessage(
                role="tool",
                tool_call_id=f"c{i}",
                content=[TextPart(text=f"Step {i}"), ImagePart(b64=f"img_{i}")],
            )
            for i in range(5)
        ],
    ]
    assert count_images_in_messages(msgs) == 5
    compacted = compact_context(msgs, max_images=3, compact_every=15, step=5)
    assert count_images_in_messages(compacted) == 3
    # Oldest 2 images evicted, newest 3 retained
    kept = [p.b64 for m in compacted for p in m.image_parts()]
    assert kept == ["img_2", "img_3", "img_4"]
    assert "Step 0" in compacted[1].text_content()
    assert "скрыто" in compacted[1].text_content()


@pytest.mark.asyncio
async def test_budget_hard_stop_selects_best_so_far_and_stagnation_warns() -> None:
    class _BuildArgs(BaseModel):
        score: float

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="gen-3", prepared_png=_dummy_png())

    async def _fake_build(workspace: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _BuildArgs)
        bid = f"b{len(workspace.builds) + 1}"
        workspace.register_build(
            BuildRecord(
                build_id=bid,
                step_index=workspace.completed_steps + 1,
                ok=args.score > 0,
                kernel_summary={"solid_count": 1},
                deterministic_score=args.score,
            )
        )
        return ToolEnvelope(ok=args.score > 0, summary=f"build {bid} score={args.score}")

    reg.register(
        CadToolDef(
            name="build.test",
            description="Test build",
            args_model=_BuildArgs,
            handler=_fake_build,
        )
    )

    router = _FakeRouter(
        [
            # Step 1: high-scoring build b1
            _resp(
                tool_calls=[ProposedToolCall(id="c1", name="build_test", arguments={"score": 0.9})]
            ),
            # Steps 2..4: repeated failing call triggers stagnation warning on step 4, then max_steps=4 stops
            _resp(
                tool_calls=[ProposedToolCall(id="c2", name="build_test", arguments={"score": 0.0})]
            ),
            _resp(
                tool_calls=[ProposedToolCall(id="c3", name="build_test", arguments={"score": 0.0})]
            ),
            _resp(
                tool_calls=[ProposedToolCall(id="c4", name="build_test", arguments={"score": 0.0})]
            ),
        ]
    )
    res = await run_cad_agent_loop(
        ws,
        router=router,
        registry=reg,
        tool_protocol="native",
        max_steps=4,
    )
    assert res.stop_reason == "max_steps_exceeded"
    # Arbiter picks best_so_far (b1), NOT the broken last build b4
    assert res.verdict.selected_build_id == "b1"
    assert res.verdict.build_status == "preview_review_required"
    assert any(b["code"] == "MAX_STEPS_EXCEEDED" for b in res.verdict.blockers)


def _make_verified_workspace(
    *, stretch_pct: float = 0.0, hole_deleted: bool = False, label_deleted: bool = False
):
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

    ws = CadAgentWorkspace(generation_id="r6-1-test", mode="3d")
    ws.view_registry = [
        ViewEntry(view_id="v1", bbox_px=[0, 0, 500, 500], role="front"),
        ViewEntry(view_id="v2", bbox_px=[550, 0, 750, 500], role="side"),
    ]
    ws.label_registry = [{"id": "l1", "text": "Ø100", "kind": "diameter", "value": 100.0}]
    ext_err = round(abs(stretch_pct) / 100.0, 4)
    sheet_expl = 0.32 if hole_deleted else 0.82
    lbl_share = 0.50 if label_deleted else 1.0
    rec = BuildRecord(
        build_id="b1",
        step_index=4,
        ok=True,
        deterministic_score=0.92
        if (stretch_pct == 0.0 and not hole_deleted and not label_deleted)
        else 0.45,
        kernel_summary={
            "solid_count": 1,
            "envelope_verification": {"ok": True, "critical_discrepancies": [], "warnings": []},
            "label_verification": {
                "measurable_total": 2,
                "label_share": lbl_share,
                "labels_value_found_total": 2,
                "labels_value_found_share": lbl_share,
                "missed": [{"id": "l1", "text": "Ø100", "reason": "missing"}]
                if label_deleted
                else [],
            },
            "reprojection_by_view": {
                "v1": {
                    "ok": True,
                    "scale_verified": True,
                    "body_supported": 0.95,
                    "sheet_explained": sheet_expl,
                    "f1": 0.88 if not hole_deleted else 0.48,
                    "extent_rel_error": ext_err,
                    "extent_ok": ext_err <= 0.045,
                },
                "v2": {
                    "ok": True,
                    "scale_verified": True,
                    "body_supported": 0.92,
                    "sheet_explained": 0.80,
                    "f1": 0.85,
                    "extent_rel_error": ext_err,
                    "extent_ok": ext_err <= 0.045,
                },
            },
        },
    )
    ws.register_build(rec)
    return ws


def test_r6_1_1_ready_to_finalize_and_stagnation_two_sided() -> None:
    """R6.1.1 two-sided: valid body signals ready & auto-finalizes verified; corrupted bodies never do."""
    from app.ai.cad_agent.arbiter import check_ready_to_finalize, evaluate_agent_outcome

    # Side 1: valid body passes all thresholds -> ready_to_finalize=True & stagnation auto-finalize=built_verified
    ws_ok = _make_verified_workspace()
    ready, bid, hint = check_ready_to_finalize(ws_ok)
    assert ready is True
    assert bid == "b1"
    assert "ГОТОВО К ЗАВЕРШЕНИЮ" in hint

    v_ok = evaluate_agent_outcome(
        ws_ok, requested_build_id="b1", stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_ok.build_status == "built_verified"
    assert v_ok.blockers == []
    assert any("Автофинализация по сходимости" in w for w in v_ok.warnings)

    # Side 2A: stretched +5% body -> ready=False, auto-finalize=preview_review_required (0 false verified)
    ws_stretch = _make_verified_workspace(stretch_pct=5.2)
    ready_s, _, _ = check_ready_to_finalize(ws_stretch)
    assert ready_s is False
    v_s = evaluate_agent_outcome(
        ws_stretch, requested_build_id="b1", stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_s.build_status == "preview_review_required"
    assert any(b["code"] == "REPROJECT_SCALE_MISMATCH" for b in v_s.blockers)

    # Side 2B: deleted hole -> ready=False, auto-finalize=preview_review_required
    ws_hole = _make_verified_workspace(hole_deleted=True)
    assert check_ready_to_finalize(ws_hole)[0] is False
    v_h = evaluate_agent_outcome(
        ws_hole, requested_build_id="b1", stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_h.build_status == "preview_review_required"
    assert any(b["code"] == "REPROJECT_MISSED_SHEET" for b in v_h.blockers)

    # Side 2C: deleted label -> ready=False, auto-finalize=preview_review_required
    ws_lbl = _make_verified_workspace(label_deleted=True)
    assert check_ready_to_finalize(ws_lbl)[0] is False
    v_l = evaluate_agent_outcome(
        ws_lbl, requested_build_id="b1", stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_l.build_status == "preview_review_required"
    assert any(b["code"] == "LABEL_NOT_IN_BREP" for b in v_l.blockers)


@pytest.mark.asyncio
async def test_r6_1_1_loop_stagnation_warns_at_k_and_autofinalizes_at_2k() -> None:
    """R6.1.1 loop: warns at K stagnant steps and auto-finalizes at 2K with honest stop_reason."""
    from typing import Any

    from pydantic import BaseModel

    from app.ai.cad_agent.loop import run_cad_agent_loop
    from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
    from app.ai.schemas import AIResponse, AITask, ProposedToolCall

    ws = _make_verified_workspace()

    class _NoArgs(BaseModel):
        pass

    async def _noop_handler(_a: Any, _w: Any) -> ToolEnvelope:
        return ToolEnvelope(ok=True, summary="listed")

    reg = CadToolRegistry()
    reg.register(
        CadToolDef(
            name="methods.list",
            description="noop",
            args_model=_NoArgs,
            handler=_noop_handler,
        )
    )

    seen_messages: list[str] = []

    class _SpinRouter:
        async def run(self, req: Any) -> AIResponse:
            for m in req.messages:
                if isinstance(m.content, str):
                    seen_messages.append(m.content)
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="mock",
                provider="strata",
                proposed_tool_calls=[ProposedToolCall(id="c", name="methods_list", arguments={})],
            )

    res = await run_cad_agent_loop(
        ws,
        router=_SpinRouter(),
        registry=reg,
        max_steps=50,
        budget_s=600.0,
        stagnation_k=3,
        tool_protocol="native",
        thinking=False,
    )
    # Step 1 records initial best_verified_score; 2*K = 6 stagnant steps later -> step 7 auto-finalizes
    assert res.stop_reason == "converged_stagnation_auto_finalize"
    assert res.total_steps == 7
    assert res.verdict.build_status == "built_verified"
    assert any("СТАГНАЦИЯ СХОДИМОСТИ" in msg for msg in seen_messages)
    assert any("ГОТОВО К ЗАВЕРШЕНИЮ" in msg for msg in seen_messages)


@pytest.mark.asyncio
async def test_r6_1_3_perception_guard_suppresses_image_on_second_firing_two_sided() -> None:
    """R6.1.3 two-sided: 8th perception step warns with image; 9th suppresses image; build.inspect doesn't reset."""
    from typing import Any

    from pydantic import BaseModel

    from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace

    class _NoArgs(BaseModel):
        pass

    async def _fake_zoom(_a: Any, _w: Any) -> ToolEnvelope:
        return ToolEnvelope(ok=True, summary="crop ok", image_b64="AAAA")

    reg = CadToolRegistry()
    reg.register(
        CadToolDef(
            name="sheet.zoom",
            description="fake zoom",
            args_model=_NoArgs,
            handler=_fake_zoom,
        )
    )

    ws = CadAgentWorkspace(generation_id="r6-1-3", mode="3d")
    ws.register_build(BuildRecord(build_id="b1", step_index=1, ok=True, deterministic_score=0.5))
    ws.step_history = [
        {"step": 1, "tool": "build.exec", "ok": True, "summary": "b1"},
        *[{"step": i, "tool": "sheet.zoom", "ok": True, "summary": "z"} for i in range(2, 9)],
        # Read-only build.inspect and failed build.exec MUST NOT reset the perception streak
        {"step": 9, "tool": "build.inspect", "ok": True, "summary": "inspected"},
        {"step": 10, "tool": "build.exec", "ok": False, "summary": "syntax error"},
    ]

    # 8th perception step since last ok mutating build -> 1st firing: warning WITH image preserved
    _, env8 = await reg.invoke("sheet.zoom", {}, ws)
    assert "no_rebuild_after_8_perception_steps" in env8.warnings
    assert "perception_image_suppressed_until_rebuild" not in env8.warnings
    assert env8.image_b64 == "AAAA"

    # Record 8th perception step, then 9th perception step -> 2nd firing: image suppressed!
    ws.step_history.append({"step": 11, "tool": "sheet.zoom", "ok": True, "summary": "z8"})
    _, env9 = await reg.invoke("sheet.zoom", {}, ws)
    assert "perception_image_suppressed_until_rebuild" in env9.warnings
    assert env9.image_b64 is None
    assert env9.data.get("image_suppressed") is True
    assert env9.data.get("workspace_summary", {}).get("best_build_id") == "b1"

    # Side 2: successful mutating build.exec resets streak -> next zoom returns full image
    ws.step_history.append({"step": 12, "tool": "build.exec", "ok": True, "summary": "b2"})
    _, env_after = await reg.invoke("sheet.zoom", {}, ws)
    assert env_after.image_b64 == "AAAA"
    assert "perception_image_suppressed_until_rebuild" not in env_after.warnings


@pytest.mark.asyncio
async def test_r6_4_stagnation_verifies_latest_build_before_selecting_best_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6.4 two-sided: auto-finalize must run full R1 checks on both best_so_far and latest_ok
    before picking the winner — never silently discarding a better unverified latest build,
    and never granting built_verified to a worse latest build."""
    from app.ai.cad_agent import verify_tools
    from app.ai.cad_agent.arbiter import evaluate_agent_outcome_async
    from app.ai.cad_agent.tools import ToolEnvelope
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

    def _build_ws(b2_is_good: bool) -> CadAgentWorkspace:
        ws = CadAgentWorkspace(
            generation_id="r6-4-select",
            mode="3d",
            prepared_png=b"PNG",
            view_registry=[ViewEntry(view_id="v1", role="front", bbox_px=[0, 0, 100, 100])],
            label_registry=[{"id": "L1", "text": "Ø50", "kind": "diameter", "value": 50.0}],
        )
        # b1 only had partial envelope score (0.20), never reprojected
        b1 = BuildRecord(
            build_id="b1",
            step_index=10,
            ok=True,
            deterministic_score=0.20,
            kernel_summary={
                "solid_count": 1,
                "envelope_verification": {"ok": True, "hard_discrepancies": []},
            },
        )
        # b2 is newer and unverified (deterministic_score=0.0)
        b2 = BuildRecord(
            build_id="b2",
            step_index=30,
            ok=True,
            deterministic_score=0.0,
            kernel_summary={"solid_count": 1},
        )
        ws.register_build(b1)
        ws.register_build(b2)
        ws.best_build_id = "b1"
        ws.runtime_builds["b1"] = {"candidate": object(), "b2_is_good": b2_is_good}
        ws.runtime_builds["b2"] = {"candidate": object(), "b2_is_good": b2_is_good}
        return ws

    async def _fake_reproject(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        b2_is_good = bool(ws.runtime_builds[rec.build_id]["b2_is_good"])
        if rec.build_id == "b1":
            f1, sup, exp, ext = (0.35, 0.45, 0.30, 0.18) if b2_is_good else (0.90, 0.92, 0.88, 0.01)
        else:
            f1, sup, exp, ext = (0.92, 0.95, 0.90, 0.01) if b2_is_good else (0.25, 0.30, 0.20, 0.25)
        rec.kernel_summary["reprojection_by_view"] = {
            "v1": {
                "ok": True,
                "scale_verified": True,
                "f1": f1,
                "body_supported": sup,
                "sheet_explained": exp,
                "extent_rel_error": ext,
                "extent_ok": ext <= 0.045,
            }
        }
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="reproj")

    async def _fake_labels(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        b2_is_good = bool(ws.runtime_builds[rec.build_id]["b2_is_good"])
        good = (rec.build_id == "b2") if b2_is_good else (rec.build_id == "b1")
        share = 1.0 if good else 0.25
        rec.kernel_summary["label_verification"] = {
            "measurable_total": 4,
            "label_share": share,
            "labels_value_found_total": 4,
            "labels_value_found_count": 4 if good else 1,
            "labels_value_found_share": share,
        }
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="labels")

    async def _fake_envelope(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        rec.kernel_summary["envelope_verification"] = {"ok": True, "hard_discrepancies": []}
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="env")

    monkeypatch.setattr(verify_tools, "run_verify_reproject_sheet", _fake_reproject)
    monkeypatch.setattr(verify_tools, "run_verify_labels", _fake_labels)
    monkeypatch.setattr(verify_tools, "run_verify_envelope", _fake_envelope)

    # Side A: unverified b2 is genuinely better -> arbiter evaluates both and selects b2 (built_verified)
    ws_a = _build_ws(b2_is_good=True)
    v_a = await evaluate_agent_outcome_async(
        ws_a, requested_build_id=None, stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_a.selected_build_id == "b2"
    assert v_a.build_status == "built_verified"

    # Side B: unverified b2 is genuinely worse -> arbiter keeps b1 and rejects b2
    ws_b = _build_ws(b2_is_good=False)
    v_b = await evaluate_agent_outcome_async(
        ws_b, requested_build_id=None, stop_reason="converged_stagnation_auto_finalize"
    )
    assert v_b.selected_build_id == "b1"
    assert v_b.build_status == "built_verified"


@pytest.mark.asyncio
async def test_r6_4_unlocated_labels_threshold_stale_registry_and_newer_build_upgrade_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6.4 two-sided truthfulness guards:
    1) When measurable_total == 0, unlocated labels_value_found_share requires >= 90% (not 65%).
    2) Stale label_verification (registry_len < len(label_registry)) blocks check_ready_to_finalize.
    3) Explicit finalize(build_id='b1') upgrades to newer b2 if b2 is strictly better on full R1,
       and keeps b1 if b2 is worse."""
    from app.ai.cad_agent import verify_tools
    from app.ai.cad_agent.arbiter import (
        check_ready_to_finalize,
        evaluate_agent_outcome,
        evaluate_agent_outcome_async,
    )
    from app.ai.cad_agent.tools import ToolEnvelope
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry

    def _make_unlocated_ws(vfound_share: float, *, reg_len: int = 2) -> CadAgentWorkspace:
        ws = CadAgentWorkspace(
            generation_id="r6-4-unloc",
            mode="3d",
            prepared_png=b"PNG",
            view_registry=[ViewEntry(view_id="v1", role="front", bbox_px=[0, 0, 100, 100])],
            label_registry=[
                {"id": "L1", "text": "Ø50", "kind": "diameter", "value": 50.0},
                {"id": "L2", "text": "20", "kind": "linear", "value": 20.0},
            ],
        )
        rec = BuildRecord(
            build_id="b1",
            step_index=10,
            ok=True,
            deterministic_score=0.80,
            kernel_summary={
                "solid_count": 1,
                "envelope_verification": {"ok": True, "hard_discrepancies": []},
                "label_verification": {
                    "registry_len": reg_len,
                    "measurable_total": 0,
                    "label_share": 1.0,
                    "labels_value_found_count": int(round(vfound_share * 14)),
                    "labels_value_found_total": 14,
                    "labels_value_found_share": vfound_share,
                },
                "reprojection_by_view": {
                    "v1": {
                        "ok": True,
                        "scale_verified": True,
                        "body_supported": 0.90,
                        "sheet_explained": 0.75,
                        "f1": 0.82,
                        "extent_rel_error": 0.01,
                        "extent_ok": True,
                    }
                },
            },
        )
        ws.register_build(rec)
        return ws

    # Side 1A: measurable_total==0 and vfound=0.7857 (<0.90) -> rejected!
    ws_low = _make_unlocated_ws(0.7857)
    v_low = evaluate_agent_outcome(ws_low, requested_build_id="b1")
    assert v_low.build_status == "preview_review_required"
    assert any(b["code"] == "LABEL_VALUE_NOT_IN_BREP" for b in v_low.blockers)
    assert check_ready_to_finalize(ws_low)[0] is False

    # Side 1B: measurable_total==0 and vfound=0.9286 (>=0.90) -> built_verified!
    ws_high = _make_unlocated_ws(0.9286)
    v_high = evaluate_agent_outcome(ws_high, requested_build_id="b1")
    assert v_high.build_status == "built_verified"
    assert check_ready_to_finalize(ws_high)[0] is True

    # Side 2: adding a new label makes label_verification stale -> ready=False
    ws_high.label_registry.append({"id": "L3", "text": "18", "kind": "linear", "value": 18.0})
    assert check_ready_to_finalize(ws_high)[0] is False

    # Side 3: explicit finalize(build_id='b1') upgrades to newer better b2, keeps b1 if b2 is worse
    def _make_upgrade_ws(b2_better: bool) -> CadAgentWorkspace:
        ws = CadAgentWorkspace(
            generation_id="r6-4-upg",
            mode="3d",
            prepared_png=b"PNG",
            view_registry=[ViewEntry(view_id="v1", role="front", bbox_px=[0, 0, 100, 100])],
            label_registry=[{"id": "L1", "text": "Ø50", "kind": "diameter", "value": 50.0}],
        )
        b1 = BuildRecord(build_id="b1", step_index=10, ok=True, kernel_summary={"solid_count": 1})
        b2 = BuildRecord(build_id="b2", step_index=20, ok=True, kernel_summary={"solid_count": 1})
        ws.register_build(b1)
        ws.register_build(b2)
        ws.runtime_builds["b1"] = {"candidate": object(), "b2_better": b2_better}
        ws.runtime_builds["b2"] = {"candidate": object(), "b2_better": b2_better}
        return ws

    async def _fake_reproj(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        b2_better = bool(ws.runtime_builds[rec.build_id]["b2_better"])
        good = (rec.build_id == "b2") if b2_better else (rec.build_id == "b1")
        f1, sup, exp, ext = (0.91, 0.94, 0.88, 0.01) if good else (0.76, 0.85, 0.68, 0.02)
        rec.kernel_summary["reprojection_by_view"] = {
            "v1": {
                "ok": True,
                "scale_verified": True,
                "f1": f1,
                "body_supported": sup,
                "sheet_explained": exp,
                "extent_rel_error": ext,
                "extent_ok": True,
            }
        }
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="reproj")

    async def _fake_lbls(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        b2_better = bool(ws.runtime_builds[rec.build_id]["b2_better"])
        good = (rec.build_id == "b2") if b2_better else (rec.build_id == "b1")
        vf = 0.95 if good else 0.78
        rec.kernel_summary["label_verification"] = {
            "registry_len": len(ws.label_registry),
            "measurable_total": 0,
            "label_share": 1.0,
            "labels_value_found_count": 19 if good else 15,
            "labels_value_found_total": 20,
            "labels_value_found_share": vf,
        }
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="labels")

    async def _fake_env(ws: CadAgentWorkspace, build_id: str | None = None) -> ToolEnvelope:
        rec = ws.get_build(build_id)
        assert rec is not None
        rec.kernel_summary["envelope_verification"] = {"ok": True, "hard_discrepancies": []}
        verify_tools._update_deterministic_score(ws, rec)
        return ToolEnvelope(ok=True, summary="env")

    monkeypatch.setattr(verify_tools, "run_verify_reproject_sheet", _fake_reproj)
    monkeypatch.setattr(verify_tools, "run_verify_labels", _fake_lbls)
    monkeypatch.setattr(verify_tools, "run_verify_envelope", _fake_env)

    ws_up = _make_upgrade_ws(b2_better=True)
    v_up = await evaluate_agent_outcome_async(ws_up, requested_build_id="b1")
    assert v_up.selected_build_id == "b2"
    assert v_up.build_status == "built_verified"
    assert any("arbiter_upgraded_to_newer_build:b1->b2" in w for w in v_up.warnings)

    ws_keep = _make_upgrade_ws(b2_better=False)
    v_keep = await evaluate_agent_outcome_async(ws_keep, requested_build_id="b1")
    assert v_keep.selected_build_id == "b1"
    assert v_keep.build_status == "built_verified"
