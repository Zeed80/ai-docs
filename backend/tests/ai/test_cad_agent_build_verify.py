"""Unit tests for Phase P4 build, verification, and deterministic arbiter tools."""

from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest
from PIL import Image

from app.ai.cad_agent.arbiter import (
    ArbiterThresholds,
    evaluate_agent_outcome,
    evaluate_agent_outcome_async,
)
from app.ai.cad_agent.loop import run_cad_agent_loop
from app.ai.cad_agent.tools import build_default_core_registry
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace, ViewEntry
from app.ai.schemas import AIResponse, AITask, ProposedToolCall


def _make_synthetic_plate_with_hole_png() -> tuple[bytes, list[int]]:
    """Render an 800x600 synthetic orthographic view: 100x60 mm plate + Ø20 hole at 5 px/mm."""
    canvas = np.full((600, 800), 255, dtype=np.uint8)
    # Plate: x in [150, 650] (500 px = 100 mm), y in [150, 450] (300 px = 60 mm)
    cv2.rectangle(canvas, (150, 150), (650, 450), 0, thickness=4)
    # Centered Ø20 hole: center (400, 300), radius 50 px = 10 mm
    cv2.circle(canvas, (400, 300), 50, 0, thickness=4)
    buf = io.BytesIO()
    Image.fromarray(canvas).save(buf, format="PNG")
    hole_bbox = [350, 250, 450, 350]
    return buf.getvalue(), hole_bbox


def _boxes_overlap(a: list[int], b: list[int], pad: int = 10) -> bool:
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def test_registry_contains_all_p4_build_and_verify_tools() -> None:
    reg = build_default_core_registry()
    names = {t.name for t in reg.list_tools()}
    expected = {
        "build.exec",
        "build.objects",
        "build.boolean",
        "build.undo",
        "build.run",
        "build.render",
        "build.inspect",
        "build.api_help",
        "verify.reproject",
        "verify.labels",
        "verify.envelope",
        "verify.mass",
    }
    assert expected.issubset(names)


@pytest.mark.asyncio
async def test_build_api_help_and_cad_api_cumulative_exec_undo_inspect_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.cad_api_constructor import inspection as cad_inspection
    from app.services import cad_kernel

    dummy_png = io.BytesIO()
    Image.new("RGB", (64, 64), color=(240, 240, 240)).save(dummy_png, format="PNG")
    dummy_png_bytes = dummy_png.getvalue()

    async def fake_compile(
        cand: Any, *, confirm_assumptions: bool = True, metadata: dict[str, Any]
    ) -> Any:
        assert isinstance(metadata, dict)
        return SimpleNamespace(
            report={
                "bounds_mm": {"x": 100.0, "y": 60.0, "z": 10.0},
                "volume_mm3": 60000.0,
                "solid_count": 1,
                "bodies": [{"name": "body"}],
                "cosmetic_threads": [],
            },
            step=b"STEP",
            stl=b"STL",
        )

    async def fake_project(
        cand: Any, *, views: tuple[str, ...] = ("front", "side")
    ) -> dict[str, Any]:
        return {v: {"visible": [], "hidden": []} for v in views}

    monkeypatch.setattr(cad_kernel, "compile_candidate", fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", fake_project)
    monkeypatch.setattr(
        cad_inspection, "render_model_inspection_panel", lambda *a, **kw: dummy_png_bytes
    )

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="g-p4-api")

    # 1. api_help
    _, env_help = await reg.invoke("build.api_help", {"topic": "cad_api"}, ws)
    assert env_help.ok
    assert "cad." in env_help.data["help"]

    # 2. cumulative cad_api exec
    code1 = 'cad.box(100, 60, 10)\ncad.set_part(name="Plate")'
    _, env1 = await reg.invoke(
        "build.exec", {"code": code1, "engine": "cad_api", "step_name": "base"}, ws
    )
    assert env1.ok
    assert env1.data["build_id"] == "b1"
    assert len(ws.accepted_steps) == 1

    # 3. inspect
    _, env_insp = await reg.invoke("build.inspect", {}, ws)
    assert env_insp.ok
    assert env_insp.data["summary"]["bounds_mm"] == [100.0, 60.0, 10.0]

    # 4. render
    _, env_ren = await reg.invoke("build.render", {"views": ["front", "iso"]}, ws)
    assert env_ren.ok
    assert env_ren.image_b64 is not None

    # 5. undo
    _, env_undo = await reg.invoke("build.undo", {"steps": 1}, ws)
    assert env_undo.ok
    assert len(ws.accepted_steps) == 0


