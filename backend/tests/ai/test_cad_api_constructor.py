"""Contract and security tests for the Hermes-style FreeCAD API constructor."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.ai.cad_api_constructor.builder import (
    CadApiScriptError,
    execute_cad_api_script,
)
from app.ai.cad_api_constructor.inspection import evaluate_brep_dimension_coverage


def test_revolve_steps_taper_threads_keyway_and_holes():
    code = """
```python
import math
cad.set_part(name="Шпиндель", material="Сталь 40Х", archetype="rotation")
L_total = 470.0
L_cone = 78.0
L_mid = 240.0 - 78.0
L_right = L_total - 240.0 - 18.0
outer = [
    (102.0, 27.0),
    (80.0, 123.0),
    (80.0, 90.0),
    {"d": 75.0, "l": 18.0, "thread": "M75x1,5", "pitch": 1.5},
    (72.0, L_right),
]
bore = [
    {"d": 56.55, "l": L_cone, "taper": "7:24", "expanding": False},
    (44.0, L_total - L_cone),
]
total = cad.revolve_steps(outer=outer, bore=bore)
assert abs(total - L_total) < 0.01, f"Expected {L_total}, got {total}"
cad.keyway(axial_start_mm=155.0, length_mm=85.0, width_mm=12.0, depth_mm=5.0)
cad.bolt_circle(count=2, pcd_mm=40.0, hole_diameter_mm=8.0, through=False, depth_mm=16.0, thread="M8")
cad.cross_hole(diameter_mm=9.0, axial_z_mm=300.0, count=1, through=True)
cad.thread(spec="M54,5x2", diameter_mm=54.5, length_mm=25.0, axial_start_mm=445.0, pitch_mm=2.0, internal=True)
```
"""
    res = execute_cad_api_script(code)
    assert res.ok
    assert res.candidate is not None
    kinds = [f.kind for f in res.candidate.features]
    assert kinds[0] == "revolve"
    assert "keyway" in kinds
    assert kinds.count("thread") >= 4  # M75x1,5 + 2x M8 + M54,5x2
    assert kinds.count("hole") == 3  # 2x axial M8 + 1x cross hole
    rev = res.candidate.features[0]
    assert rev.params["profile_points"][-1]["z"] == pytest.approx(470.0)
    # Taper 7:24 over 78 mm narrows 56.55 -> 33.8 mm (radius 28.275 -> 16.9)
    bore_pts = rev.params["bore_points"]
    assert bore_pts[0]["r"] == pytest.approx(56.55 / 2.0, abs=0.05)
    assert bore_pts[1]["r"] == pytest.approx((56.55 - 78.0 * 7.0 / 24.0) / 2.0, abs=0.05)


def test_prismatic_polygon_sketch_and_weldment_multi_body():
    code = """
cad.set_part(name="Кронштейн сварной", archetype="weldment")
cad.extrude_box(width_mm=120.0, height_mm=80.0, depth_mm=12.0, body_index=0)
cad.hole(diameter_mm=10.0, center_x_mm=20.0, center_y_mm=20.0, through=True, body_index=0)
cad.extrude_sketch(
    contour=[(0, 0), (60, 0), (60, 50), (15, 50), (0, 20)],
    depth_mm=10.0,
    body_index=1,
    placement={"position_mm": [30.0, 35.0, 12.0], "axis": [1, 0, 0], "angle_deg": 90.0},
)
cad.extrude_polygon(sides=6, depth_mm=14.0, across_flats_mm=24.0, bore_diameter_mm=12.0, body_index=2)
"""
    res = execute_cad_api_script(code)
    assert res.ok
    assert res.candidate is not None
    bases = [f for f in res.candidate.features if f.kind == "extrude"]
    assert len(bases) == 3
    assert bases[1].params["sketch_start"] == [0.0, 0.0]
    assert len(bases[2].params["sketch_profile"]) == 6
    assert bases[2].params["sketch_start"] != [0.0, 0.0]


def test_sheet_metal_and_honest_refusal():
    sm_res = execute_cad_api_script(
        "cad.sheet_metal_bend(flanges_mm=[20, 40, 20], turns=[1, 1], radius_mm=3, thickness_mm=2, width_mm=50)"
    )
    assert sm_res.ok
    assert sm_res.part_info["archetype"] == "sheet_metal"

    ref_res = execute_cad_api_script('cad.refuse("На чертеже только один вид без толщины")')
    assert not ref_res.ok
    assert ref_res.refused
    assert "толщины" in ref_res.refusal_reason


@pytest.mark.parametrize(
    "bad_code",
    [
        "import os\nos.system('id')",
        "__import__('os')",
        "open('/etc/passwd')",
        "eval('1+1')",
        "cad.__class__.__mro__",
        "for i in range(10000): pass",
        "x = 2 ** 100",
    ],
)
def test_ast_interpreter_blocks_unsafe_code(bad_code: str):
    with pytest.raises(CadApiScriptError):
        execute_cad_api_script(bad_code)


def test_brep_dimension_coverage_matches_labels():
    res = execute_cad_api_script(
        """
cad.revolve_steps(outer=[(102, 27), (80, 200), {"d": 75, "l": 18, "thread": "M75x1,5", "pitch": 1.5}], bore=[(44, 245)])
cad.keyway(axial_start_mm=50, length_mm=85, width_mm=12, depth_mm=5)
"""
    )
    assert res.candidate is not None
    kernel_report = {
        "bounds_mm": {"x": 102.0, "y": 102.0, "z": 245.0},
        "faces": [
            {"cylinder_diameter_mm": 102.0},
            {"cylinder_diameter_mm": 80.0},
            {"cylinder_diameter_mm": 44.0},
        ],
        "edges": [],
        "cosmetic_threads": [{"spec": "M75x1,5", "diameter_mm": 75.0, "length_mm": 18.0}],
    }
    cov = evaluate_brep_dimension_coverage(
        ["Ø102h6", "Ø80k6", "Ø44", "M75x1,5", "245", "85", "12", "Ø999"],
        res.candidate,
        kernel_report,
    )
    assert "Ø102h6" in cov["explained"]
    assert "M75x1,5" in cov["explained"]
    assert "Ø999" in cov["missing"]
    assert cov["share"] > 0.8


@pytest.mark.asyncio
async def test_spec_fragments_ask_retries_without_schema_on_finish_reason_length(monkeypatch):
    from PIL import Image

    from app.ai.cad_recognize import spec_fragments

    calls = []

    async def fake_run(req):
        calls.append(req)
        if len(calls) == 1:
            raise RuntimeError(
                "502 от strata: structured output was incomplete (finish_reason=length)"
            )
        return SimpleNamespace(
            text='{"labels": ["Ø102h6", "470"]}',
            model="strata_qwen4_35b_a3b",
            raw={},
            usage=SimpleNamespace(latency_ms=120, input_tokens=10, output_tokens=20),
        )

    monkeypatch.setattr(
        "app.ai.cad_recognize.spec_vectorize._first_vision_model",
        lambda _task: ("strata_qwen4_35b_a3b", True),
    )
    monkeypatch.setattr(
        "app.ai.cad_recognize.spec_vectorize._model_supports_thinking",
        lambda _m: True,
    )
    monkeypatch.setattr("app.ai.cad_process_log.record_cad_process_event", AsyncMock())

    router = SimpleNamespace(run=fake_run)
    img = Image.new("RGB", (64, 64), "white")
    out = await spec_fragments._ask(
        "Выпиши размеры",
        img,
        router=router,
        confidential=True,
        num_predict=1400,
        schema={"type": "object", "properties": {"labels": {"type": "array"}}},
        thinking=False,
    )
    assert out == {"labels": ["Ø102h6", "470"]}
    assert len(calls) == 2
    assert calls[0].metadata.get("json_schema") is not None
    assert calls[1].metadata == {}
    assert calls[1].max_output_tokens == 4096


def test_lifecycle_noops_and_multi_primitive_autofuse():
    code = """
cad.set_part(name="Проушина", archetype="prismatic")
cad.extrude_cylinder(diameter_mm=30.0, depth_mm=38.0, body_index=0)
cad.extrude_box(width_mm=56.0, height_mm=42.0, depth_mm=54.0, centered=True, body_index=0, placement={"position_mm": [0, 0, 38], "axis": [0, 0, 1], "angle_deg": 0})
cad.cut_box(width_mm=20.0, height_mm=44.0, depth_mm=30.0, position_mm=[0, 0, 62], centered=True, body_index=0)
cad.finalize()
cad.export("out.step")
cad.done()
"""
    res = execute_cad_api_script(code)
    assert res.ok
    assert res.candidate is not None
    booleans = [f for f in res.candidate.features if f.kind == "boolean"]
    assert len(booleans) == 2
    assert booleans[0].params["operation"] == "fuse"
    assert booleans[1].params["operation"] == "cut"
    base_bodies = [f.body_index for f in res.candidate.features if f.kind in ("revolve", "extrude")]
    assert len(base_bodies) == len(set(base_bodies))


def test_hole_on_plane_arc_points_and_bore_wall_validation():
    code = """
cad.extrude_box(width_mm=80.0, height_mm=50.0, depth_mm=90.0)
cad.hole(diameter_mm=12.0, center_x_mm=40.0, center_y_mm=45.0, through=False, depth_mm=20.0, on_plane="front")
"""
    res = execute_cad_api_script(code)
    assert res.ok
    assert res.candidate is not None
    hole_feat = next(f for f in res.candidate.features if f.kind == "hole")
    assert hole_feat.params["placement"]["origin"] == [40.0, 0.0, 45.0]
    assert hole_feat.params["placement"]["axis"] == [0.0, 1.0, 0.0]

    # High-step arc sampling (> 5000 AST ticks) succeeds cleanly
    arc_code = """
pts = [(0, 0), (90, 0), (90, 100)]
pts.extend(cad.arc_points(80, 90, 10, 0, 180, steps=24))
pts.extend(cad.arc_points(45, 55, 25, 0, -90, steps=24))
pts.extend(cad.arc_points(16, 14, 16, 90, 180, steps=24))
for i in range(180):
    _x = math.sin(i * 0.01)
cad.extrude_sketch(pts, depth_mm=3.0)
"""
    # Note: private assignment _x is blocked; use normal loop variable `v`
    arc_code = arc_code.replace("_x", "v")
    arc_res = execute_cad_api_script(arc_code)
    assert arc_res.ok

    # Bore diameter >= outer diameter raises clear diagnostic
    bad_bore = "cad.revolve_steps(outer=[(72, 30)], bore=[(75, 30)])"
    with pytest.raises(CadApiScriptError, match="wall thickness"):
        execute_cad_api_script(bad_bore)

    # Dict step alias d_start / start_diameter_mm works seamlessly with d_end
    taper_dict_res = execute_cad_api_script(
        'cad.revolve_steps(outer=[{"d_start": 102.0, "l": 78.0}, {"d": 80.0, "l": 122.0}], '
        'bore=[{"d_start": 56.55, "l": 70.0, "d_end": 36.1, "taper": "7:24"}, {"d": 44.0, "l": 130.0}])'
    )
    assert taper_dict_res.ok and taper_dict_res.candidate is not None


def test_clean_section_symbol_truncates_russian_prefix():
    from app.ai.cad_ir.sheet_from_solid import _clean_section_symbol

    assert _clean_section_symbol("Сечение Б-Б") == "Б"
    assert _clean_section_symbol("Разрез А-А") == "А"
    assert len(_clean_section_symbol("Сечение ДлинноеНазвание-1") or "") <= 8


def test_soft_asserts_recovers_prod_job_59ca6c57_and_clips_bore_monotonically():
    """Exact pattern from prod job 59ca6c57: early assert + bore longer than outer."""
    code = """
