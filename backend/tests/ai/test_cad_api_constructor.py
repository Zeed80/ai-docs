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