@pytest.mark.asyncio
async def test_build_native_session_exec_objects_boolean_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.cad_native import runner_client
    from app.services import cad_kernel

    fake_state: dict[str, Any] = {
        "objects": {},
        "history": [],
        "steps": [],
    }

    async def fake_create() -> str:
        return "sess-123"

    async def fake_exec(
        sid: str, code: str, *, step_name: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        fake_state["history"].append(dict(fake_state["objects"]))
        if "makebox" in code.lower():
            fake_state["objects"]["body"] = {"type": "Solid", "volume_mm3": 60000.0}
        if "hole" in code.lower():
            fake_state["objects"]["hole"] = {"type": "Solid", "volume_mm3": 3141.6}
        if ".cut(" in code.lower():
            fake_state["objects"]["body"] = {"type": "Solid", "volume_mm3": 56858.4}
        fake_state["steps"].append(f'# STEP("{step_name or "s"}")\n{code}')
        return {
            "ok": True,
            "step_index": len(fake_state["steps"]),
            "objects": fake_state["objects"],
            "result_measurements": {
                "volume_mm3": fake_state["objects"].get("body", {}).get("volume_mm3", 60000.0),
                "bbox": {"x": 100.0, "y": 60.0, "z": 10.0},
                "cylinder_diameters_mm": [20.0] if "hole" in code or ".cut(" in code else [],
                "inner_cylinder_diameters_mm": [20.0] if ".cut(" in code else [],
            },
            "brep_zlib_b64": base64.b64encode(b"fake-brep").decode("ascii"),
            "assembled_script": "\n\n".join(fake_state["steps"]),
        }

    async def fake_objects(sid: str) -> dict[str, Any]:
        return {
            "ok": True,
            "objects": [{"name": k, **v} for k, v in fake_state["objects"].items()],
            "step_count": len(fake_state["steps"]),
        }

    async def fake_undo(sid: str, steps: int = 1) -> dict[str, Any]:
        if fake_state["history"]:
            fake_state["objects"] = fake_state["history"].pop()
        if fake_state["steps"]:
            fake_state["steps"].pop()
        return {
            "ok": True,
            "step_count": len(fake_state["steps"]),
            "objects": fake_state["objects"],
            "result_measurements": {
                "volume_mm3": 60000.0,
                "bbox": {"x": 100.0, "y": 60.0, "z": 10.0},
            },
            "brep_zlib_b64": base64.b64encode(b"fake-brep-undo").decode("ascii"),
            "assembled_script": "\n\n".join(fake_state["steps"]),
        }

    async def fake_compile(
        cand: Any, *, confirm_assumptions: bool = True, metadata: dict[str, Any]
    ) -> Any:
        assert isinstance(metadata, dict)
        return SimpleNamespace(
            report={
                "bounds_mm": {"x": 100.0, "y": 60.0, "z": 10.0},
                "volume_mm3": fake_state["objects"].get("body", {}).get("volume_mm3", 60000.0),
                "solid_count": 1,
                "bodies": [{"name": "body"}],
                "cosmetic_threads": [],
            },
            step_bytes=b"STEP",
            stl_bytes=b"STL",
        )

    async def fake_snapshot(sid: str, **kwargs: Any) -> tuple[Any, str]:
        vol = fake_state["objects"].get("body", {}).get("volume_mm3", 60000.0)
        run_res = SimpleNamespace(
            ok=True,
            brep_zlib_b64=base64.b64encode(b"fake-brep").decode("ascii"),
            brep_bytes=b"fake-brep",
            measurements={
                "volume_mm3": vol,
                "bbox": {"x": 100.0, "y": 60.0, "z": 10.0},
                "cylinder_diameters_mm": [20.0] if vol < 59000.0 else [],
                "inner_cylinder_diameters_mm": [20.0] if vol < 59000.0 else [],
            },
            part_meta={"name": "Plate"},
            pmi_meta={},
            error="",
        )
        return run_res, "\n\n".join(fake_state["steps"])

    monkeypatch.setattr(runner_client, "create_freecad_session", fake_create)
    monkeypatch.setattr(runner_client, "exec_freecad_session", fake_exec)
    monkeypatch.setattr(runner_client, "get_freecad_session_objects", fake_objects)
    monkeypatch.setattr(runner_client, "undo_freecad_session", fake_undo)
    monkeypatch.setattr(runner_client, "snapshot_freecad_session", fake_snapshot)
    monkeypatch.setattr(cad_kernel, "compile_candidate", fake_compile)

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="g-p4-native")

    _, e1 = await reg.invoke(
        "build.exec",
        {
            "code": "body = Part.makeBox(100, 60, 10)\nresult = body",
            "engine": "cad_native",
            "step_name": "plate",
        },
        ws,
    )
    assert e1.ok
    assert ws.native_session_id == "sess-123"

    _, e_obj = await reg.invoke("build.objects", {}, ws)
    assert e_obj.ok
    assert any(o.get("name") == "body" for o in e_obj.data["objects"])

    _, e_bool = await reg.invoke(
        "build.boolean",
        {"operation": "cut", "target_obj": "body", "tool_obj": "hole", "assign_to": "body"},
        ws,
    )
    assert e_bool.ok
    assert e_bool.data["volume_mm3"] == pytest.approx(56858.4, abs=0.5)

    # Verify serialization NEVER leaks brep_zlib_b64 or runtime_builds
    state = ws.to_state_dict()
    assert "brep_zlib_b64" not in str(state)
    assert "runtime_builds" not in state

    _, e_undo = await reg.invoke("build.undo", {"steps": 1}, ws)
    assert e_undo.ok
    assert len(ws.accepted_steps) == 1