cad.set_part(name="Шпиндель", material="Сталь 55", scale="1:2", archetype="rotation")
L_total = 470.0
outer_steps = [
    (102.0, 78.0),
    (80.0, 72.0),
    (80.0, 90.0),
    (75.0, 3.0),
    (75.0, 18.0),
    (72.0, 26.0),
    (71.0, 20.0),
    (56.0, 15.0),
]
sum_L_outer = sum(l for _, l in outer_steps)
assert abs(sum_L_outer - L_total) < 0.5, f"Outer length mismatch: {sum_L_outer} vs {L_total}"

bore_steps = [
    (17.0, 150.0, 60.75),
    (44.0, 90.0),
    (50.0, 110.0),
    (54.5, 120.0),
]
cad.revolve_steps(outer=outer_steps, bore=bore_steps, bore_start_mm=0.0, bore_from="left")
cad.keyway(axial_start_mm=243.0, length_mm=85.0, width_mm=12.0, depth_mm=3.0)
cad.bolt_circle(count=2, pcd_mm=80.0, hole_diameter_mm=6.8, through=True, start_angle_deg=45.0, spacing_deg=90.0, thread="M8")
cad.fillet(size_mm=4.0, at_z_mm=240.0, diameter_mm=80.0)
cad.chamfer(radius_mm=1.0, at_z_mm=0.0, diameter_mm=102.0)
"""
    # Strict mode raises AssertionError to trigger Stage 3 repair loop
    with pytest.raises(
        CadApiScriptError, match=r"AssertionError: Outer length mismatch: 322\.0 vs 470\.0"
    ):
        execute_cad_api_script(code, soft_asserts=False)

    # Final fallback mode recovers cleanly without folding bore_pts backwards
    res = execute_cad_api_script(code, allow_trailing_recovery=True, soft_asserts=True)
    assert res.ok
    assert res.candidate is not None
    assert any("Outer length mismatch" in w for w in res.soft_warnings)
    assert any("длина расточки" in w for w in res.soft_warnings)
    rev = next(f for f in res.candidate.features if f.kind == "revolve")
    bore_pts = rev.params["bore_points"]
    assert len(bore_pts) >= 2
    for i in range(len(bore_pts) - 1):
        assert bore_pts[i]["z"] <= bore_pts[i + 1]["z"] + 1e-6
    assert bore_pts[-1]["z"] <= 322.1


def test_compat_spec_main_view_classifies_hollow_rotation_and_flange():
    from app.ai.cad_ir.sheet_from_solid import classify_part, plan_views

    spindle_code = """
cad.set_part(name="Шпиндель", archetype="rotation")
cad.revolve_steps(
    outer=[(102.0, 78.0), (80.0, 162.0), (72.0, 230.0)],
    bore=[(56.55, 80.0, 44.0), (44.0, 160.0), (50.0, 230.0)],
)
cad.keyway(axial_start_mm=100.0, length_mm=85.0, width_mm=12.0, depth_mm=3.0)
cad.bolt_circle(count=8, pcd_mm=80.0, hole_diameter_mm=6.0, through=True)
cad.fillet(radius_mm=2.0, at_z_mm=78.0, diameter_mm=80.0)
cad.fillet(size_mm=1.5, at_z_mm=240.0, diameter_mm=72.0)
"""
    res = execute_cad_api_script(spindle_code)
    assert res.ok
    spec = res.compatibility_spec
    assert spec is not None
    mv = spec["main_view"]
    assert mv["type"] == "rotation"
    assert len(mv["outer"]) == 3
    assert len(mv["bore"]) == 3
    assert mv["circular_hole_patterns"][0]["count"] == 8
    assert classify_part(spec, {}) == "hollow_rotation"
    planned = plan_views("hollow_rotation", spec)
    assert any(v["kind"] == "section" and v.get("section_symbol") for v in planned)
    assert any(v["kind"] == "side" for v in planned)

    flange_code = """
cad.set_part(name="Фланец")
cad.extrude_cylinder(diameter_mm=560.0, depth_mm=20.0, bore_diameter_mm=200.0)
cad.bolt_circle(count=12, pcd_mm=480.0, hole_diameter_mm=22.0, through=True)
"""
    flange_res = execute_cad_api_script(flange_code)
    assert flange_res.ok
    assert flange_res.compatibility_spec is not None
    assert classify_part(flange_res.compatibility_spec, {}) == "flange"


@pytest.mark.asyncio
async def test_binary_compile_with_isolation_bounds_calls_on_24_holes(monkeypatch):
    from app.ai.cad_api_constructor.pipeline import _compile_with_isolation
    from app.services import cad_kernel

    code = """
cad.revolve_steps(outer=[(102.0, 78.0), (80.0, 200.0)], bore=[(40.0, 278.0)])
cad.bolt_circle(count=23, pcd_mm=80.0, hole_diameter_mm=4.0, through=True)
cad.pocket(profile="rectangle", width_mm=10.0, height_mm=10.0, depth_mm=5.0)
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None

    calls = 0

    async def _fake_compile(cand, **_kwargs):
        nonlocal calls
        calls += 1
        if any(f.kind == "pocket" for f in cand.features):
            raise cad_kernel.CadKernelRejected("pocket rejected")
        return {"ok": True, "count": len(cand.features)}

    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    art, kept_cand, dropped = await _compile_with_isolation(res.candidate)
    assert art["ok"] is True
    assert len(dropped) == 1 and "pocket" in dropped[0]
    assert len(kept_cand.features) == 24  # 1 revolve + 23 holes
    # Initial full compile + base compile + binary search <= 13 calls total (vs 26 linear!)
    assert calls <= 13


@pytest.mark.asyncio
async def test_kernel_unavailable_skips_vlm_repair_turns(monkeypatch):
    import numpy as np

    from app.ai.cad_api_constructor import pipeline
    from app.services import cad_kernel

    vlm_calls: list[str] = []

    async def _fake_ask(prompt: str, _img: str, **_kwargs) -> str:
        vlm_calls.append(prompt[:40])
        if "Синтез" in prompt or "CadBuilder" in prompt:
            return "```python\ncad.revolve_steps(outer=[(80, 100), (60, 50)])\n```"
        return "SHEET_ROTATION_NEEDED: NONE\nØ80, 100, Ø60, 50"

    async def _fake_compile(_cand, **_kwargs):
        raise cad_kernel.CadKernelUnavailable("cad-kernel недоступен: ReadTimeout")

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)

    # Patch asyncio.sleep so retry delay is instant in unit test
    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(pipeline.asyncio, "sleep", _fast_sleep)

    img = np.full((120, 160), 255, dtype=np.uint8)
    result = await pipeline.run_cad_api_pipeline(img, router=object(), enable_visual_audit=False)
    assert not result.ok
    assert "ReadTimeout" in result.reason
    # ZERO VLM repair turns on kernel timeout!
    assert result.turns == 1
    assert not any("Предыдущий скрипт" in c for c in vlm_calls)


def test_rotation_body_flange_protection_milling_and_full_pmi():
    from app.ai.cad_api_constructor.builder import rebuild_compat_spec_from_result
    from app.ai.cad_api_constructor.pipeline import _extract_labels_from_notes

    code = """
cad.set_part(
    name="Шпиндель",
    designation="V-10",
    material="Сталь 55 ГОСТ 1050-2013",
    scale="1:2",
    archetype="rotation",
    default_roughness="Ra 6,3",
)
cad.revolve_steps(
    outer=[
        {"d": 102.0, "l": 14.0, "tolerance": "h6(-0,022)", "roughness": "Ra 1,6"},
        {"d": 98.0, "l": 13.0},
        {"d": 80.0, "l": 344.0, "tolerance": "js6(±0,0095)", "roughness": "Ra 0,80"},
        {"d": 72.0, "l": 6.0},
        {"d": 75.0, "l": 18.0, "thread": "M75x1,5", "pitch": 1.5},
        {"d": 72.0, "l": 75.0, "tolerance": "h6(-0,019)", "roughness": "Ra 1,6"},
    ],
    bore=[
        {"d": 56.55, "l": 78.0, "taper": "7:24", "expanding": False, "roughness": "Ra 0,80"},
        {"d": 51.0, "l": 72.0},
        {"d": 44.0, "l": 50.0, "tolerance": "H7(+0,025)"},
        {"d": 51.0, "l": 152.0},
        {"d": 50.0, "l": 43.0, "tolerance": "H7(+0,025)"},
        {"d": 56.0, "l": 50.0},
        {"d": 55.0, "l": 25.0, "thread": "M54,5x2", "pitch": 2.0},
    ],
)
# Flange bolt circle with through=True MUST NOT gouge the narrower Ø80 shaft
cad.bolt_circle(count=2, pcd_mm=80.0, hole_diameter_mm=6.8, through=True, from_face="zmax", thread="M8")
# Inclined oil holes 8xØ1 at 45 deg
cad.bolt_circle(count=8, pcd_mm=65.0, hole_diameter_mm=1.0, through=True, from_face="zmin", inclination_deg=45.0, radial_direction="outward")
cad.woodruff_keyway(axial_center_mm=100.0, width_mm=6.0, depth_mm=3.5, cutter_radius_mm=10.0)
cad.face_groove(outer_diameter_mm=90.0, inner_diameter_mm=70.0, depth_mm=2.0, from_face="zmin")
cad.flats(axial_start_mm=400.0, length_mm=20.0, across_flats_mm=64.0, count=2)
cad.add_datum("Д", target="шейка Ø80js6")
cad.add_gdt("↗", 0.008, datum="Д", target="конус 7:24")
cad.add_hardness("HRC 58...62", target="шейка Ø80")
cad.set_technical_requirements(["1. Т.О. 28...32 HRC.", "2. Острые кромки притупить."])
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    # Verify flange bolt circle holes were bounded to the Ø102/Ø98 flange (length ~27mm), not 470mm!
    placed_flange_holes = [
        f for f in res.candidate.features if f.kind == "hole" and f.params.get("placement")
    ]
    assert len(placed_flange_holes) == 2
    assert placed_flange_holes[0].params["through"] is False
    assert 26.0 <= placed_flange_holes[0].params["depth_mm"] <= 30.0
    # Verify inclined holes emitted axis='inclined'
    inclined = [
        f for f in res.candidate.features if f.kind == "hole" and f.params.get("axis") == "inclined"
    ]
    assert len(inclined) == 8
    # Verify PMI and compat_spec carry tolerances, roughness, annotations, and technical_requirements
    assert res.pmi["default_roughness"] == "Ra 6,3"
    assert len(res.pmi["technical_requirements"]) == 2
    assert len(res.pmi["gdt"]) == 1
    assert len(res.pmi["hardness"]) == 1
    spec = res.compatibility_spec
    assert spec is not None
    assert spec["main_view"]["outer"][0]["tolerance"] == "h6(-0,022)"
    assert spec["main_view"]["bore"][2]["tolerance"] == "H7(+0,025)"
    assert spec["technical_requirements"] == ["1. Т.О. 28...32 HRC.", "2. Острые кромки притупить."]
    assert any(a["kind"] == "datum" and a["symbol"] == "Д" for a in spec["annotations"])
    # Verify rebuild_compat_spec_from_result drops removed keyways cleanly
    rebuilt = rebuild_compat_spec_from_result(res, res.candidate)
    assert rebuilt is not None

    # Verify _extract_labels_from_notes strips GOST/tolerance noise and keeps 470
    noisy = "Сталь 55 ГОСТ 1050-2013, Т.О. 28...32 HRC, Ø102h6(-0,022), Ø80js6(±0,0095), 1:2, 1. Текст, 470"
    labels = _extract_labels_from_notes(noisy)
    assert "470" in labels
    assert "1050" not in labels
    assert "2013" not in labels
    assert "0,022" not in labels


def test_extract_python_code_handles_think_unclosed_fence_and_unicode_prose() -> None:
    from app.ai.cad_api_constructor.builder import extract_python_code

    raw = (
        "<think>step 1 → step 2\n```python\nx = 1\n```</think>\n"
        "Анализ детали: диаметр Ø16 → фланец Ø29.\n"
        "```python\n"
        "cad.set_part(name='Втулка')\n"
        "cad.revolve_steps(outer=[(16, 20)], bore=[(8, 20)])\n"
    )
    extracted = extract_python_code(raw)
    assert "→" not in extracted
    assert extracted.startswith("cad.set_part")
    assert "cad.revolve_steps" in extracted

    raw_no_fence = (
        "Проверка: Ø16 → Ø29\ncad.set_part(name='Втулка')\ncad.revolve_steps(outer=[(16, 20)])"
    )
    extracted_nf = extract_python_code(raw_no_fence)
    assert extracted_nf.startswith("cad.set_part")


def test_woodruff_keyway_rotates_around_radial_axis() -> None:
    code = """
