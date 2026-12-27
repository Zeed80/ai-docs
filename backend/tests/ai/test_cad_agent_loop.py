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