@pytest.mark.asyncio
async def test_verify_reproject_detects_missing_hole_on_synthetic_plate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import cad_kernel

    sheet_png, hole_bbox = _make_synthetic_plate_with_hole_png()

    # Plate primitives in mm: 100x60 centered at (0, 0)
    plate_rect = [
        {"type": "line", "points": [[-50.0, -30.0], [50.0, -30.0]]},
        {"type": "line", "points": [[50.0, -30.0], [50.0, 30.0]]},
        {"type": "line", "points": [[50.0, 30.0], [-50.0, 30.0]]},
        {"type": "line", "points": [[-50.0, 30.0], [-50.0, -30.0]]},
    ]
    hole_circle = [{"type": "circle", "center": [0.0, 0.0], "radius": 10.0}]

    async def fake_project(
        cand: Any, *, views: tuple[str, ...] = ("front", "side")
    ) -> dict[str, Any]:
        prims = plate_rect + hole_circle if cand.label == "with_hole" else plate_rect
        return {"ortho_xy": {"visible": prims, "hidden": []}}

    monkeypatch.setattr(cad_kernel, "project_candidate", fake_project)

    reg = build_default_core_registry()
    ws = CadAgentWorkspace(
        generation_id="g-reproj",
        prepared_png=sheet_png,
        view_registry=[
            ViewEntry(view_id="v1", bbox_px=[120, 120, 680, 480], role="front", scale=5.0)
        ],
    )

    # Case A: exact plate WITH hole
    rec_good = BuildRecord(
        build_id="b1",
        step_index=1,
        engine="cad_native",
        ok=True,
        kernel_summary={"solid_count": 1, "bounds_mm": [100.0, 60.0, 10.0]},
    )
    ws.register_build(rec_good)
    ws.runtime_builds["b1"] = {
        "candidate": SimpleNamespace(label="with_hole"),
        "brep_summary": rec_good.kernel_summary,
    }

    _, env_good = await reg.invoke("verify.reproject", {"build_id": "b1", "view_id": "v1"}, ws)
    assert env_good.ok
    assert env_good.data["body_supported"] >= 0.85
    assert env_good.data["sheet_explained"] >= 0.85
    assert env_good.image_b64 is not None
    img_out = Image.open(io.BytesIO(base64.b64decode(env_good.image_b64)))
    assert max(img_out.size) <= 1024

    # Case B: plate with hole REMOVED
    rec_bad = BuildRecord(
        build_id="b2",
        step_index=2,
        engine="cad_native",
        ok=True,
        kernel_summary={"solid_count": 1, "bounds_mm": [100.0, 60.0, 10.0]},
    )
    ws.register_build(rec_bad)
    ws.runtime_builds["b2"] = {
        "candidate": SimpleNamespace(label="no_hole"),
        "brep_summary": rec_bad.kernel_summary,
    }

    _, env_bad = await reg.invoke("verify.reproject", {"build_id": "b2", "view_id": "v1"}, ws)
    assert env_bad.ok
    assert env_bad.data["sheet_explained"] < env_good.data["sheet_explained"] - 0.10
    missed = env_bad.data["missed_sheet_boxes_px"]
    assert len(missed) >= 1
    assert any(_boxes_overlap(box, hole_bbox) for box in missed), (
        f"Missed boxes {missed} did not hit hole {hole_bbox}"
    )