cad.set_part(name="Вал")
cad.revolve_steps(outer=[(20, 60)])
cad.woodruff_keyway(axial_center_mm=30.0, width_mm=4.0, depth_mm=3.5, cutter_radius_mm=6.5, angle_deg=0.0)
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    cut_feats = [f for f in res.candidate.features if f.kind == "revolve" and f.body_index >= 32]
    assert len(cut_feats) == 1
    pl = cut_feats[0].params["placement"]
    assert pl["axis"] == [1.0, 0.0, 0.0]
    assert pl["angle_deg"] == 90.0
    # Center lies at r_shaft - depth + r_cut = 10 - 3.5 + 6.5 = 13.0 on +X;
    # rotating +Z by +90 deg around +X points cylinder along -Y, so start y = +w/2 = +2.0
    # extrudes symmetrically across y in [-2.0, +2.0].
    assert pl["position_mm"] == [13.0, 2.0, 30.0]


def test_boss_flange_on_revolve_updates_flange_protection_for_bolt_circle() -> None:
    code = """
cad.set_part(name="Втулка с фланцем")
cad.revolve_steps(outer=[(16, 20)], bore=[(10, 20)])
cad.boss(profile="circle", diameter_mm=29.0, depth_mm=2.0, axial_start_mm=16.0)
cad.bolt_circle(count=4, pcd_mm=22.0, hole_diameter_mm=3.5, through=True, from_face="zmax")
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    placed_holes = [
        f for f in res.candidate.features if f.kind == "hole" and f.params.get("placement")
    ]
    assert len(placed_holes) == 4
    # Holes must be bounded to the boss flange z=16..18 (depth ~3.0 with +/-0.5 margin), not full 20 mm
    assert placed_holes[0].params["through"] is False
    assert 2.5 <= placed_holes[0].params["depth_mm"] <= 3.5


def test_coverage_counts_placed_pcd_cross_hole_spacings_and_masks_taper_ratio() -> None:
    from app.ai.cad_api_constructor.inspection import evaluate_brep_dimension_coverage
    from app.ai.cad_api_constructor.pipeline import _extract_labels_from_notes

    code = """
cad.set_part(name="Шпиндель")
cad.revolve_steps(outer=[(102, 14), (80, 356), (72, 100)], bore=[(44, 470)])
cad.bolt_circle(count=2, pcd_mm=80.0, hole_diameter_mm=6.8, through=True, from_face="zmin")
cad.cross_hole(diameter_mm=14.0, axial_z_mm=430.0, count=1)
cad.cross_hole(diameter_mm=10.0, axial_z_mm=455.0, count=1, counterbore_diameter_mm=24.0, counterbore_depth_mm=3.0)
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    notes = "Конус 7:24, Ø80, Ø14, Ø10, Ø24, 15, 25, 470"
    labels = _extract_labels_from_notes(notes)
    assert "7" not in labels
    assert "24" not in labels or "Ø24" in labels
    cov = evaluate_brep_dimension_coverage(
        labels,
        res.candidate,
        {"bounds_mm": {"x": 102.0, "y": 102.0, "z": 470.0}, "cylinders": [], "threads": []},
    )
    assert cov["missing"] == []
    assert cov["share"] == 1.0


def test_internal_keyway_gear_teeth_and_splines_emit_valid_features() -> None:
    code = """
cad.set_part(name="Колесо зубчатое", material="Сталь 45")
cad.revolve_steps(outer=[(78, 34), (50, 20)], bore=[(30, 54)])
cad.internal_keyway(width_mm=8.0, bore_height_mm=33.3)
cad.gear_teeth(module_mm=3.0, teeth=24, width_mm=34.0, axial_start_mm=0.0, pitch_diameter_mm=72.0, tip_diameter_mm=78.0)
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    kw = [f for f in res.candidate.features if f.kind == "keyway"]
    assert len(kw) == 1
    assert kw[0].params["internal"] is True
    assert kw[0].params["end_type"] == "open"
    assert abs(kw[0].params["depth_mm"] - 3.3) < 1e-3
    assert 33.3 in res.extra_linear_dims
    assert 72.0 in res.extra_diam_dims
    cut_booleans = [
        f
        for f in res.candidate.features
        if f.kind == "boolean" and f.params.get("operation") == "cut"
    ]
    assert len(cut_booleans) == 2

    spline_code = """
cad.set_part(name="Вал шлицевой")
cad.revolve_steps(outer=[(30, 40), (28, 60), (30, 40)])
cad.splines(count=6, inner_diameter_mm=23.0, outer_diameter_mm=28.0, width_mm=6.0, axial_start_mm=40.0, length_mm=60.0)
"""
    s_res = execute_cad_api_script(spline_code)
    assert s_res.ok and s_res.candidate is not None
    assert 23.0 in s_res.extra_diam_dims and 28.0 in s_res.extra_diam_dims
    s_cuts = [
        f
        for f in s_res.candidate.features
        if f.kind == "boolean" and f.params.get("operation") == "cut"
    ]
    assert len(s_cuts) == 2


def test_extract_labels_filters_tt_prose_and_iso_grades_but_keeps_dimensions() -> None:
    from app.ai.cad_api_constructor.pipeline import _extract_labels_from_notes

    notes = (
        "4. Линейные размеры: 470, 240, 150, 27, 85, 50\n"
        "4. Допуск на радиальное биение конического отверстия 7:24 у торца 0,008 мм, "
        "на длине 300 мм от торца шпинделя 0,01 мм\n"
        "5. Неуказанные предельные отклонения размеров H14, h14, ± IT14/2.\n"
        "1. 260...285 HB. Ra 6,3. Г(4:1)\n"
    )
    labels = _extract_labels_from_notes(notes)
    assert "470" in labels and "240" in labels and "150" in labels
    assert "300" not in labels
    assert "14" not in labels
    assert "260" not in labels and "285" not in labels
    assert "6,3" not in labels


def test_geometry_expanded_dimension_entity_not_double_drawn_in_svg_or_png() -> None:
    from app.ai.cad_ir.png_render import draw_text_entities, rasterize_entities
    from app.ai.cad_ir.schema import CadIR, DimensionEntity, Point, SourceInfo
    from app.ai.cad_ir.svg_render import render_ir_to_svg

    dim = DimensionEntity(
        p1=Point(x=10, y=20),
        p2=Point(x=90, y=20),
        text="470",
        value_mm=470.0,
        geometry_expanded=True,
    )
    ir = CadIR(source=SourceInfo(image_width=120, image_height=60), entities=[dim])
    svg = render_ir_to_svg(ir).decode("utf-8")
    assert "470" not in svg
    canvas = rasterize_entities(ir.entities, 120, 60)
    assert draw_text_entities(canvas, ir.entities) == 0


def test_sheet_frame_entities_renders_tt_and_default_roughness() -> None:
    from app.ai.cad_ir.schema import TextEntity
    from app.ai.cad_recognize.spec_vectorize import _sheet_frame_entities

    ents = _sheet_frame_entities(
        420.0,
        297.0,
        4.0,
        {
            "part": "Шпиндель",
            "default_roughness": "Ra 6,3",
            "technical_requirements": ["1. Т.О. 28...32 HRC.", "2. Острые кромки притупить."],
        },
        "1:2",
    )
    texts = [e.text for e in ents if isinstance(e, TextEntity)]
    assert any("Технические требования" in t for t in texts)
    assert any("1. Т.О. 28...32 HRC." in t for t in texts)
    assert any("Ra 6,3 (✓)" in t for t in texts)


def test_intersect_view_and_cut_prism_emit_polygon_mm() -> None:
    code = """
cad.extrude_box(width_mm=100, height_mm=80, depth_mm=60)
cad.intersect_view("y", [(0, 0), (100, 0), (80, 60), (0, 60)])
cad.cut_prism("z", [(10, 10), (40, 10), (40, 30), (10, 30)], range_mm=(0, 30))
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    inter = next(f for f in res.candidate.features if f.kind == "intersect")
    cutp = next(f for f in res.candidate.features if f.kind == "cut_prism")
    assert "polygon_mm" in inter.params and "outline" not in inter.params
    assert "polygon_mm" in cutp.params and "outline" not in cutp.params


