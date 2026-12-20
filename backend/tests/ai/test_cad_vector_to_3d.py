"""Unit & contract tests for Maya-M CAD optimizations and vector -> 3D pipeline."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai.cad_api_constructor.pipeline import (
    _ask_vlm_free,
    _estimate_expected_volume_mm3,
    run_cad_api_pipeline,
)
from app.ai.cad_api_constructor.vector_context import (
    extract_vector_summary,
    reading_from_cad_ir,
)
from app.ai.cad_ir.schema import (
    CadIR,
    Circle,
    DimensionEntity,
    Point,
    Segment,
    SheetInfo,
    SourceInfo,
    TextEntity,
)
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    ChatMessage,
    ProviderConfig,
    ProviderKind,
)
from app.services.dwg_convert import DwgConversionError, convert_dwg_to_dxf


def _sample_flange_ir() -> CadIR:
    """Build a synthetic 1:1 mm mechanical flange CAD IR (2 orthogonal views + PCD)."""
    entities = [
        # Front view rectangle (100x40 mm centered around (150, 150))
        Segment(p1=Point(x=100, y=130), p2=Point(x=200, y=130), line_class="contour", origin="cv"),
        Segment(p1=Point(x=200, y=130), p2=Point(x=200, y=170), line_class="contour", origin="cv"),
        Segment(p1=Point(x=200, y=170), p2=Point(x=100, y=170), line_class="contour", origin="cv"),
        Segment(p1=Point(x=100, y=170), p2=Point(x=100, y=130), line_class="contour", origin="cv"),
        Segment(p1=Point(x=150, y=125), p2=Point(x=150, y=175), line_class="axis", origin="cv"),
        # Top view outer Ø100 + bore Ø40 + 4 bolt holes Ø10 on PCD Ø70 centered at (350, 150)
        Circle(center=Point(x=350, y=150), radius=50, line_class="contour", origin="cv"),
        Circle(center=Point(x=350, y=150), radius=20, line_class="contour", origin="cv"),
    ]
    for deg in (0, 90, 180, 270):
        rad = math.radians(deg)
        entities.append(
            Circle(
                center=Point(x=350 + 35 * math.cos(rad), y=150 + 35 * math.sin(rad)),
                radius=5,
                line_class="contour",
                origin="cv",
            )
        )
    entities.extend(
        [
            DimensionEntity(
                dim_type="diameter",
                value_mm=100.0,
                text="Ø100",
                p1=Point(x=300, y=150),
                p2=Point(x=400, y=150),
                origin="cv",
            ),
            DimensionEntity(
                dim_type="linear",
                value_mm=40.0,
                text="40",
                p1=Point(x=100, y=130),
                p2=Point(x=100, y=170),
                origin="cv",
            ),
            TextEntity(
                text="4 отв. Ø10",
                position=Point(x=390, y=110),
                role="callout",
                origin="cv",
            ),
        ]
    )
    return CadIR(
        scale=1.0,
        source=SourceInfo(image_width=600, image_height=400),
        sheet=SheetInfo(
            format="A3",
            title_block={"name": "Фланец", "material": "Сталь 45", "scale": "1:1"},
        ),
        entities=entities,
    )


def test_extract_vector_summary_and_reading_no_vlm_ocr():
    ir = _sample_flange_ir()
    summary = extract_vector_summary(ir)

    assert len(summary["views"]) >= 2
    assert summary["pcd_patterns"], "4 equal circles on R35 should form a PCD pattern"
    pcd = summary["pcd_patterns"][0]
    assert pcd["count"] == 4
    assert pcd["pcd_mm"] == pytest.approx(70.0, abs=0.5)
    assert pcd["hole_diameter_mm"] == pytest.approx(10.0, abs=0.2)
    assert "Ø100" in summary["vector_notes"]
    assert "Фланец" in summary["vector_notes"]
    assert summary["has_axis"] is True

    # Add a 4-segment ESKD sheet border (~83% sheet area) and verify it is excluded from views
    ir_with_frame = ir.model_copy(deep=True)
    ir_with_frame.entities.extend(
        [
            Segment(p1=Point(x=20, y=20), p2=Point(x=580, y=20), line_class="contour", origin="cv"),
            Segment(
                p1=Point(x=580, y=20), p2=Point(x=580, y=380), line_class="contour", origin="cv"
            ),
            Segment(
                p1=Point(x=580, y=380), p2=Point(x=20, y=380), line_class="contour", origin="cv"
            ),
            Segment(p1=Point(x=20, y=380), p2=Point(x=20, y=20), line_class="contour", origin="cv"),
        ]
    )
    framed_summary = extract_vector_summary(ir_with_frame)
    assert all(v["width_mm"] < 500 for v in framed_summary["views"])

    reading = reading_from_cad_ir(ir)
    assert reading.pil_full is not None
    assert reading.arr.ndim == 2
    assert len(reading.detected_regions) >= 2
    assert any("Ø100" in lbl or "100" in lbl for lbl in reading.extracted_labels)


@pytest.mark.asyncio
async def test_run_cad_api_pipeline_skips_stage1_vlm_when_precomputed_vector_reading():
    ir = _sample_flange_ir()
    reading = reading_from_cad_ir(ir, vlm_model_name="mock-maya")

    fake_compile_res = SimpleNamespace(
        step=b"STEP",
        iges=b"IGES",
        stl=b"STL",
        topology=b"{}",
        techdraw_png=None,
        report={
            "bounds_mm": {"x": 100.0, "y": 100.0, "z": 40.0},
            "volume_mm3": 180000.0,
            "solid_count": 1,
            "feature_results": [],
        },
    )

    synth_code = (
        '{"name": "Фланец", "archetype": "flange", "material": "Сталь 45"}\n'
        "```python\n"
        'b = CadBuilder("Фланец")\n'
        "b.cylinder(diameter_mm=100, height_mm=40, base=[0, 0, 0])\n"
        "```\n"
    )
    mock_ask = AsyncMock(return_value=synth_code)

    with (
        patch(
            "app.ai.cad_api_constructor.pipeline.read_drawing_sheet",
            new=AsyncMock(side_effect=AssertionError("Stage-1 VLM OCR must NOT run!")),
        ),
        patch(
            "app.ai.cad_api_constructor.pipeline._ask_vlm_free",
            new=mock_ask,
        ),
        patch(
            "app.services.cad_kernel.compile_candidate",
            new=AsyncMock(return_value=fake_compile_res),
        ),
        patch(
            "app.services.cad_kernel.project_candidate",
            new=AsyncMock(return_value={}),
        ),
    ):
        res = await run_cad_api_pipeline(
            reading.arr,
            precomputed_reading=reading,
            enable_visual_audit=False,
        )

    assert res.ok is True
    assert res.candidate is not None
    # Only Stage-2 synthesis should call _ask_vlm_free (0 Stage-1 OCR calls)
    assert mock_ask.await_count == 1
    assert any("без OCR" in n for n in res.notes)


def test_estimate_expected_volume_steel_not_tricked_by_russian_av_substring():
    notes = "Вид спереди (главный) и разрез справа. Материал: Сталь 45. Масса: 15.7 кг."
    mass_kg, vol_mm3, _mat = _estimate_expected_volume_mm3({}, notes)
    assert mass_kg == pytest.approx(15.7)
    # 15.7 kg / 7.85 g/cm^3 * 1e6 = 2_000_000 mm^3 (must NOT use 2.7 aluminum!)
    assert vol_mm3 == pytest.approx(2_000_000.0, rel=1e-3)

    _, alu_vol, alu_mat = _estimate_expected_volume_mm3(
        {"material": "Алюминий Д16Т"}, "Масса 2.7 кг"
    )
    assert "алюм" in alu_mat.lower()
    assert alu_vol == pytest.approx(1_000_000.0, rel=1e-3)


@pytest.mark.asyncio
async def test_ask_vlm_free_adapts_universally_from_model_capabilities():
    from app.ai.schemas import ModelCapability

    def _make_router(model_key: str, cap: ModelCapability | None):
        captured: list[AIRequest] = []

        class FakeRouter:
            registry = SimpleNamespace(models={model_key: cap} if cap is not None else {})

            async def run(self, req: AIRequest):
                captured.append(req)
                return AIResponse(
                    task=req.task,
                    provider=cap.provider if cap else ProviderKind.STRATA,
                    model=model_key,
                    text="ok",
                )

        return FakeRouter(), captured

    # 1. Arbitrary level-capable model: forwards explicit "low", defaults to operator's "medium", never inflates to 24576
    cap_levels = ModelCapability(
        name="custom_vision_x",
        provider=ProviderKind.STRATA,
        provider_model="custom-vision-x",
        thinking_supported=True,
        thinking_levels=["low", "medium", "high"],
        max_context_tokens=65536,
    )
    router1, reqs1 = _make_router("custom_vision_x", cap_levels)
    with (
        patch(
            "app.ai.cad_recognize.spec_vectorize._first_vision_model",
            return_value=("custom_vision_x", True),
        ),
        patch(
            "app.ai.task_routing.get_routing_for",
            return_value=SimpleNamespace(
                primary="custom_vision_x", thinking_level="medium", cloud_override=False
            ),
        ),
    ):
        await _ask_vlm_free(
            "prompt", "b64", router=router1, max_tokens=8192, thinking=True, thinking_level="low"
        )
        await _ask_vlm_free("prompt", "b64", router=router1, max_tokens=16384, thinking=True)
        await _ask_vlm_free("prompt", "b64", router=router1, max_tokens=1536, thinking=False)

    assert reqs1[0].max_output_tokens == 8192
    assert reqs1[0].thinking_level == "low"
    assert (reqs1[0].inference_params or {}).get("temperature") == 0.1
    assert reqs1[1].max_output_tokens == 16384
    assert reqs1[1].thinking_level == "medium"
    assert reqs1[2].max_output_tokens == 1536
    assert reqs1[2].thinking is False
    assert reqs1[2].thinking_level is None

    # 2. Binary thinking model (no thinking_levels): strips unsupported thinking_level
    cap_binary = ModelCapability(
        name="binary_thinker",
        provider=ProviderKind.OLLAMA,
        provider_model="binary-vlm:latest",
        thinking_supported=True,
        thinking_levels=[],
        max_context_tokens=8192,
    )
    router2, reqs2 = _make_router("binary_thinker", cap_binary)
    with (
        patch(
            "app.ai.cad_recognize.spec_vectorize._first_vision_model",
            return_value=("binary_thinker", True),
        ),
        patch(
            "app.ai.task_routing.get_routing_for",
            return_value=SimpleNamespace(
                primary="binary_thinker", thinking_level="low", cloud_override=False
            ),
        ),
    ):
        await _ask_vlm_free(
            "prompt", "b64", router=router2, max_tokens=12288, thinking=True, thinking_level="low"
        )
    # Small context (8192) clamps max_output_tokens -> 4096 and num_ctx -> 8192
    assert reqs2[0].thinking_level is None
    assert reqs2[0].max_output_tokens == 4096
    assert (reqs2[0].inference_params or {}).get("num_ctx") == 8192

    # 3. Model with minimum safe temperature floor + operator cloud_override=True
    cap_floor = ModelCapability(
        name="floor_model",
        provider=ProviderKind.STRATA,
        provider_model="ling-3.2-air-test",
        thinking_supported=True,
        thinking_levels=["low", "high"],
        max_context_tokens=32768,
    )
    router3, reqs3 = _make_router("floor_model", cap_floor)
    with (
        patch(
            "app.ai.cad_recognize.spec_vectorize._first_vision_model",
            return_value=("floor_model", True),
        ),
        patch(
            "app.ai.task_routing.get_routing_for",
            return_value=SimpleNamespace(
                primary="floor_model", thinking_level="high", cloud_override=True
            ),
        ),
    ):
        await _ask_vlm_free("prompt", "b64", router=router3, max_tokens=4096, thinking=True)
    assert "temperature" not in (reqs3[0].inference_params or {})
    assert reqs3[0].allow_cloud is True


def test_cad_pipelines_have_no_hardcoded_model_names():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for rel in (
        "app/ai/cad_api_constructor/pipeline.py",
        "app/ai/cad_native/pipeline.py",
    ):
        src = (root / rel).read_text(encoding="utf-8").lower()
        for banned in ("nemochonk", "ling_3_2", "ling-3.2"):
            assert banned not in src, f"Hardcoded model token {banned!r} found in {rel}"


@pytest.mark.asyncio
async def test_openai_compatible_vision_prefer_greedy_matches_thinking():
    provider = OpenAICompatibleProvider(
        ProviderConfig(
            kind=ProviderKind.STRATA,
            base_url="http://localhost:8000/v1",
            api_key="test",
        )
    )
    req_think = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[ChatMessage(role="user", content="check")],
        images=["AAAA"],
        preferred_model="nemochonk-maya-m",
        thinking=True,
    )
    req_ocr = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[ChatMessage(role="user", content="check")],
        images=["AAAA"],
        preferred_model="nemochonk-maya-m",
        thinking=False,
    )

    mock_client = MagicMock()
    mock_client.post = AsyncMock(
        return_value=SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"message": {"content": "ok"}}], "usage": {}},
        )
    )
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=mock_client)
    client_cm.__aexit__ = AsyncMock(return_value=None)

    def fake_sampling(payload, *, provider, model, explicit_temp=False, prefer_greedy=False):
        payload["_saw_prefer_greedy"] = prefer_greedy

    with (
        patch("httpx.AsyncClient", return_value=client_cm),
        patch(
            "app.ai.providers.openai_compatible.apply_strata_recommended_sampling",
            side_effect=fake_sampling,
        ),
    ):
        await provider.vision(req_think, "nemochonk-maya-m")
        await provider.vision(req_ocr, "nemochonk-maya-m")

    p0 = mock_client.post.call_args_list[0].kwargs["json"]
    p1 = mock_client.post.call_args_list[1].kwargs["json"]
    assert p0["_saw_prefer_greedy"] is True
    assert p1["_saw_prefer_greedy"] is True


def test_convert_dwg_to_dxf_handles_missing_binary_and_conversion():
    sample_dwg = b"AC1032dummy" + b"\x00" * 600
    with (
        patch("app.services.dwg_convert.dwg2dxf_available", return_value=False),
        pytest.raises(DwgConversionError, match="недоступен"),
    ):
        convert_dwg_to_dxf(sample_dwg)

    def fake_run(cmd, **_kwargs):
        out_path = cmd[3]
        with open(out_path, "wb") as f:
            f.write(b"0\nSECTION\n2\nENTITIES\n" + b"0\n" * 40 + b"ENDSEC\n0\nEOF\n")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    with (
        patch("app.services.dwg_convert.dwg2dxf_available", return_value=True),
        patch("subprocess.run", side_effect=fake_run),
    ):
        dxf_bytes = convert_dwg_to_dxf(sample_dwg)

    assert b"SECTION" in dxf_bytes