@pytest.mark.asyncio
async def test_verify_labels_geometric_place_rejects_flat_box_for_diameter() -> None:
    reg = build_default_core_registry()
    ws = CadAgentWorkspace(
        generation_id="g-labels",
        label_registry=[
            {"id": "L1", "text": "Ø24", "kind": "diameter", "value": 24.0, "origin": "label"},
            {"id": "L2", "text": "40", "kind": "linear", "value": 40.0, "origin": "label"},
            {"id": "L3", "text": "Ra 3.2", "kind": "roughness", "value": None, "origin": "label"},
        ],
    )

    # Build 1: flat box 24x40x10 (NO cylindrical face!)
    b_box = BuildRecord(
        build_id="b1",
        step_index=1,
        ok=True,
        kernel_summary={"solid_count": 1, "bounds_mm": [24.0, 40.0, 10.0], "diameters_mm": []},
    )
    ws.register_build(b_box)
    ws.runtime_builds["b1"] = {"brep_summary": b_box.kernel_summary, "measurements": {}}

    _, env_box = await reg.invoke("verify.labels", {"build_id": "b1"}, ws)
    assert env_box.ok
    # R1.2: without view/bbox binding, labels are honestly non_measurable for geometric-place,
    # while labels_value_found still rejects flat box (no Ø24 cylinder -> 1/2 = 0.5).
    assert env_box.data["measurable_total"] == 0
    assert env_box.data["labels_value_found_total"] == 2
    assert env_box.data["labels_value_found_count"] == 1
    assert env_box.data["labels_value_found_share"] == 0.5

    # Build 2: cylinder/plate with actual Ø24 cylindrical face
    b_cyl = BuildRecord(
        build_id="b2",
        step_index=2,
        ok=True,
        kernel_summary={
            "solid_count": 1,
            "bounds_mm": [24.0, 40.0, 10.0],
            "diameters_mm": [24.0],
        },
    )
    ws.register_build(b_cyl)
    ws.runtime_builds["b2"] = {"brep_summary": b_cyl.kernel_summary, "measurements": {}}

    _, env_cyl = await reg.invoke("verify.labels", {"build_id": "b2"}, ws)
    assert env_cyl.ok
    assert env_cyl.data["labels_value_found_share"] == 1.0


@pytest.mark.asyncio
async def test_verify_envelope_and_mass() -> None:
    reg = build_default_core_registry()
    ws = CadAgentWorkspace(generation_id="g-mass")
    rec = BuildRecord(
        build_id="b1",
        step_index=1,
        ok=True,
        kernel_summary={
            "solid_count": 1,
            "volume_mm3": 100000.0,
            "bounds_mm": [100.0, 100.0, 10.0],
        },
    )
    ws.register_build(rec)
    ws.runtime_builds["b1"] = {"brep_summary": rec.kernel_summary, "part_info": {}}

    _, env_e = await reg.invoke("verify.envelope", {"build_id": "b1"}, ws)
    assert env_e.ok
    assert env_e.data["ok"] is True

    _, env_m_ok = await reg.invoke(
        "verify.mass", {"build_id": "b1", "material": "Сталь 45", "stamp_mass_kg": 0.80}, ws
    )
    assert env_m_ok.ok
    assert env_m_ok.data["computed_mass_kg"] == pytest.approx(0.785, abs=0.002)
    assert env_m_ok.data["within_15pct"] is True

    _, env_m_bad = await reg.invoke(
        "verify.mass", {"build_id": "b1", "material": "Сталь 45", "stamp_mass_kg": 2.0}, ws
    )
    assert env_m_bad.ok
    assert env_m_bad.data["within_15pct"] is False
    assert "mass_mismatch" in env_m_bad.warnings