def test_coverage_does_not_mix_degrees_into_mm_and_flags_floating_thread() -> None:
    code = """
cad.revolve_steps(outer=[(30, 8), (28, 11), (25, 16), (28, 16), (20, 84)], bore=[(15, 135)])
cad.thread("M36x2", diameter_mm=36.0, length_mm=16.0, axial_start_mm=19.0, pitch_mm=2.0, internal=False)
cad.cross_hole(diameter_mm=12.0, axial_z_mm=4.0, count=2, angle_deg=90.0)
cad.cross_hole(diameter_mm=15.0, axial_z_mm=16.0, count=1, angle_deg=50.0)
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    assert any("M36x2" in w for w in res.soft_warnings)
    cov = evaluate_brep_dimension_coverage(
        ["215", "R220", "105", "M36x2", "50°", "Ø30", "135"],
        res.candidate,
        {
            "bounds_mm": {"x": 30.0, "y": 30.0, "z": 135.0},
            "faces": [{"cylinder_diameter_mm": 30.0}],
            "cosmetic_threads": [{"spec": "M36x2", "diameter_mm": 36.0, "length_mm": 16.0}],
        },
    )
    # 270 - 50 = 220 deg must NOT explain linear 215 mm or R220; 135-35=100 must NOT explain 105;
    # floating M36x2 over Ø28 must remain missing.
    assert "215" in cov["missing"]
    assert "R220" in cov["missing"]
    assert "105" in cov["missing"]
    assert "M36x2" in cov["missing"]
    assert "Ø30" in cov["explained"]
    assert "135" in cov["explained"]


def test_cross_hole_counterbore_missing_depth_raises_and_redundant_inner_ignored() -> None:
    bad_code = """
cad.revolve_steps(outer=[(40, 60)], bore=[(20, 60)])
cad.cross_hole(diameter_mm=10.0, axial_z_mm=30.0, counterbore_diameter_mm=16.0)
"""
    with pytest.raises(CadApiScriptError, match="counterbore_depth_mm"):
        execute_cad_api_script(bad_code)

    redundant_inner = """
cad.revolve_steps(outer=[(40, 60)], bore=[(20, 60)])
cad.cross_hole(diameter_mm=10.0, axial_z_mm=30.0, inner_counterbore_diameter_mm=10.0)
"""
    res = execute_cad_api_script(redundant_inner)
    assert res.ok and res.candidate is not None


def test_cad_thinking_enabled_respects_config_and_routing(monkeypatch) -> None:
    from app.ai import task_routing
    from app.ai.cad_api_constructor.pipeline import _cad_thinking_enabled
    from app.api import ai_settings

    monkeypatch.setattr(ai_settings, "get_ai_config", lambda: SimpleNamespace(cad_thinking=None))
    monkeypatch.setattr(
        task_routing,
        "get_routing_for",
        lambda _task: SimpleNamespace(primary="strata_qwen4_35b_a3b", thinking=True),
    )
    assert _cad_thinking_enabled() is True

    monkeypatch.setattr(ai_settings, "get_ai_config", lambda: SimpleNamespace(cad_thinking=False))
    assert _cad_thinking_enabled() is False

    monkeypatch.setattr(ai_settings, "get_ai_config", lambda: SimpleNamespace(cad_thinking=None))
    monkeypatch.setattr(
        task_routing,
        "get_routing_for",
        lambda _task: SimpleNamespace(primary="strata_qwen4_35b_a3b", thinking=None),
    )
    assert _cad_thinking_enabled() is True


def test_estimate_expected_volume_from_mass_and_material() -> None:
    from app.ai.cad_api_constructor.pipeline import _estimate_expected_volume_mm3

    mass, vol, mat = _estimate_expected_volume_mm3(
        {"material": "СЧ18 (ГОСТ 1412-70)", "mass_kg": 2.2}, ""
    )
    assert mass == pytest.approx(2.2)
    assert vol == pytest.approx(2.2 * 1_000_000.0 / 7.2, rel=0.01)
    assert "СЧ18" in mat

    # Fallback parsing mass from notes text when part_info omits mass_kg
    mass2, vol2, _ = _estimate_expected_volume_mm3(
        {"material": "Сталь 45"}, "Штамп: масса 1,5 кг, масштаб 1:1"
    )
    assert mass2 == pytest.approx(1.5)
    assert vol2 == pytest.approx(1.5 * 1_000_000.0 / 7.85, rel=0.01)


def test_analyze_sheet_regions_detects_multiview_crops() -> None:
    import numpy as np
    from PIL import Image

    from app.ai.cad_api_constructor.pipeline import _analyze_sheet_regions_and_geometry

    # Synthetic 1400x1000 sheet with two thick-outlined views
    arr = np.full((1000, 1400), 255, dtype=np.uint8)
    # View 1 (left)
    arr[120:480, 120:130] = 0
    arr[120:480, 540:550] = 0
    arr[120:130, 120:550] = 0
    arr[470:480, 120:550] = 0
    # View 2 (right)
    arr[140:460, 760:770] = 0
    arr[140:460, 1180:1190] = 0
    arr[140:150, 760:1190] = 0
    arr[450:460, 760:1190] = 0

    pil = Image.fromarray(arr).convert("RGB")
    out = _analyze_sheet_regions_and_geometry(arr, pil)
    assert len(out["regions"]) >= 2
    assert len(out["zones"]) >= 3
    assert "ГЕОМЕТРИЧЕСКИЙ АНАЛИЗ ВИДОВ ЛИСТА" in out["geometry_hint"]


def test_csg_cylinder_directions_and_prism_planes() -> None:
    code = """
cad.cylinder(diameter_mm=40, height_mm=100, base=(0, 0, 0), direction=(1, 0, 0), op="add")
cad.cylinder(diameter_mm=20, height_mm=50, base=(10, 0, 0), direction=(0, 0, -1), op="add")
cad.prism(points=[(0, 0), (30, 0), (30, 20), (0, 20)], depth_mm=10, plane="XY", offset_mm=5, centered=True, op="add")
cad.prism(points=[(0, 0), (30, 0), (30, 20), (0, 20)], depth_mm=12, plane="YZ", offset_mm=10, centered=True, op="add")
cad.prism(points=[(0, 0), (30, 0), (30, 20), (0, 20)], depth_mm=14, plane="XZ", offset_mm=8, centered=True, op="add")
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    bases = [f for f in res.candidate.features if f.kind in ("revolve", "extrude")]
    assert len(bases) == 5

    # cylinder along +X: +Z -> +X is +90° around +Y
    pl0 = bases[0].params["placement"]
    assert pl0["axis"] == pytest.approx([0.0, 1.0, 0.0], abs=1e-5)
    assert pl0["angle_deg"] == pytest.approx(90.0, abs=1e-4)

    # cylinder along -Z: 180° around +X
    pl1 = bases[1].params["placement"]
    assert pl1["axis"] == pytest.approx([1.0, 0.0, 0.0], abs=1e-5)
    assert pl1["angle_deg"] == pytest.approx(180.0, abs=1e-4)

    # prism XY centered: normal +Z, offset 5 - 10/2 = 0
    pl_xy = bases[2].params["placement"]
    assert pl_xy["axis"] == pytest.approx([0.0, 0.0, 1.0], abs=1e-5)
    assert pl_xy["angle_deg"] == pytest.approx(0.0, abs=1e-4)
    assert pl_xy["position_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-5)

    # prism YZ centered: normal +X, offset 10 - 12/2 = 4, axis = (1,1,1)/sqrt(3), angle = 120
    pl_yz = bases[3].params["placement"]
    inv_s3 = 1.0 / (3.0**0.5)
    assert pl_yz["axis"] == pytest.approx([inv_s3, inv_s3, inv_s3], abs=1e-4)
    assert pl_yz["angle_deg"] == pytest.approx(120.0, abs=1e-4)
    assert pl_yz["position_mm"] == pytest.approx([4.0, 0.0, 0.0], abs=1e-5)

    # prism XZ centered: normal -Y, offset 8 - (-1)*14/2 = 15, axis = [1,0,0], angle = 90
    pl_xz = bases[4].params["placement"]
    assert pl_xz["axis"] == pytest.approx([1.0, 0.0, 0.0], abs=1e-5)
    assert pl_xz["angle_deg"] == pytest.approx(90.0, abs=1e-4)
    assert pl_xz["position_mm"] == pytest.approx([0.0, 15.0, 0.0], abs=1e-5)


def test_cut_before_base_raises_error() -> None:
    with pytest.raises(CadApiScriptError, match="до создания тела"):
        execute_cad_api_script(
            'cad.cylinder(diameter_mm=20, height_mm=40, base=(0,0,0), direction=(0,0,1), op="cut")'
        )
    with pytest.raises(CadApiScriptError, match="до создания тела"):
        execute_cad_api_script("cad.cut_box(width_mm=10, height_mm=10, depth_mm=10)")


def test_ordering_guard_for_local_features_after_fuse() -> None:
    # Hole after fuse raises actionable error suggesting op='cut'
    bad_code = """
cad.extrude_box(width_mm=100, height_mm=100, depth_mm=10)
cad.extrude_box(width_mm=100, height_mm=100, depth_mm=10, placement={"position_mm":[0,0,10],"axis":[0,0,1],"angle_deg":0})
cad.hole(diameter_mm=20, center_x_mm=50, center_y_mm=50, through=True)
"""
    with pytest.raises(CadApiScriptError, match="op='cut'"):
        execute_cad_api_script(bad_code)

    # In soft_mode, the hole is skipped and recorded in soft_warnings
    soft_res = execute_cad_api_script(bad_code, soft_asserts=True)
    assert soft_res.ok and soft_res.candidate is not None
    assert not any(f.kind == "hole" for f in soft_res.candidate.features)
    assert any("hole" in w for w in soft_res.soft_warnings)

    # Hole BEFORE fuse succeeds
    ok_before = """
cad.extrude_box(width_mm=100, height_mm=100, depth_mm=10)
cad.hole(diameter_mm=20, center_x_mm=50, center_y_mm=50, through=True)
cad.extrude_box(width_mm=50, height_mm=50, depth_mm=10, placement={"position_mm":[0,0,10],"axis":[0,0,1],"angle_deg":0})
"""
    assert execute_cad_api_script(ok_before).ok

    # Thread AFTER fuse succeeds
    ok_thread = """
cad.cylinder(diameter_mm=30, height_mm=40, op="add")
cad.cylinder(diameter_mm=20, height_mm=30, base=(0,0,40), op="add")
cad.thread(spec="M20x1.5", diameter_mm=20, length_mm=20, axial_start_mm=40, pitch_mm=1.5)
"""
    assert execute_cad_api_script(ok_thread).ok


def test_pure_csg_script_preserves_boolean_order_and_compat_spec() -> None:
    code = """
cad.set_part(name="Корпус", material="СЧ18", archetype="prismatic")
cad.box(size_x_mm=80, size_y_mm=60, size_z_mm=20, base=(0, 0, 0), centered=True, op="add")
cad.cylinder(diameter_mm=40, height_mm=50, base=(0, 0, 0), direction=(0, 0, 1), op="add")
cad.cylinder(diameter_mm=20, height_mm=80, base=(0, 0, -20), direction=(0, 0, 1), op="cut")
"""
    res = execute_cad_api_script(code)
    assert res.ok and res.candidate is not None
    booleans = [f for f in res.candidate.features if f.kind == "boolean"]
    assert [b.params["operation"] for b in booleans] == ["fuse", "cut"]
    assert res.compatibility_spec is not None


def test_vlm_labels_exclude_pixel_geometry_and_split_newlines() -> None:
    from app.ai.cad_api_constructor.pipeline import _collect_vlm_labels, _extract_labels_from_notes

    labels = _extract_labels_from_notes("Диаметры: Ø80\nM8\n2 отв. Ø12\nL=135")
    assert "Ø80" in labels
    assert "M8" in labels
    assert not any("\n" in tok for tok in labels)

    # Pixel coordinates in OpenCV geometry_hint must not be passed to _collect_vlm_labels
    vlm_only = _collect_vlm_labels(["Ø30, Ø20, 135"])
    assert "1654" not in vlm_only and "2412" not in vlm_only
    assert "Ø30" in vlm_only and "135" in vlm_only


def test_prompts_have_no_detal_126_overfit_literals() -> None:
    from app.ai.cad_api_constructor import pipeline

    prompts = [
        pipeline._ROTATED_READ_PROMPT,
        pipeline._ZONE_READ_PROMPT,
        pipeline._CAD_API_CHEATSHEET,
        pipeline._SYNTHESIS_PROMPT,
        pipeline._REPAIR_PROMPT,
        pipeline._AUDIT_PROMPT,
    ]
    banned = (
        "102",
        "56.55",
        "56,55",
        "470",
        "240",
        "150",
        "27 внутри",
        "0,008",
        "0.008",
        "58...62",
        "44H7",
        '"d": 44',
        "Ø80js6",
        "80js6",
    )
    combined = "\n".join(prompts)
    found = [lit for lit in banned if lit in combined]
    assert not found, f"Found detal_126 overfit literals in prompts: {found}"


def test_ast_evaluator_actionable_error_hints() -> None:
    with pytest.raises(CadApiScriptError) as exc_pl:
        execute_cad_api_script("cad.Placement([0,0,0])")
    msg_pl = str(exc_pl.value)
    assert "placement=" in msg_pl
    assert "cad.cylinder" in msg_pl

    with pytest.raises(CadApiScriptError) as exc_kw:
        execute_cad_api_script("cad.keyway(foo=1)")
    assert "axial_start_mm" in str(exc_kw.value)


@pytest.mark.asyncio
async def test_pipeline_degraded_flag_and_digitization_type_hint(monkeypatch) -> None:
    import numpy as np

    from app.ai.cad_api_constructor import pipeline
    from app.services import cad_kernel

    captured_prompts: list[str] = []

    async def _fake_ask(prompt: str, image_b64: str, **kwargs):
        captured_prompts.append(prompt)
        if "повёрнутый на 90°" in prompt:
            return "SHEET_ROTATION_NEEDED: NONE\nØ30\n50"
        if "фрагмент технического чертежа" in prompt:
            return "Корпус, Ø30, длина 50"
        # Trigger soft_asserts on final attempt (attempt 3) via an intentional AssertionError
        return (
            "```python\n"
            'cad.set_part(name="Корпус")\n'
            "assert 1 == 2, 'bad chain'\n"
            "cad.box(size_x_mm=50, size_y_mm=40, size_z_mm=30, op='add')\n"
            "```"
        )

    async def _fake_compile(candidate, **kwargs):
        return SimpleNamespace(
            step=b"STEP",
            iges=b"IGES",
            stl=b"STL",
            topology={},
            report={
                "bounds_mm": {"x": 50.0, "y": 40.0, "z": 30.0},
                "volume_mm3": 60000.0,
                "bodies": [{"index": 0}],
                "faces": [],
                "warnings": [],
            },
        )

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))

    res = await pipeline.run_cad_api_pipeline(
        np.full((400, 600), 255, dtype=np.uint8),
        digitization_type="arbitrary_mechanical_part",
        enable_visual_audit=False,
        budget_s=300.0,
    )
    assert res.ok is True
    assert res.degraded is True
    assert res.review_reasons
    assert any("корпусная / литая / призматическая" in p for p in captured_prompts)


def test_compute_hard_discrepancies_per_axis_envelope_checks() -> None:
    from app.ai.cad_api_constructor.pipeline import compute_hard_discrepancies

    # 1. Catches cubic D x D x D extrusion reusing diameter as axial depth
    cube_disc = compute_hard_discrepancies(
        {"bounds_mm": [200.0, 199.9, 200.0], "diameters_mm": [200.0, 110.0], "volume_mm3": 3e6},
        {"explained": ["Ø200", "Ø110", "80"], "missing": []},
        extracted_labels=["Ø200", "Ø110", "80"],
        part_info=None,
        merged_notes="Фланец Ø200, Ø110, ширина 80",
    )
    assert any("ОШИБОЧНАЯ ГЛУБИНА/ШИРИНА РАВНА ДИАМЕТРУ" in d for d in cube_disc)

    # Sphere part is exempt from cubic diameter-as-depth false positive
    sphere_disc = compute_hard_discrepancies(
        {"bounds_mm": [200.0, 200.0, 200.0], "diameters_mm": [200.0], "volume_mm3": 4e6},
        {"explained": ["SØ200", "80"], "missing": []},
        extracted_labels=["SØ200", "Ø200", "80"],
        part_info=None,
        merged_notes="Сфера SØ200, 80",
    )
    assert not any("ОШИБОЧНАЯ ГЛУБИНА/ШИРИНА РАВНА ДИАМЕТРУ" in d for d in sphere_disc)

    # 2. Catches unexplained axis extent (137 mm not in labels or combinations)
    unexplained_disc = compute_hard_discrepancies(
        {"bounds_mm": [200.0, 80.0, 137.0], "diameters_mm": [200.0], "volume_mm3": 1e6},
        {"explained": ["Ø200", "80"], "missing": []},
        extracted_labels=["Ø200", "80"],
        part_info=None,
        merged_notes="Корпус Ø200, 80",
    )
    assert any(
        "ГАБАРИТ ОСИ НЕ ПОДТВЕРЖДЁН РАЗМЕРАМИ ЛИСТА" in d and "137" in d for d in unexplained_disc
    )

    # 3. Passes valid rounded-lug / chain part (150 + 2*R25 = 200, 30 + 50 = 80)
    ok_disc = compute_hard_discrepancies(
        {"bounds_mm": [200.0, 80.0, 50.0], "diameters_mm": [50.0], "volume_mm3": 5e5},
        {"explained": ["150", "R25", "30", "50"], "missing": []},
        extracted_labels=["150", "R25", "30", "50"],
        part_info=None,
        merged_notes="Планка 150, R25, 30, 50",
    )
    assert ok_disc == []


@pytest.mark.asyncio
async def test_cad_api_note_assumption_populates_provenance_and_degrades_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np

    from app.ai.cad_api_constructor import pipeline
    from app.services import cad_kernel

    code = """
cad.set_part(name="Планка", archetype="plate")
cad.note_assumption(parameter="thickness_mm", assumed_mm=10.0, reason="один вид без толщины")
cad.extrude_box(width_mm=100.0, height_mm=50.0, depth_mm=10.0)
"""
    build_res = execute_cad_api_script(code)
    assert build_res.ok and build_res.candidate is not None
    assert len(build_res.assumptions) == 1
    assert "10 мм" in build_res.assumptions[0]
    assert build_res.candidate.missing_data == build_res.assumptions
    assert build_res.candidate.features[0].param_provenance["assumed_dimension"].origin == "guessed"

    async def _fake_ask(prompt: str, _img: str, **_kwargs) -> str:
        if "повёрнутый на 90°" in prompt:
            return "SHEET_ROTATION_NEEDED: NONE\n100\n50"
        if "фрагмент технического чертежа" in prompt:
            return "Планка 100x50"
        return f"```python\n{code}\n```"

    async def _fake_compile(_cand, **_kwargs):
        return SimpleNamespace(
            step=b"STEP",
            iges=b"IGES",
            stl=b"STL",
            topology={},
            report={
                "bounds_mm": {"x": 100.0, "y": 50.0, "z": 10.0},
                "volume_mm3": 50000.0,
                "bodies": [{"index": 0}],
                "faces": [],
                "warnings": [],
            },
        )

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))

    res = await pipeline.run_cad_api_pipeline(
        np.full((400, 600), 255, dtype=np.uint8),
        enable_visual_audit=False,
        budget_s=300.0,
    )
    assert res.ok is True
    assert res.degraded is True
    assert any("Угаданные размеры (требуется подтверждение)" in r for r in res.review_reasons)


def test_note_assumption_accepts_string_assumed_mm():
    from app.ai.cad_api_constructor.builder import CadBuilder

    cad = CadBuilder()
    cad.note_assumption("overall_bounds", "80 x 50 x 80", "нет третьего вида")
    cad.note_assumption("thickness_mm", "12,5", "условно")
    assert any("80 x 50 x 80" in item for item in cad._assumptions)
    assert any("= 12.5 мм" in item for item in cad._assumptions)


@pytest.mark.asyncio
async def test_cad_api_pipeline_reuses_precomputed_reading(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import numpy as np
    from PIL import Image

    from app.ai.cad_api_constructor import pipeline
    from app.services import cad_kernel

    def _boom_read(*_a, **_k):
        raise AssertionError(
            "read_drawing_sheet must not be called when precomputed_reading is set"
        )

    monkeypatch.setattr(pipeline, "read_drawing_sheet", _boom_read)
    monkeypatch.setattr(pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")

    arr = np.full((300, 400), 255, dtype=np.uint8)
    reading = pipeline.SheetReading(
        arr=arr,
        pil_full=Image.fromarray(arr).convert("RGB"),
        overview_b64="ZmFrZQ==",
        merged_notes="40, 20, 10",
        extracted_labels=["40", "20", "10"],
        detected_regions=[],
        notes=["precomputed"],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )

    async def _fake_ask(*_a, **_k):
        return (
            "```python\n"
            "cad.set_part(name='Пластина', archetype='plate')\n"
            "cad.box(40, 20, 10)\n"
            "```\n"
        )

    async def _fake_compile(_cand, **_k):
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology={},
            report={
                "bounds_mm": {"x": 40.0, "y": 20.0, "z": 10.0},
                "volume_mm3": 8000.0,
                "bodies": [{"index": 0}],
                "faces": [],
                "warnings": [],
            },
        )

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))

    res = await pipeline.run_cad_api_pipeline(
        arr,
        router=object(),
        enable_visual_audit=False,
        precomputed_reading=reading,
    )
    assert res.ok is True
    assert any("повторно использованы прочитанные зоны Stage 1" in n for n in res.notes)