@pytest.mark.asyncio
async def test_arbiter_ignores_model_verified_claim_when_metrics_fail() -> None:
    ws = CadAgentWorkspace(
        generation_id="g-arb",
        label_registry=[
            {"id": "L1", "text": "Ø24", "kind": "diameter", "value": 24.0, "origin": "label"},
            {"id": "L2", "text": "40", "kind": "linear", "value": 40.0, "origin": "label"},
        ],
        terminal_action={
            "action": "finalize",
            "build_id": "b1",
            "summary": "VERIFIED 100% — все размеры и контуры проверены!",
            "open_issues": [],
        },
    )
    rec = BuildRecord(
        build_id="b1",
        step_index=1,
        ok=True,
        kernel_summary={
            "solid_count": 1,
            "bounds_mm": [24.0, 40.0, 10.0],
            "diameters_mm": [],
        },
    )
    ws.register_build(rec)
    ws.runtime_builds["b1"] = {"brep_summary": rec.kernel_summary, "measurements": {}}

    verdict = await evaluate_agent_outcome_async(ws, requested_build_id="b1")
    assert verdict.build_status == "preview_review_required"
    assert verdict.degraded is True
    assert any(
        b["code"] in ("LABEL_NOT_IN_BREP", "LABEL_VALUE_NOT_IN_BREP") for b in verdict.blockers
    )

    # Now supply a build that actually passes labels + reprojection
    rec_good = BuildRecord(
        build_id="b2",
        step_index=2,
        ok=True,
        kernel_summary={
            "solid_count": 1,
            "bounds_mm": [24.0, 40.0, 10.0],
            "diameters_mm": [24.0],
            "label_verification": {
                "measurable_total": 2,
                "label_share": 1.0,
                "matched": [],
                "missed": [],
            },
            "reprojection_by_view": {
                "v1": {"ok": True, "body_supported": 0.92, "sheet_explained": 0.89, "f1": 0.905}
            },
            "envelope_verification": {"ok": True, "hard_discrepancies": []},
        },
    )
    ws.register_build(rec_good)
    verdict_ok = evaluate_agent_outcome(ws, requested_build_id="b2", thresholds=ArbiterThresholds())
    assert verdict_ok.build_status == "built_verified"
    assert verdict_ok.degraded is False


@pytest.mark.asyncio
async def test_loop_closes_native_session_on_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai.cad_native import runner_client

    closed: list[str] = []

    async def fake_delete(sid: str) -> None:
        closed.append(sid)

    monkeypatch.setattr(runner_client, "delete_freecad_session", fake_delete)

    class _FakeRouter:
        async def run(self, req: Any) -> AIResponse:
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="fake",
                provider="strata",
                proposed_tool_calls=[
                    ProposedToolCall(
                        id="c1",
                        name="refuse",
                        arguments={"code": "SCHEME", "reason": "2D schematic"},
                    )
                ],
            )

    ws = CadAgentWorkspace(generation_id="g-close", native_session_id="sess-cleanup-1")
    res = await run_cad_agent_loop(ws, router=_FakeRouter())
    assert res.verdict.build_status == "refused"
    assert closed == ["sess-cleanup-1"]
    assert ws.native_session_id is None