def test_stage1_zone_cropping_always_covers_full_sheet_without_blind_spots(monkeypatch):
    """Fragmented OpenCV regions must never leave shaft ends/top dims outside zone crops."""
    import numpy as np
    from PIL import Image

    from app.ai.cad_api_constructor import pipeline
    from app.ai.cad_views import sheet_reading

    monkeypatch.setattr(
        sheet_reading,
        "propose_regions",
        lambda _arr: [(250, 147, 589, 336), (801, 86, 1064, 306), (585, 327, 1064, 397)],
    )
    arr = np.full((826, 1158), 255, dtype=np.uint8)
    pil = Image.fromarray(arr).convert("RGB")
    out = pipeline._analyze_sheet_regions_and_geometry(arr, pil)
    assert len(out["zones"]) == 3
    titles = [t for t, _img in out["zones"]]
    assert any("ЛЕВАЯ" in t for t in titles)
    assert any("ПРАВАЯ" in t for t in titles)
    assert any("НИЖНИЙ" in t for t in titles)


@pytest.mark.asyncio
async def test_audit_accepts_verified_when_only_informational_warning_present(monkeypatch):
    """Non-critical ВНИМАНИЕ (missing PCD/relief) must not forbid VERIFIED."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import numpy as np

    from app.ai.cad_api_constructor import pipeline
    from app.services import cad_kernel

    arr = np.full((200, 300), 255, dtype=np.uint8)
    reading = pipeline.SheetReading(
        arr=arr,
        pil_full=None,
        overview_b64="ZmFrZQ==",
        merged_notes="Ø35, 185, Ø24,5",
        extracted_labels=["Ø35", "185", "Ø24,5"],
        detected_regions=[],
        notes=[],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )
    prompts_seen: list[str] = []

    async def _fake_ask(prompt, *_a, **_k):
        prompts_seen.append(prompt)
        if len(prompts_seen) == 1:
            return (
                "```python\n"
                "cad.set_part(name='Вал', archetype='rotation')\n"
                "cad.revolve_steps(outer=[{'d': 35, 'l': 185}])\n"
                "```\n"
            )
        return "VERIFIED"

    async def _fake_compile(_cand, **_k):
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology={},
            report={
                "bounds_mm": {"x": 35.0, "y": 35.0, "z": 185.0},
                "volume_mm3": 177990.0,
                "solid_count": 1,
                "bodies": [{"index": 0}],
                "faces": [{"cylinder_diameter_mm": 35.0}],
                "warnings": [],
            },
        )

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))
    monkeypatch.setattr(pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG")

    res = await pipeline.run_cad_api_pipeline(
        arr,
        router=object(),
        enable_visual_audit=True,
        precomputed_reading=reading,
    )
    assert res.ok is True
    assert len(prompts_seen) == 2
    assert "ЗАПРЕЩЕНО отвечать VERIFIED" not in prompts_seen[1]
    assert any("без правок кода" in n for n in res.notes)
    # P1.3: model "VERIFIED" alone cannot self-certify built_verified when coverage is incomplete
    assert res.build_status != "built_verified"


def test_compute_hard_discrepancies_flags_disconnected_solids():
    """Floating disconnected CSG solids (solid_count > 1) must raise a КРИТИЧНО discrepancy."""
    from app.ai.cad_api_constructor.pipeline import compute_hard_discrepancies

    disc = compute_hard_discrepancies(
        {
            "bounds_mm": [90.0, 80.0, 215.0],
            "volume_mm3": 246000.0,
            "body_count": 3,
            "solid_count": 3,
            "diameters_mm": [80.0],
            "threads": [],
        },
        {"explained": ["215"], "missing": [], "share": 1.0},
        extracted_labels=["90", "80", "215"],
        part_info={"archetype": "prismatic"},
        merged_notes="90 80 215",
    )
    assert any("НЕСВЯЗНЫЕ ПЛАВАЮЩИЕ ТЕЛА" in d and "КРИТИЧНО" in d for d in disc)


def test_bolt_circle_through_clamped_to_flange_on_long_stepped_spindle():
    """Default through=True bolt_circle must not drill 420mm gun-barrels down a stepped spindle."""
    code = """
cad.set_part(name='Шпиндель', archetype='rotation')
cad.revolve_steps(
    outer=[{'d': 102, 'l': 14}, {'d': 98, 'l': 13}, {'d': 80, 'l': 393}, {'d': 55, 'l': 50}],
    bore=[{'d': 50, 'l': 470}],
)
cad.bolt_circle(count=12, pcd_mm=70, hole_diameter_mm=4, from_face='zmin')
"""
    res = execute_cad_api_script(code)
    assert res.ok is True
    holes = [f for f in res.candidate.features if f.kind == "hole"]
    assert len(holes) == 12
    assert all(h.params.get("through") is False for h in holes)
    assert all(float(h.params.get("depth_mm") or 0) <= 30.0 for h in holes)
    assert any("нереалистичную сквозную глубину" in w for w in res.soft_warnings)


def test_groove_rejects_root_diameter_ge_local_outer_diameter():
    """CadBuilder.groove must reject root_diameter_mm >= local outer step diameter."""
    code = """
cad.set_part(name='Шпиндель', archetype='rotation')
cad.revolve_steps(outer=[{'d': 80, 'l': 400}, {'d': 24, 'l': 70}])
cad.groove(axial_z_mm=430, width_mm=3, root_diameter_mm=55)
"""
    with pytest.raises(CadApiScriptError, match="root_diameter_mm"):
        execute_cad_api_script(code)
    soft_res = execute_cad_api_script(code, soft_asserts=True)
    assert soft_res.ok is True
    assert not any(f.kind == "groove" for f in soft_res.candidate.features)


def test_multi_body_csg_compat_spec_uses_cad_api_csg_engine():
    """Multi-primitive CSG housings must emit engine='cad_api_csg' (not flat plate)."""
    code = """
cad.set_part(name='Корпус', archetype='prismatic')
cad.box(72, 56, 16, base=(-36, -28, -8), centered=False, op='add')
cad.cylinder(80, 50, base=(0, 0, 8), direction=(0, 0, 1), op='add')
"""
    res = execute_cad_api_script(code)
    assert res.ok is True
    spec = res.compatibility_spec or {}
    assert spec.get("engine") == "cad_api_csg"
    assert "main_view" not in spec
    assert len(spec.get("views") or []) == 3
    assert any(
        d.get("kind") == "diameter" and d.get("value_mm") == 80.0
        for d in spec.get("dimensions") or []
    )


def test_extract_labels_masks_eskd_designation_codes():
    """ESKD designation codes (including truncated 'ПТС 170.10...') must not leak as linear dims."""
    from app.ai.cad_api_constructor.pipeline import _extract_labels_from_notes

    notes = (
        "1. Основная надпись (штамп):\n"
        "- Название детали: Опора пружин\n"
        "- Обозначение: ПТС 170.10... (остальная часть обрезана)\n"
        "- Доп. код: ПЗ3-137.04.10.02.008.09 и 170.10.10.03.008\n"
        "Размеры: 29, Ø12,8, 185, 6,4\n"
    )
    labels = _extract_labels_from_notes(notes)
    assert "170.10" not in labels
    assert "170.1" not in labels
    assert "137.04" not in labels
    assert "29" in labels
    assert "Ø12,8" in labels
    assert "185" in labels


@pytest.mark.asyncio
async def test_read_drawing_sheet_orientation_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Landscape drawings must never be rotated sideways; portrait sideways scans must rotate."""
    import numpy as np

    from app.ai.cad_api_constructor import pipeline

    async def _fake_ask_cw(prompt: str, _img: str, **_kwargs) -> str:
        if "повёрнутый на 90°" in prompt:
            return "SHEET_ROTATION_NEEDED: 90_CW\nØ35\n185"
        return "Вал Ø35 длина 185"

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask_cw)
    monkeypatch.setattr(pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")

    # 1. Upright landscape image (1200x800): must stay landscape (1200x800) and keep rot_txt dims
    landscape = np.full((800, 1200), 255, dtype=np.uint8)
    reading_land = await pipeline.read_drawing_sheet(landscape, router=object())
    assert reading_land.pil_full.size == (1200, 800)
    assert not any("автоматически выровнен" in n for n in reading_land.notes)
    assert "Ø35" in reading_land.extracted_labels

    # 2. Sideways portrait scan (800x1200): h > w * 1.15 -> must rotate 90_CW to (1200x800)
    portrait = np.full((1200, 800), 255, dtype=np.uint8)
    reading_cw = await pipeline.read_drawing_sheet(portrait, router=object())
    assert reading_cw.pil_full.size == (1200, 800)
    assert any("автоматически выровнен" in n for n in reading_cw.notes)

    # 3. Sideways portrait scan rotated the other way (90_CCW) -> must also become (1200x800)
    async def _fake_ask_ccw(prompt: str, _img: str, **_kwargs) -> str:
        if "повёрнутый на 90°" in prompt:
            return "SHEET_ROTATION_NEEDED: 90_CCW\nØ16\n29"
        return "Опора Ø16 длина 29"

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask_ccw)
    reading_ccw = await pipeline.read_drawing_sheet(portrait, router=object())
    assert reading_ccw.pil_full.size == (1200, 800)
    assert any("автоматически выровнен" in n for n in reading_ccw.notes)


def test_detect_portrait_gost_rotation_distinguishes_upright_a4_and_sideways_landscape():
    """OpenCV GOST stamp ruling detector must keep upright A4 portrait and rotate sideways scans."""
    import numpy as np

    from app.ai.cad_api_constructor.pipeline import _detect_portrait_gost_rotation

    # 1. Blank borderless canvas -> None (fallback to VLM)
    blank = np.full((1200, 850), 255, dtype=np.uint8)
    assert _detect_portrait_gost_rotation(blank) is None

    # 2. Upright A4 portrait with horizontal stamp table across bottom -> "NONE"
    upright_a4 = np.full((1200, 850), 255, dtype=np.uint8)
    for y in range(960, 1180, 18):
        upright_a4[y : y + 3, 80:830] = 0
    assert _detect_portrait_gost_rotation(upright_a4) == "NONE"

    # 3. Sideways landscape scanned 90 CCW (vertical stamp in top-right) -> "90_CW"
    sideways_ccw = np.full((1200, 850), 255, dtype=np.uint8)
    for x in range(600, 830, 18):
        sideways_ccw[30:560, x : x + 3] = 0
    assert _detect_portrait_gost_rotation(sideways_ccw) == "90_CW"

    # 4. Sideways landscape scanned 90 CW (vertical stamp in bottom-left) -> "90_CCW"
    sideways_cw = np.full((1200, 850), 255, dtype=np.uint8)
    for x in range(20, 250, 18):
        sideways_cw[640:1170, x : x + 3] = 0
    assert _detect_portrait_gost_rotation(sideways_cw) == "90_CCW"


@pytest.mark.asyncio
async def test_rotated_read_does_not_leak_bare_linear_ocr_typos_or_angles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sideways rotated pass must not inject bare-number typos (195 vs 185) or angles (90°)."""
    import numpy as np

    from app.ai.cad_api_constructor import pipeline

    async def _fake_ask(prompt: str, _img: str, **_kwargs) -> str:
        if "повёрнутый на 90°" in prompt:
            return "SHEET_ROTATION_NEEDED: NONE\nØ35\n195\n900"
        return "Вал Ø35, общая длина 185, угол 90°, фаска 1,6×45°"

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")

    landscape = np.full((800, 1200), 255, dtype=np.uint8)
    reading = await pipeline.read_drawing_sheet(landscape, router=object())
    assert "185" in reading.extracted_labels
    assert "Ø35" in reading.extracted_labels
    assert "195" not in reading.extracted_labels
    assert "900" not in reading.extracted_labels
    assert "90" not in reading.extracted_labels


def test_sheet_metal_unfolded_flat_pattern_does_not_trigger_hard_length_discrepancy():
    """Developed flat-pattern length ('Развёртка' 117.9) must not trigger a 3D bbox discrepancy."""
    from app.ai.cad_api_constructor.pipeline import compute_hard_discrepancies

    disc = compute_hard_discrepancies(
        {"bounds_mm": [85.0, 60.0, 60.0], "diameters_mm": [], "volume_mm3": 12000.0},
        {"explained": ["43", "46", "33", "60"], "missing": ["117.9"]},
        extracted_labels=["43", "46", "33", "60", "117.9"],
        part_info={"archetype": "sheet_metal"},
        merged_notes="Кронштейн гнутый 43, 46, 33, 60. Развёртка 117.9",
    )
    assert disc == []


@pytest.mark.asyncio
async def test_openai_compatible_vision_applies_ling32_sampling_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAICompatibleProvider.vision() must apply Ling-3.2-Air sampling guards on Strata."""
    import httpx

    from app.ai.providers.base import ProviderConfig
    from app.ai.providers.openai_compatible import OpenAICompatibleProvider
    from app.ai.schemas import AIRequest, AITask, ChatMessage, ProviderKind

    captured: dict[str, object] = {}

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }

    async def _fake_post(self, url, *, headers=None, json=None):  # noqa: A002
        captured["url"] = url
        captured["payload"] = json
        return _FakeResp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)

    provider = OpenAICompatibleProvider(
        ProviderConfig(kind=ProviderKind.STRATA, base_url="http://maya:8080")
    )
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[ChatMessage(role="user", content="Read")],
        images=["AAAA"],
        metadata={"inference_params": {"min_p": 0.05}},
    )
    resp = await provider.vision(req, "ling-3.2-air")
    assert resp.text == "OK"
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["temperature"] == 0.6
    assert payload["top_p"] == 0.95
    assert payload["top_k"] == 20
    assert "min_p" not in payload