@pytest.mark.asyncio
async def test_r6_4_2_reproject_sheet_records_unaligned_views_two_sided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6.4.2 (defect 2.8): views with no admissible GOST basis or unscored projection
    must be recorded explicitly in reprojection_by_view as ok=False with reason,
    never silently omitted."""
    import io

    import cv2
    import numpy as np
    from PIL import Image

    from app.ai.cad_agent import verify_tools
    from app.ai.cad_agent.workspace import ViewEntry
    from app.services import cad_kernel

    # Synthetic white sheet with two dark rectangular view contours (v1=front, v2=left)
    img = np.full((600, 1000), 255, dtype=np.uint8)
    cv2.rectangle(img, (80, 120), (380, 320), 0, 4)
    cv2.rectangle(img, (540, 120), (740, 320), 0, 4)
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    def _rect_poly(w: float, h: float) -> dict[str, Any]:
        return {
            "visible": [
                {
                    "type": "polyline",
                    "points": [[0.0, 0.0], [w, 0.0], [w, h], [0.0, h], [0.0, 0.0]],
                }
            ]
        }

    fake_proj = {
        "ortho_xz": _rect_poly(30.0, 20.0),
        "ortho_neg_xz": _rect_poly(30.0, 20.0),
        "ortho_xy": _rect_poly(30.0, 20.0),
        "ortho_neg_xy": _rect_poly(30.0, 20.0),
        "ortho_yz": _rect_poly(20.0, 20.0),
        "ortho_neg_yz": _rect_poly(20.0, 20.0),
    }

    async def _fake_project_candidate(_cand: Any, views: tuple[str, ...] = ()) -> dict[str, Any]:
        return {k: fake_proj[k] for k in views if k in fake_proj}

    monkeypatch.setattr(cad_kernel, "project_candidate", _fake_project_candidate)

    def _make_ws() -> CadAgentWorkspace:
        ws = CadAgentWorkspace(
            generation_id="r6-4-2",
            sheet_width_px=1000,
            sheet_height_px=600,
            prepared_png=png_bytes,
            sheet_px_per_mm=10.0,
            view_registry=[
                ViewEntry(view_id="v1", role="front", bbox_px=[60, 100, 400, 340], scale=10.0),
                ViewEntry(view_id="v2", role="left", bbox_px=[520, 100, 760, 340], scale=10.0),
            ],
        )
        rec = BuildRecord(
            build_id="b1",
            step_index=1,
            ok=True,
            kernel_summary={
                "solid_count": 1,
                "bounds_mm": [30.0, 20.0, 20.0],
                "envelope_verification": {"ok": True, "hard_discrepancies": []},
                "label_verification": {
                    "measurable_total": 2,
                    "label_share": 1.0,
                    "labels_value_found_total": 2,
                    "labels_value_found_count": 2,
                    "labels_value_found_share": 1.0,
                },
            },
        )
        ws.register_build(rec)
        ws.runtime_builds["b1"] = {"candidate": object(), "brep_summary": rec.kernel_summary}
        return ws

    # Side A (valid): both v1 and v2 align cleanly -> ok=True on both, built_verified
    ws_ok = _make_ws()
    env_ok = await verify_tools.run_verify_reproject_sheet(ws_ok, build_id="b1")
    assert env_ok.ok
    rm_ok = env_ok.data["reprojection_by_view"]
    assert rm_ok["v1"]["ok"] is True and rm_ok["v2"]["ok"] is True
    assert "unaligned_views" not in env_ok.warnings
    assert evaluate_agent_outcome(ws_ok, requested_build_id="b1").build_status == "built_verified"

    # Side B (corrupted): v2 has no admissible GOST relative basis -> MUST NOT be dropped!
    monkeypatch.setattr(verify_tools, "_gost_relative_bases", lambda *_a, **_kw: [])
    ws_bad = _make_ws()
    env_bad = await verify_tools.run_verify_reproject_sheet(ws_bad, build_id="b1")
    rm_bad = env_bad.data["reprojection_by_view"]
    assert "v2" in rm_bad
    assert rm_bad["v2"]["ok"] is False
    assert rm_bad["v2"]["reason"] == "no_admissible_gost_basis"
    assert "НЕ СОВМЕЩЁН" in env_bad.summary
    assert "unaligned_views" in env_bad.warnings
    verdict_bad = evaluate_agent_outcome(ws_bad, requested_build_id="b1")
    assert verdict_bad.build_status == "preview_review_required"
    assert any(b.get("code") == "REPROJECT_UNALIGNED" for b in verdict_bad.blockers)