@pytest.mark.asyncio
async def test_ask_vlm_free_raises_max_tokens_and_omits_low_temp_for_ling32(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ask_vlm_free respects caller max_tokens and omits low temp via minimum_safe_temperature."""
    from types import SimpleNamespace

    from app.ai.cad_api_constructor import pipeline
    from app.ai.cad_recognize import spec_vectorize
    from app.ai.schemas import ModelCapability, ProviderKind

    seen_req: list[object] = []

    class _FakeRouter:
        registry = SimpleNamespace(
            models={
                "strata_maya_ling_3_2_air": ModelCapability(
                    name="strata_maya_ling_3_2_air",
                    provider=ProviderKind.STRATA,
                    provider_model="ling-3.2-air",
                    thinking_supported=True,
                    max_context_tokens=32768,
                )
            }
        )

        async def run(self, req):
            seen_req.append(req)
            return SimpleNamespace(text="OK")

    monkeypatch.setattr(
        spec_vectorize,
        "_first_vision_model",
        lambda _task: ("strata_maya_ling_3_2_air", True),
    )
    monkeypatch.setattr(spec_vectorize, "_model_supports_thinking", lambda _m: True)

    out = await pipeline._ask_vlm_free(
        "Read drawing",
        "AAAA",
        router=_FakeRouter(),
        max_tokens=4096,
        temperature=0.1,
        thinking=True,
    )
    assert out == "OK"
    assert len(seen_req) == 1
    req = seen_req[0]
    assert req.max_output_tokens == 4096
    assert "temperature" not in (req.inference_params or {})


def test_complex_housing_over_80_csg_primitives_helpers_and_pmi_kwargs() -> None:
    """Complex cast housing scripts with >80 CSG ops, def helpers, _vars, multi-for comps, and PMI kwargs succeed."""
    code = """
import math
cad.set_part(name="Корпус редуктора", material="СЧ15", archetype="prismatic", mass_kg=50.0)

def rounded_rect(w, h, r, steps=4):
    pts = []
    corners = ((w - r, r, -90, 0), (w - r, h - r, 0, 90), (r, h - r, 90, 180), (r, r, 180, 270))
    for cx, cy, a0, a1 in corners:
        for _i in range(steps + 1):
            ang = math.radians(a0 + (a1 - a0) * _i / steps)
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts

cad.prism(points=rounded_rect(440.0, 175.0, 10.0), depth_mm=22.0, plane="XY", offset_mm=0.0, op="add", roughness="Ra 3,2")
cad.box(440.0, 147.0, 10.0, base=(0.0, 14.0, 155.0), op="add", tolerance="h10", label="верхняя полка")
cad.box(380.0, 147.0, 135.0, base=(30.0, 14.0, 20.0), op="add")
cad.box(300.0, 120.0, 135.0, base=(70.0, 27.5, 22.0), op="cut")

# >80 boolean cut primitives via multi-generator list comprehension
hole_coords = [(x, y) for x in range(40, 401, 40) for y in (20.0, 40.0, 60.0, 80.0, 100.0, 120.0, 140.0, 155.0)]
for hx, hy in hole_coords:
    cad.cylinder(10.0, 24.0, base=(hx, hy, -1.0), direction=(0, 0, 1), op="cut")
"""
    res = execute_cad_api_script(code)
    assert res.ok
    assert res.candidate is not None
    # 1 base + 3 housing add/cut + 80 hole cuts = 84 primitives (> old 32-op limit)
    bool_feats = [f for f in res.candidate.features if f.kind == "boolean"]
    assert len(bool_feats) >= 83
    assert any(r.get("value") == "Ra 3,2" for r in res.pmi["roughness"])
    assert any(t.get("tolerance") == "h10" for t in res.pmi["tolerances"])


@pytest.mark.asyncio
async def test_ask_vlm_free_continues_on_finish_reason_length_and_records_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.ai.cad_api_constructor import pipeline
    from app.ai.cad_recognize import spec_vectorize
    from app.ai.schemas import ModelCapability, ProviderKind

    calls: list[object] = []

    class _FakeRouter:
        registry = SimpleNamespace(
            models={
                "strata_nemochonk": ModelCapability(
                    name="strata_nemochonk",
                    provider=ProviderKind.STRATA,
                    provider_model="nemochonk",
                    thinking_supported=True,
                    thinking_levels=["low", "medium", "high"],
                    max_context_tokens=131072,
                )
            }
        )

        async def run(self, req):
            calls.append(req)
            if len(calls) == 1:
                return SimpleNamespace(
                    text='```python\ncad.box(100, 50, 20, op="add")\ncad.cylinder(20, 22, base=(50, 25,',
                    raw={
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"reasoning_content": "Step-by-step housing plan"},
                            }
                        ]
                    },
                )
            return SimpleNamespace(
                text=' -1), op="cut")\n```',
                raw={"choices": [{"finish_reason": "stop", "message": {}}]},
            )

    monkeypatch.setattr(
        spec_vectorize, "_first_vision_model", lambda _task: ("strata_nemochonk", True)
    )
    meta: dict[str, object] = {}
    out = await pipeline._ask_vlm_free(
        "Build housing",
        "AAAA",
        router=_FakeRouter(),
        max_tokens=24576,
        thinking=True,
        expect_code=True,
        meta_out=meta,
    )
    assert len(calls) == 2
    assert calls[1].images == []
    assert meta["thinking"] == "Step-by-step housing plan"
    assert meta["continuations"] == 1
    assert 'cad.cylinder(20, 22, base=(50, 25, -1), op="cut")' in out


def test_sanitize_vlm_readout_stops_repetition_loop() -> None:
    from app.ai.cad_api_constructor.pipeline import _sanitize_vlm_readout

    raw = "SHEET_ROTATION_NEEDED: NONE\nØ70H8\nØ75H8\n" + "\n".join(["Ø20+0.1", "Ø20-0.1"] * 120)
    cleaned = _sanitize_vlm_readout(raw)
    assert "Ø70H8" in cleaned
    assert "Ø75H8" in cleaned
    assert len(cleaned.splitlines()) < 15


def test_compute_hard_discrepancies_no_false_positive_pcd_on_prismatic_or_scale_as_mass() -> None:
    from app.ai.cad_api_constructor.pipeline import (
        _estimate_expected_volume_mm3,
        compute_hard_discrepancies,
    )

    # Scale 2:1 right next to "Масса" must NOT be parsed as 2 kg
    mass_kg, _vol, _mat = _estimate_expected_volume_mm3(
        {"material": "Сталь 45"},
        "Штамп: Масса | Масштаб 2:1 | Лист 1",
    )
    assert mass_kg is None

    # Prismatic housing 440 x 175 x 165 with Ø110 in missing labels must NOT trigger critical diameter blocker
    disc = compute_hard_discrepancies(
        {
            "bounds_mm": [440.0, 175.0, 165.0],
            "diameters_mm": [75.0, 70.0, 30.0],
            "volume_mm3": 3_500_000.0,
            "solid_count": 1,
        },
        {"explained": ["440", "175", "165", "Ø75", "Ø70"], "missing": ["Ø110"]},
        extracted_labels=["440", "175", "165", "Ø75", "Ø70", "Ø110", "380", "22", "150", "108"],
        part_info={"archetype": "prismatic", "material": "СЧ15"},
        merged_notes="",
    )
    assert not any("КРИТИЧНО (РАСХОЖДЕНИЕ ДИАМЕТРА)" in d for d in disc)
    assert any("ВНИМАНИЕ (ПРОВЕРЬ ДИАМЕТР НА ЧЕРТЕЖЕ)" in d for d in disc)

    # Incomplete Stage-1 reading must NOT fire critical length/axis discrepancies
    disc_inc = compute_hard_discrepancies(
        {
            "bounds_mm": [440.0, 175.0, 165.0],
            "diameters_mm": [75.0],
            "volume_mm3": 3_500_000.0,
            "solid_count": 1,
        },
        {"explained": ["20"], "missing": ["Ø110"]},
        extracted_labels=["Ø20", "Ø110", "90", "20"],
        part_info={"archetype": "prismatic"},
        merged_notes="",
        incomplete_reading=True,
    )
    assert not any("КРИТИЧНО" in d for d in disc_inc)


def test_csg_common_and_prism_span_xz_yz_xy() -> None:
    """Verify op='common' and prism span=(lo, hi) produce exact axis spans."""
    script = """
cad.prism(points=[(0, 0), (100, 0), (100, 60), (0, 60)], plane="XZ", span=(10.0, 90.0), op="add")
cad.prism(points=[(10, 0), (90, 0), (90, 60), (10, 60)], plane="YZ", span=(0.0, 100.0), op="common")
cad.prism(points=[(20, 20), (80, 20), (80, 80), (20, 80)], plane="XY", span=(15.0, 65.0), op="cut")
"""
    res = execute_cad_api_script(script)
    assert res.ok and res.candidate is not None
    feats = res.candidate.features
    # First prism: XZ span=(10, 90) -> depth=80, offset=90 (since XZ normal is -Y)
    p0 = feats[0].params
    assert p0["depth_mm"] == 80.0
    assert p0["placement"]["position_mm"] == [0.0, 90.0, 0.0]
    # Second prism: YZ span=(0, 100) -> depth=100, offset=0, followed by boolean common
    p1 = feats[1].params
    assert p1["depth_mm"] == 100.0
    assert p1["placement"]["position_mm"] == [0.0, 0.0, 0.0]
    booleans = [f for f in feats if f.kind == "boolean"]
    assert [b.params["operation"] for b in booleans] == ["common", "cut"]


def test_inspection_panel_arc_and_csg_bore_and_shaded_stl() -> None:
    """Verify arc sampling, CSG has_bore detection, and 6-panel 3D shaded rendering."""
    import struct

    import numpy as np

    from app.ai.cad_api_constructor.inspection import (
        _sample_arc_points,
        render_model_inspection_panel,
        render_orthographic_audit_panel,
        summarize_kernel_brep,
    )

    # Arc sampling through midpoint
    arc = {
        "type": "arc",
        "center": [0.0, 0.0],
        "radius": 10.0,
        "points": [[10.0, 0.0], [-10.0, 0.0]],
        "mid": [0.0, 10.0],
    }
    sampled = _sample_arc_points(arc)
    assert sampled is not None and len(sampled) >= 9
    assert any(pt[1] > 9.5 for pt in sampled)

    # CSG cut marks has_bore=True in summarize_kernel_brep
    res = execute_cad_api_script(
        "cad.box(100, 80, 50, op='add')\ncad.box(60, 40, 40, base=(20, 20, 12), op='cut')\n"
    )
    assert res.candidate is not None
    summary = summarize_kernel_brep(res.candidate, {"bounds_mm": {"x": 100, "y": 80, "z": 50}})
    assert summary["has_bore"] is True

    # Minimal 2-triangle binary STL for shaded rendering smoke check
    hdr = b"test" + b"\x00" * 76
    tri1 = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 0, 0, 10, 10, 0, 0)
    tri2 = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 10, 0, 0, 10, 0, 0)
    stl_bytes = hdr + struct.pack("<I", 2) + tri1 + tri2
    views = {
        "ortho_xz": {
            "bounds_mm": {"u_min": 0, "u_max": 10, "v_min": 0, "v_max": 10},
            "visible": [arc],
            "hidden": [],
        },
        "ortho_xy": {
            "bounds_mm": {"u_min": 0, "u_max": 10, "v_min": 0, "v_max": 10},
            "visible": [],
            "hidden": [],
        },
        "ortho_yz": {
            "bounds_mm": {"u_min": 0, "u_max": 10, "v_min": 0, "v_max": 10},
            "visible": [],
            "hidden": [],
        },
    }
    panel_png = render_model_inspection_panel(
        views, summary, stl_bytes=stl_bytes, is_z_rotational=False
    )
    assert panel_png.startswith(b"\x89PNG")
    overlay_png = render_orthographic_audit_panel(
        np.full((100, 100), 255, dtype=np.uint8),
        views,
        summary,
        stl_bytes=stl_bytes,
        is_z_rotational=False,
    )
    assert overlay_png.startswith(b"\x89PNG")


def test_p1_despecialized_prompts_and_split_housings_method():
    """P1.1: system prompts must not contain narrow housing literals; method card exists."""
    import re
    from pathlib import Path

    from app.ai.cad_api_constructor import pipeline as api_p
    from app.ai.cad_native import prompts as nat_p

    forbidden_patterns = (
        r"\bванн[аыуеой]\b",
        r"\bразъ[её]м\w*",
        r"\bпостел\w*",
        r"60°",
    )
    for text in (
        api_p._SYNTHESIS_PROMPT,
        api_p._AUDIT_PROMPT,
        nat_p.NATIVE_SYNTHESIS_PROMPT,
        nat_p.NATIVE_AUDIT_PROMPT,
    ):
        low = text.lower()
        for pat in forbidden_patterns:
            assert re.search(pat, low) is None, f"Found forbidden pattern {pat!r} in prompt"

    method_path = (
        Path(__file__).resolve().parents[3] / "aiagent" / "cad_methods" / "split-housings.md"
    )
    assert method_path.is_file()
    content = method_path.read_text(encoding="utf-8")
    assert content.startswith("---")
    assert len(content.splitlines()) <= 120


def test_p1_zone_reading_json_schema_strict_no_defaults():
    """P1.4: Ollama JSON schema must require every property and forbid defaults."""
    from app.ai.cad_api_constructor.pipeline import ZONE_READING_JSON_SCHEMA

    def _check_node(node: dict) -> None:
        assert "default" not in node
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            props = node.get("properties") or {}
            req = set(node.get("required") or [])
            assert set(props.keys()) == req
            for child in props.values():
                _check_node(child)
        elif node.get("type") == "array" and isinstance(node.get("items"), dict):
            _check_node(node["items"])

    _check_node(ZONE_READING_JSON_SCHEMA)


@pytest.mark.asyncio
async def test_p1_stage1_label_registry_and_thinking_flag(monkeypatch):
    """P1.2 + P1.4: Stage 1 respects _cad_thinking_enabled and populates LabelRegistry."""
    import numpy as np

    from app.ai.cad_api_constructor import pipeline

    arr = np.full((600, 800), 255, dtype=np.uint8)
    # Draw a simple dark rectangle so region detector finds a view
    arr[80:520, 80:720] = 250
    arr[100:500, 100:700] = 255
    arr[100:104, 100:700] = 0
    arr[496:500, 100:700] = 0
    arr[100:500, 100:104] = 0
    arr[100:500, 696:700] = 0

    calls: list[dict] = []

    async def _fake_ask(prompt, images, router, **kwargs):
        calls.append({"kwargs": kwargs, "prompt": prompt})
        if kwargs.get("json_schema"):
            return (
                '{"sheet_kind": "detail", '
                '"title_block_notes": "Вал", "views_notes": "Вид 1, масштаб 2:1", '
                '"technical_requirements": [], "labels": ['
                '{"text": "Ø35", "bbox_in_zone": [100, 200, 220, 260], "view_hint": "вид 1, 2 отверстия", "kind": "diameter"}, '
                '{"text": "185", "bbox_in_zone": [400, 500, 520, 560], "view_hint": "вид 1, общая длина", "kind": "linear"}'
                "]}"
            )
        return "Вал. Габариты 185 x Ø35."

    monkeypatch.setattr(pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(pipeline, "_cad_thinking_enabled", lambda: True)
    monkeypatch.setattr(pipeline, "_STAGE1_THINKING_ZONES_ONLY", False)
    monkeypatch.setattr(pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")

    reading = await pipeline.read_drawing_sheet(arr, router=object())
    assert len(calls) >= 2
    assert all(c["kwargs"].get("thinking") is True for c in calls)
    assert all(c["kwargs"].get("expect_code", False) is False for c in calls)
    assert "@" not in reading.merged_notes
    assert "UNDERDETERMINED_SINGLE_VIEW" not in reading.merged_notes
    # Zero bbox pixel coordinates and zero view_hint prose numbers may leak into extracted_labels
    assert "Ø35" in reading.extracted_labels
    assert "185" in reading.extracted_labels
    assert set(reading.extracted_labels).issubset({"Ø35", "35", "185"})
    reg_dicts = reading.label_registry.to_dict()
    assert len(reg_dicts) >= 2
    kinds = {entry["kind"] for entry in reg_dicts}
    assert "diameter" in kinds and "linear" in kinds
    for entry in reg_dicts:
        assert entry["origin"] == "label"
        assert len(entry["bbox_px"]) == 4
        x0, y0, x1, y1 = entry["bbox_px"]
        assert 0 <= x0 < x1 <= 800
        assert 0 <= y0 < y1 <= 600


def test_p1_is_verified_audit_reply_and_deterministic_build_status():
    """P1.3: model 'VERIFIED' cannot mask discrepancies or self-certify built_verified."""
    from app.ai.cad_api_constructor.pipeline import (
        _is_verified_audit_reply,
        evaluate_deterministic_build_status,
        parse_audit_discrepancies,
    )

    assert _is_verified_audit_reply("VERIFIED") is True
    assert _is_verified_audit_reply("РАСХОЖДЕНИЯ:\n- [NONE]: замечаний нет\nVERIFIED") is True
    # View discrepancy present -> MUST NOT be treated as verified
    assert (
        _is_verified_audit_reply(
            "РАСХОЖДЕНИЯ:\n- [FRONT]: отсутствует сквозное отверстие Ø20\nVERIFIED"
        )
        is False
    )
    assert len(parse_audit_discrepancies("- [ISO]: не хватает фланца\n- [NONE]: ок")) == 1

    # Deterministic arbiter: critical discrepancy or low kcov prevents built_verified
    st_bad, degraded_bad, reasons_bad = evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=["КРИТИЧНО: габарит 185 не сошёлся"],
        kcov_dict={"share": 0.9, "explained": ["185", "35", "20"], "missing": []},
        solid_count=1,
    )
    assert st_bad == "preview_review_required"
    assert degraded_bad is True
    assert reasons_bad

    st_low_kcov, degraded_low, _ = evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=[],
        kcov_dict={"share": 0.5, "explained": ["185", "35"], "missing": ["20", "10"]},
        solid_count=1,
    )
    assert st_low_kcov == "preview_review_required"
    assert degraded_low is True

    st_assumption, degraded_assumption, reasons_assumption = evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=[],
        kcov_dict={"share": 0.9, "explained": ["185", "35", "20"], "missing": []},
        assumptions=["толщина стенки принята 10 мм"],
        solid_count=1,
    )
    assert st_assumption == "preview_review_required"
    assert degraded_assumption is True
    assert reasons_assumption

    st_ok, degraded_ok, reasons_ok = evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=[],
        kcov_dict={"share": 0.8, "explained": ["185", "35", "20", "10"], "missing": ["5"]},
        solid_count=1,
    )
    assert st_ok == "built_verified"
    assert degraded_ok is False
    assert reasons_ok == []
