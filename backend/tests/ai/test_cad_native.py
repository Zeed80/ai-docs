"""Unit tests for the `cad_native` FreeCAD Part Python engine and `brep` feature kind."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image

from app.ai.cad_api_constructor import pipeline as api_pipeline
from app.ai.cad_emg_compat import feature_tree_from_graph, spec_feature_tree_as_graph
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
from app.ai.cad_native import pipeline as native_pipeline
from app.ai.cad_native import runner_client
from app.ai.cad_native.runner_client import (
    NativeRunnerUnavailable,
    NativeRunResult,
    execute_freecad_script,
)
from app.services import cad_kernel


def test_no_detal_126_literals_in_cad_native() -> None:
    root = Path(__file__).resolve().parents[2] / "app" / "ai" / "cad_native"
    py_files = sorted(root.glob("*.py"))
    assert py_files, "Expected Python modules in backend/app/ai/cad_native/"
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        assert "detal_126" not in text.lower(), f"Hardcoded detal_126 found in {path.name}"
        assert "126." not in text and "Ø126" not in text, f"Specific 126 hint found in {path.name}"


@pytest.mark.asyncio
async def test_kernel_candidate_json_resolves_brep_ref_sha256_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cad_kernel._clear_brep_cache()
    raw_brep = b"DBRep_DrawableShape\nCASCADE Topology V1\nMOCK_BREP_CONTENT\n"
    expected_sha = hashlib.sha256(raw_brep).hexdigest()
    calls: list[str] = []

    def _fake_download(path: str) -> bytes:
        calls.append(path)
        return raw_brep

    monkeypatch.setattr("app.storage.download_file", _fake_download)

    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="brep",
                body_index=0,
                params={
                    "brep_ref": {"path": "image-gen/u/g1_cad_native.brep", "sha256": expected_sha}
                },
                confidence=0.95,
            )
        ],
        score=0.92,
        label="Тест (FreeCAD Python)",
        missing_data=[],
    )

    resolved1 = await cad_kernel._kernel_candidate_json(candidate)
    b64_val = resolved1["features"][0]["params"]["brep_zlib_b64"]
    assert zlib.decompress(base64.b64decode(b64_val)) == raw_brep
    assert len(calls) == 1

    # Second call hits LRU cache by sha256 without re-downloading.
    resolved2 = await cad_kernel._kernel_candidate_json(candidate)
    assert resolved2["features"][0]["params"]["brep_zlib_b64"] == b64_val
    assert len(calls) == 1

    # SHA-256 mismatch raises CadKernelError.
    cad_kernel._clear_brep_cache()
    bad_candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="brep",
                body_index=0,
                params={"brep_ref": {"path": "image-gen/u/g1_cad_native.brep", "sha256": "0" * 64}},
                confidence=0.95,
            )
        ],
        score=0.92,
        label="Тест (FreeCAD Python)",
        missing_data=[],
    )
    with pytest.raises(cad_kernel.CadKernelError, match="sha256"):
        await cad_kernel._kernel_candidate_json(bad_candidate)


def _make_reading(labels: list[str] | None = None) -> api_pipeline.SheetReading:
    arr = np.full((64, 64), 255, dtype=np.uint8)
    pil = Image.fromarray(arr).convert("RGB")
    return api_pipeline.SheetReading(
        arr=arr,
        pil_full=pil,
        overview_b64="AAAA",
        merged_notes="Втулка Ø60, длина 80 мм, отверстие Ø20",
        extracted_labels=labels if labels is not None else ["Ø60", "Ø20", "80"],
        detected_regions=[],
        notes=[],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )


def _make_run_result(
    raw: bytes,
    *,
    x: float = 60.0,
    y: float = 60.0,
    z: float = 80.0,
    diams: list[float] | None = None,
    inner: list[float] | None = None,
) -> NativeRunResult:
    b64 = base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")
    return NativeRunResult(
        ok=True,
        brep_zlib_b64=b64,
        brep_sha256=hashlib.sha256(raw).hexdigest(),
        brep_bytes=raw,
        measurements={
            "bbox": {
                "xmin": -x / 2,
                "xmax": x / 2,
                "ymin": -y / 2,
                "ymax": y / 2,
                "zmin": 0.0,
                "zmax": z,
                "x": x,
                "y": y,
                "z": z,
            },
            "volume_mm3": round(x * y * z * 0.5, 2),
            "area_mm2": 10000.0,
            "faces": 6,
            "edges": 12,
            "cylinder_diameters_mm": diams if diams is not None else [20.0, 60.0],
            "inner_cylinder_diameters_mm": inner if inner is not None else [20.0],
            "planar_levels_mm": {"x": [], "y": [], "z": [0.0, z]},
        },
        part_meta={"name": "Втулка"},
        pmi_meta={},
        duration_s=0.4,
    )


@pytest.mark.asyncio
async def test_cad_native_pipeline_repair_and_audit_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _make_reading()
    raw_brep = b"FAKE_BREP_VALID_SOLID"

    async def _fake_read(*_args: Any, **_kwargs: Any) -> api_pipeline.SheetReading:
        return reading

    replies = iter(
        [
            "```python\nresult = Part.makeCylinder(-1, 80)\n```",
            "```python\nresult = Part.makeCylinder(30, 80).cut(Part.makeCylinder(10, 90))\n```",
            "VERIFIED",
        ]
    )

    async def _fake_ask(*_args: Any, **_kwargs: Any) -> str:
        return next(replies)

    exec_calls = 0

    async def _fake_exec(code: str, *, timeout_s: float = 90.0) -> NativeRunResult:
        nonlocal exec_calls
        exec_calls += 1
        if exec_calls == 1:
            return NativeRunResult(ok=False, error="ValueError: radius must be positive")
        return _make_run_result(raw_brep)

    async def _fake_compile(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            step=b"ISO-10303-21;",
            fcstd=b"PK\x03\x04",
            stl=b"\x00" * 84,
            iges=None,
            topology=None,
            report={
                "valid": True,
                "solid_count": 1,
                "bounds_mm": {"x": 60.0, "y": 60.0, "z": 80.0},
                "volume_mm3": 144000.0,
                "warnings": [],
            },
        )

    async def _fake_project(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"front": [], "top": [], "side": []}

    monkeypatch.setattr(api_pipeline, "read_drawing_sheet", _fake_read)
    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", _fake_project)
    monkeypatch.setattr(
        native_pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG_BYTES"
    )

    res = await native_pipeline.run_cad_native_pipeline(
        reading.arr, router=object(), enable_visual_audit=True
    )

    assert res.ok is True
    assert res.brep_bytes == raw_brep
    assert res.turns >= 3
    assert exec_calls == 2
    assert res.candidate is not None
    assert res.candidate.features[0].kind == "brep"


@pytest.mark.asyncio
async def test_cad_native_pipeline_keeps_best_score_when_audit_regresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = _make_reading(labels=["Ø60", "Ø20", "80"])
    good_brep = b"GOOD_BREP_BYTES"
    bad_brep = b"WORSE_BREP_BYTES"

    async def _fake_read(*_args: Any, **_kwargs: Any) -> api_pipeline.SheetReading:
        return reading

    replies = iter(
        [
            "```python\n# initial good build\nresult = Part.makeCylinder(30, 80)\n```",
            "```python\n# regressed build (too small)\nresult = Part.makeCylinder(10, 20)\n```",
            "VERIFIED",
        ]
    )

    async def _fake_ask(*_args: Any, **_kwargs: Any) -> str:
        return next(replies)

    async def _fake_exec(code: str, *, timeout_s: float = 90.0) -> NativeRunResult:
        if "regressed" in code:
            return _make_run_result(bad_brep, x=20.0, y=20.0, z=20.0, diams=[20.0], inner=[])
        return _make_run_result(good_brep, x=60.0, y=60.0, z=80.0, diams=[20.0, 60.0], inner=[20.0])

    async def _fake_compile(candidate: FeatureTreeCandidate, **_kwargs: Any) -> Any:
        meas = candidate.features[0].params.get("measurements") or {}
        bbox = meas.get("bbox") or {"x": 60.0, "y": 60.0, "z": 80.0}
        return SimpleNamespace(
            step=b"ISO-10303-21;",
            fcstd=b"PK\x03\x04",
            stl=b"\x00" * 84,
            iges=None,
            topology=None,
            report={
                "valid": True,
                "solid_count": 1,
                "bounds_mm": {"x": bbox["x"], "y": bbox["y"], "z": bbox["z"]},
                "volume_mm3": meas.get("volume_mm3", 1000.0),
                "warnings": [],
            },
        )

    async def _fake_project(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"front": [], "top": [], "side": []}

    monkeypatch.setattr(api_pipeline, "read_drawing_sheet", _fake_read)
    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", _fake_project)
    monkeypatch.setattr(
        native_pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG_BYTES"
    )

    res = await native_pipeline.run_cad_native_pipeline(
        reading.arr, router=object(), enable_visual_audit=True
    )

    assert res.ok is True
    assert res.brep_bytes == good_brep
    assert "initial good build" in res.code


def test_emg_roundtrip_preserves_brep_feature_and_ref() -> None:
    brep_ref = {
        "path": "image-gen/u/gen1_cad_native.brep",
        "sha256": "a" * 64,
    }
    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="brep",
                body_index=0,
                params={"brep_ref": brep_ref},
                confidence=0.95,
            )
        ],
        score=0.92,
        label="Корпус (FreeCAD Python)",
        missing_data=[],
    )
    graph = spec_feature_tree_as_graph(
        {"part": "Корпус", "engine": "cad_native"},
        candidate,
        graph_id="emg:brep-roundtrip",
    )
    projected = feature_tree_from_graph(graph, target_id="preview")
    assert len(projected.features) == 1
    assert projected.features[0].kind == "brep"
    assert projected.features[0].params["brep_ref"] == brep_ref
    assert "brep_zlib_b64" not in projected.features[0].params


@pytest.mark.asyncio
async def test_execute_freecad_script_retries_429_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_brep = b"DBRep_DrawableShape\nRETRY_OK\n"
    b64 = base64.b64encode(zlib.compress(raw_brep, level=6)).decode("ascii")
    sha = hashlib.sha256(raw_brep).hexdigest()

    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "0.5"}, text="busy 1"),
            httpx.Response(429, text="busy 2"),
            httpx.Response(
                200,
                json={
                    "ok": True,
                    "duration_s": 0.25,
                    "stdout_tail": "",
                    "result": {
                        "brep_zlib_b64": b64,
                        "brep_sha256": sha,
                        "measurements": {"faces": 6},
                    },
                },
            ),
        ]
    )
    delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)

    class _FakeAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, _url: str, **_kwargs: Any) -> httpx.Response:
            return next(responses)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(runner_client.httpx, "AsyncClient", _FakeAsyncClient)

    res = await execute_freecad_script(
        "result = Part.makeBox(10, 10, 10)",
        max_busy_retries=4,
        busy_base_delay_s=1.5,
    )

    assert res.ok is True
    assert res.brep_bytes == raw_brep
    assert res.brep_sha256 == sha
    assert res.measurements == {"faces": 6}
    assert delays == [0.5, 2.25]


@pytest.mark.asyncio
async def test_execute_freecad_script_raises_after_429_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)

    class _FakeAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, _url: str, **_kwargs: Any) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(429, headers={"Retry-After": "0.25"}, text="still busy")

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(runner_client.httpx, "AsyncClient", _FakeAsyncClient)

    with pytest.raises(NativeRunnerUnavailable, match="429"):
        await execute_freecad_script(
            "result = Part.makeBox(10, 10, 10)",
            max_busy_retries=2,
            busy_base_delay_s=1.5,
        )

    assert calls == 3
    assert delays == [0.25, 0.25]


def test_build_compat_spec_populates_views_dimensions_and_annotations() -> None:
    part_info = {
        "name": "Втулка",
        "designation": "АБВГ.123456.001",
        "material": "Сталь 45",
        "scale": "1:1",
    }
    pmi = {
        "default_roughness": "3,2",
        "roughness": [{"value": "Ra 1,6", "target": "Ø60"}],
        "datums": [{"symbol": "А", "target": "ось"}],
        "gdt": [{"symbol": "↗", "value": 0.02, "datum": "А", "text": "↗ 0,02 А"}],
        "hardness": [{"text": "40...45 HRC"}],
        "tolerances": [{"target": "Ø60", "tolerance": "h6", "nominal_mm": 60.0}],
        "technical_requirements": ["Неуказанные предельные отклонения H14, h14, ±IT14/2."],
    }
    measurements = {
        "bbox": {"x": 60.0, "y": 60.0, "z": 80.0},
    }
    coverage = {
        "explained": ["Ø60", "Ø60", "80", "20", "M12x1,5", "1x45°", "Обозначение 1.2.3"],
        "missing": [],
        "share": 1.0,
    }
    spec = native_pipeline._build_compat_spec(part_info, pmi, measurements, coverage=coverage)

    assert spec["schema_version"] == 1
    assert spec["engine"] == "cad_native"
    assert spec["part"] == "Втулка"
    assert spec["bounds_mm"] == [60.0, 60.0, 80.0]
    assert [v["kind"] for v in spec["views"]] == ["front", "top", "side"]
    assert spec["default_roughness"] == "3,2"
    assert spec["technical_requirements"] == [
        "Неуказанные предельные отклонения H14, h14, ±IT14/2."
    ]

    dims = spec["dimensions"]
    by_kind = {(d["kind"], d["value_mm"]): d for d in dims}
    assert ("diameter", 60.0) in by_kind
    assert by_kind[("diameter", 60.0)]["fit"] == "h6"
    assert by_kind[("diameter", 60.0)]["label"] == "Ø60h6"
    assert ("linear", 80.0) in by_kind
    assert ("linear", 20.0) in by_kind
    assert ("thread", 12.0) in by_kind
    assert by_kind[("thread", 12.0)]["pitch_mm"] == 1.5
    assert ("chamfer", 1.0) in by_kind
    # Deduplicated Ø60
    assert sum(1 for d in dims if d["kind"] == "diameter" and d["value_mm"] == 60.0) == 1

    ann_kinds = {a["kind"] for a in spec["annotations"]}
    assert {"roughness", "datum", "tolerance", "hardness"}.issubset(ann_kinds)


@pytest.mark.asyncio
@pytest.mark.parametrize("geometry_only", [True, False])
async def test_build_sheet_from_solid_for_brep_candidate_produces_dimensions_and_valid_dxf(
    monkeypatch: pytest.MonkeyPatch,
    geometry_only: bool,
) -> None:
    from app.ai.cad_ir.dxf_render import verify_dxf_roundtrip
    from app.ai.cad_ir.schema import DimensionEntity
    from app.ai.cad_ir.sheet_from_solid import build_sheet_from_solid

    pmi = {
        "default_roughness": "3,2",
        "tolerances": [{"target": "Ø60", "tolerance": "h6", "nominal_mm": 60.0}],
        "technical_requirements": ["Покрытие Хим.Окс.прм."],
    }
    coverage = {
        "explained": ["Ø60", "Ø20", "80", "25", "M12x1,5", "1x45°"],
    }
    spec = native_pipeline._build_compat_spec(
        {"name": "Втулка", "material": "Сталь 45"},
        pmi,
        {"bbox": {"x": 60.0, "y": 60.0, "z": 80.0}},
        coverage=coverage,
    )
    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="brep",
                body_index=0,
                params={
                    "brep_ref": {"path": "image-gen/u/g1_cad_native.brep", "sha256": "a" * 64},
                    "measurements": {"bbox": {"x": 60.0, "y": 60.0, "z": 80.0}},
                },
                confidence=0.95,
            )
        ],
        score=0.92,
        label="Втулка (FreeCAD Python)",
        missing_data=[],
    )
    report = {
        "bounds_mm": {"x": 60.0, "y": 60.0, "z": 80.0},
        "volume_mm3": 180000.0,
        "brep_valid": True,
        "manifold": True,
        "solid_count": 1,
    }

    async def _fake_draw_candidate_sheet(
        _cand: Any,
        *,
        views: list[dict[str, Any]],
        scale: float = 1.0,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        rendered: list[dict[str, Any]] = []
        for v in views:
            kind = v["kind"]
            if kind == "front":
                w, h = 80.0 * scale, 60.0 * scale
                step_u = 25.0 * scale
                rendered.append(
                    {
                        "kind": "front",
                        "bounds_mm": {"u_min": 0.0, "u_max": w, "v_min": -h / 2, "v_max": h / 2},
                        "visible": [
                            {"type": "line", "points": [[0.0, -h / 2], [w, -h / 2]]},
                            {"type": "line", "points": [[0.0, h / 2], [w, h / 2]]},
                            {"type": "line", "points": [[0.0, -h / 2], [0.0, h / 2]]},
                            {"type": "line", "points": [[step_u, -h / 2], [step_u, h / 2]]},
                            {"type": "line", "points": [[w, -h / 2], [w, h / 2]]},
                        ],
                        "hidden": [
                            {"type": "line", "points": [[0.0, -10.0 * scale], [w, -10.0 * scale]]},
                            {"type": "line", "points": [[0.0, 10.0 * scale], [w, 10.0 * scale]]},
                        ],
                    }
                )
            elif kind == "side":
                r_out = 30.0 * scale
                rendered.append(
                    {
                        "kind": "side",
                        "bounds_mm": {
                            "u_min": -r_out,
                            "u_max": r_out,
                            "v_min": -r_out,
                            "v_max": r_out,
                        },
                        "visible": [
                            {"type": "circle", "center": [0.0, 0.0], "radius": 30.0 * scale},
                            {"type": "circle", "center": [0.0, 0.0], "radius": 10.0 * scale},
                        ],
                        "hidden": [
                            {"type": "circle", "center": [0.0, 0.0], "radius": 5.188 * scale},
                        ],
                    }
                )
            else:
                w, h = 80.0 * scale, 60.0 * scale
                rendered.append(
                    {
                        "kind": kind,
                        "bounds_mm": {"u_min": 0.0, "u_max": w, "v_min": -h / 2, "v_max": h / 2},
                        "visible": [
                            {"type": "line", "points": [[0.0, -h / 2], [w, -h / 2]]},
                            {"type": "line", "points": [[0.0, h / 2], [w, h / 2]]},
                            {"type": "line", "points": [[0.0, -h / 2], [0.0, h / 2]]},
                            {"type": "line", "points": [[w, -h / 2], [w, h / 2]]},
                        ],
                        "hidden": [],
                    }
                )
        return {"views": rendered, "dimensions": [], "warnings": []}

    monkeypatch.setattr(cad_kernel, "draw_candidate_sheet", _fake_draw_candidate_sheet)

    sheet = await build_sheet_from_solid(
        candidate,
        spec,
        report,
        geometry_only=geometry_only,
    )

    assert sheet is not None
    assert len(sheet.drawing["dimensions"]) > 0
    dim_entities = [e for e in sheet.ir.entities if isinstance(e, DimensionEntity)]
    assert len(dim_entities) > 0
    dim_texts = {e.text for e in dim_entities}
    assert "Ø60h6" in dim_texts
    assert "Ø20" in dim_texts
    assert "80" in dim_texts
    assert "25" in dim_texts
    assert "M12x1,5" in dim_texts
    assert sheet.verification["ok"] is True
    assert verify_dxf_roundtrip(sheet.ir)["ok"] is True


def test_verify_solid_against_spec_brep_with_editor_features() -> None:
    from app.ai.cad_solid import verify_solid_against_spec

    candidate = FeatureTreeCandidate(
        features=[
            Feature3D(
                kind="brep",
                body_index=0,
                params={
                    "brep_ref": {"path": "image-gen/u/g1_cad_native.brep", "sha256": "a" * 64},
                    "measurements": {"bbox": {"x": 60.0, "y": 60.0, "z": 80.0}},
                },
            ),
            Feature3D(kind="hole", body_index=0, params={"diameter_mm": 8.0}),
            Feature3D(kind="chamfer", body_index=0, params={"size_mm": 1.5}),
        ],
        score=0.92,
        label="Втулка (FreeCAD Python)",
    )
    spec = {"engine": "cad_native", "bounds_mm": [60.0, 60.0, 80.0]}

    ok_report = {
        "brep_valid": True,
        "manifold": True,
        "solid_count": 1,
        "volume_mm3": 175000.0,
        "bounds_mm": {"x": 62.0, "y": 60.0, "z": 80.0},
        "feature_results": [
            {"kind": "brep", "feature_index": 0, "status": "built", "localization_ok": True},
            {"kind": "hole", "feature_index": 1, "status": "built", "localization_ok": True},
            {"kind": "chamfer", "feature_index": 2, "status": "built", "localization_ok": True},
        ],
    }
    res_ok = verify_solid_against_spec(ok_report, spec, candidate, require_envelope_match=False)
    assert res_ok.ok is True
    res_ok_d = res_ok.as_dict()
    assert res_ok_d["topology_ok"] is True
    assert res_ok_d["feature_complete"] is True
    assert (
        res_ok_d["envelope_ok"] is False
    )  # x grew 60 -> 62, allowed when require_envelope_match=False

    res_strict = verify_solid_against_spec(ok_report, spec, candidate, require_envelope_match=True)
    assert res_strict.ok is False

    failed_status_report = {
        **ok_report,
        "feature_results": [
            {"kind": "brep", "feature_index": 0, "status": "built", "localization_ok": True},
            {
                "kind": "hole",
                "feature_index": 1,
                "status": "failed",
                "reason": "отверстие не построено",
                "localization_ok": False,
            },
        ],
    }
    res_failed = verify_solid_against_spec(
        failed_status_report, spec, candidate, require_envelope_match=False
    )
    assert res_failed.ok is False
    assert res_failed.as_dict()["feature_complete"] is False

    unlocalized_report = {
        **ok_report,
        "feature_results": [
            {"kind": "brep", "feature_index": 0, "status": "built", "localization_ok": True},
            {"kind": "chamfer", "feature_index": 2, "status": "built", "localization_ok": False},
        ],
    }
    res_unlocalized = verify_solid_against_spec(
        unlocalized_report, spec, candidate, require_envelope_match=False
    )
    assert res_unlocalized.ok is False
    assert res_unlocalized.as_dict()["feature_complete"] is False


def test_extra_dims_and_unified_kernel_coverage_exclude_nonadjacent_interior_spans() -> None:
    from app.ai.cad_api_constructor.inspection import evaluate_unified_kernel_coverage

    measurements = {
        "bbox": {"x": 40.0, "y": 40.0, "z": 100.0},
        "cylinder_diameters_mm": [40.0],
        "planar_levels_mm": {"x": [], "y": [], "z": [0.0, 20.0, 50.0, 90.0, 100.0]},
    }
    extra = native_pipeline._extra_dims_from_measurements(measurements)
    # Adjacent (20, 30, 40, 10), from-start (20, 50, 90, 100), and from-end (80, 50, 10) are kept,
    # whereas non-adjacent interior span 90 - 20 = 70 MUST NOT be synthesized.
    assert {20.0, 30.0, 40.0, 50.0, 80.0, 90.0, 100.0}.issubset(set(extra["linear_mm"]))
    assert 70.0 not in extra["linear_mm"]

    kernel_report = {
        "bounds_mm": {"x": 40.0, "y": 40.0, "z": 100.0},
        "faces": [
            {"cylinder_diameter_mm": 40.0},
            *[
                {
                    "surface": "Plane",
                    "normal": {"x": 0.0, "y": 0.0, "z": 1.0},
                    "center_of_mass_mm": {"x": 0.0, "y": 0.0, "z": z_val},
                }
                for z_val in (0.0, 20.0, 50.0, 90.0, 100.0)
            ],
        ],
    }
    cov = evaluate_unified_kernel_coverage(["30", "50", "80", "100", "70"], kernel_report)
    assert {"30", "50", "80", "100"}.issubset(set(cov["explained"]))
    assert cov["missing"] == ["70"]


def test_pmi_threads_build_features_summary_and_compat_spec() -> None:
    raw_brep = b"FAKE_BREP_THREADED"
    run_res = _make_run_result(raw_brep, x=40.0, y=40.0, z=60.0, diams=[20.0, 40.0], inner=[10.2])
    pmi = {
        "threads": [
            {
                "spec": "M20x1,5",
                "diameter_mm": 20.0,
                "pitch_mm": 1.5,
                "length_mm": 18.0,
                "axial_start_mm": 0.0,
                "internal": False,
                "count": 1,
            },
            {
                # Duplicate of M20x1,5 -> deduplicated
                "spec": "M20x1,5",
                "diameter_mm": 20.0,
                "axial_start_mm": 0.0,
                "internal": False,
            },
            {
                # Missing diameter_mm & pitch_mm -> parsed from spec regex
                "spec": "M12x1,5",
                "length_mm": 16.0,
                "internal": True,
                "count": 4,
            },
            {
                "spec": "X",  # too short -> skipped
                "diameter_mm": 10.0,
            },
        ]
    }
    cand = native_pipeline._build_brep_candidate(run_res, {"name": "Втулка"}, pmi=pmi)
    assert cand.features[0].kind == "brep"
    thread_feats = [f for f in cand.features if f.kind == "thread"]
    assert len(thread_feats) == 2
    assert thread_feats[0].params == {
        "spec": "M20x1,5",
        "diameter_mm": 20.0,
        "internal": False,
        "pitch_mm": 1.5,
        "length_mm": 18.0,
        "axial_start_mm": 0.0,
    }
    assert "count" not in thread_feats[1].params
    assert thread_feats[1].params["diameter_mm"] == 12.0
    assert thread_feats[1].params["pitch_mm"] == 1.5
    assert thread_feats[0].param_provenance["spec"].origin == "measured"

    summary = native_pipeline._summarize_native_brep(
        run_res.measurements,
        {"cosmetic_threads": [{"spec": "M8", "diameter_mm": 8.0}]},
        pmi=pmi,
    )
    assert summary["threads"] == ["M20x1,5", "M12x1,5", "M8"]

    spec = native_pipeline._build_compat_spec(
        {"name": "Втулка"},
        pmi,
        run_res.measurements,
        coverage={"explained": ["M20x1,5", "40", "60"], "missing": []},
    )
    assert len(spec["threads"]) == 2
    thread_dims = [d for d in spec["dimensions"] if d["kind"] == "thread"]
    # M20x1,5 came from coverage["explained"], M12x1,5 was added from PMI["threads"] with count=4
    assert len(thread_dims) == 2
    m12_dim = next(d for d in thread_dims if d["value_mm"] == 12.0)
    assert m12_dim["label"] == "4 отв. M12x1,5"
    assert m12_dim["count"] == 4
    assert m12_dim["pitch_mm"] == 1.5
    assert m12_dim["depth_mm"] == 16.0


@pytest.mark.asyncio
async def test_cad_native_assumptions_populate_provenance_and_degrade_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_brep = b"FAKE_BREP_SINGLE_VIEW"
    run_res = _make_run_result(raw_brep, x=100.0, y=50.0, z=10.0, diams=[], inner=[])
    run_res = NativeRunResult(
        ok=True,
        brep_zlib_b64=run_res.brep_zlib_b64,
        brep_sha256=run_res.brep_sha256,
        brep_bytes=raw_brep,
        measurements=run_res.measurements,
        part_meta={
            "name": "Планка",
            "assumptions": ["Толщина 10 мм принята условно (один вид без s...)"],
        },
        pmi_meta={},
        duration_s=0.2,
    )
    cand = native_pipeline._build_brep_candidate(run_res, run_res.part_meta)
    assert cand.missing_data == ["Толщина 10 мм принята условно (один вид без s...)"]
    assert cand.features[0].param_provenance["assumed_dimension"].origin == "guessed"

    reading = _make_reading(labels=["100", "50", "10"])

    async def _fake_read(*_args: Any, **_kwargs: Any) -> api_pipeline.SheetReading:
        return reading

    async def _fake_ask(*_args: Any, **_kwargs: Any) -> str:
        return "```python\nresult = Part.makeBox(100, 50, 10)\n```"

    async def _fake_exec(_code: str, **_kwargs: Any) -> NativeRunResult:
        return run_res

    async def _fake_compile(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology=None,
            report={
                "valid": True,
                "solid_count": 1,
                "bounds_mm": {"x": 100.0, "y": 50.0, "z": 10.0},
                "volume_mm3": 50000.0,
                "warnings": [],
            },
        )

    monkeypatch.setattr(api_pipeline, "read_drawing_sheet", _fake_read)
    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", lambda *_a, **_k: None)

    res = await native_pipeline.run_cad_native_pipeline(
        reading.arr, router=object(), enable_visual_audit=False
    )
    assert res.ok is True
    assert res.degraded is True
    assert any("Угаданные размеры" in r for r in res.review_reasons)


@pytest.mark.asyncio
async def test_cad_native_reuses_precomputed_reading_and_runs_round1_audit(monkeypatch):
    from types import SimpleNamespace

    import numpy as np
    from PIL import Image

    from app.ai.cad_api_constructor import pipeline as api_pipeline
    from app.ai.cad_native import pipeline as native_pipeline
    from app.ai.cad_native.runner_client import NativeRunResult
    from app.services import cad_kernel

    arr = np.full((300, 400), 255, dtype=np.uint8)
    reading = api_pipeline.SheetReading(
        arr=arr,
        pil_full=Image.fromarray(arr).convert("RGB"),
        overview_b64="ZmFrZQ==",
        merged_notes="100, 50, 20",
        extracted_labels=["100", "50", "20"],
        detected_regions=[],
        notes=["precomputed"],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )

    def _boom_read(*_a, **_k):
        raise AssertionError(
            "read_drawing_sheet must not be called when precomputed_reading is set"
        )

    ask_calls = {"n": 0}

    async def _fake_ask(*_a, **_k):
        ask_calls["n"] += 1
        return (
            "```python\n"
            "PART = {'name': 'Плита', 'archetype': 'plate'}\n"
            "result = Part.makeBox(100, 50, 20)\n"
            "```"
        )

    async def _fake_exec(*_a, **_k):
        return NativeRunResult(
            ok=True,
            brep_bytes=b"BREP",
            brep_zlib_b64="eJw=",
            brep_sha256="a" * 64,
            measurements={
                "bbox": {"x": 100.0, "y": 50.0, "z": 20.0},
                "volume_mm3": 100000.0,
                "faces": 6,
                "edges": 12,
                "diameters_mm": [],
                "inner_diameters_mm": [],
                "planar_levels_mm": {"x": [0.0, 100.0], "y": [0.0, 50.0], "z": [0.0, 20.0]},
            },
            part_meta={"name": "Плита", "archetype": "plate"},
            pmi_meta={},
        )

    async def _fake_compile(*_a, **_k):
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology={},
            report={
                "bounds_mm": [100.0, 50.0, 20.0],
                "volume_mm3": 100000.0,
                "faces": [
                    {"kind": "planar", "normal": [1, 0, 0], "center_mm": [0, 25, 10]},
                    {"kind": "planar", "normal": [1, 0, 0], "center_mm": [100, 25, 10]},
                    {"kind": "planar", "normal": [0, 1, 0], "center_mm": [50, 0, 10]},
                    {"kind": "planar", "normal": [0, 1, 0], "center_mm": [50, 50, 10]},
                    {"kind": "planar", "normal": [0, 0, 1], "center_mm": [50, 25, 0]},
                    {"kind": "planar", "normal": [0, 0, 1], "center_mm": [50, 25, 20]},
                ],
                "warnings": [],
            },
        )

    from unittest.mock import AsyncMock

    monkeypatch.setattr(api_pipeline, "read_drawing_sheet", _boom_read)
    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))
    monkeypatch.setattr(
        native_pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG"
    )

    res = await native_pipeline.run_cad_native_pipeline(
        arr,
        router=object(),
        enable_visual_audit=True,
        precomputed_reading=reading,
    )
    assert res.ok is True
    # Stage-2 synthesis + mandatory Round-1 visual 3D audit (stops when code unchanged/VERIFIED)
    assert ask_calls["n"] == 2
    assert any("повторно использованы прочитанные зоны Stage 1" in n for n in res.notes)


@pytest.mark.asyncio
async def test_cad_native_audit_accepts_verified_when_only_noncritical_warning(monkeypatch):
    """Non-critical ВНИМАНИЕ in best_hard must not forbid VERIFIED in cad_native audit."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import numpy as np

    from app.ai.cad_api_constructor import pipeline as api_pipeline
    from app.ai.cad_native import pipeline as native_pipeline
    from app.ai.cad_native.runner_client import NativeRunResult
    from app.services import cad_kernel

    arr = np.full((120, 160), 255, dtype=np.uint8)
    reading = api_pipeline.SheetReading(
        arr=arr,
        pil_full=None,
        overview_b64="ZmFrZQ==",
        merged_notes="100, 50, 20, Ø100, Ø65",
        extracted_labels=["100", "50", "20", "Ø100", "Ø65"],
        detected_regions=[],
        notes=[],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )
    prompts_seen: list[str] = []

    async def _fake_ask(prompt, *_a, **_k):
        prompts_seen.append(prompt)
        if len(prompts_seen) == 1:
            return "```python\nimport Part\nresult = Part.makeCylinder(50, 20)\n```"
        return "VERIFIED"

    async def _fake_exec(*_a, **_k):
        return NativeRunResult(
            ok=True,
            brep_bytes=b"BREP",
            brep_zlib_b64="eJw=",
            brep_sha256="a" * 64,
            measurements={
                "bbox": {"x": 100.0, "y": 100.0, "z": 20.0},
                "volume_mm3": 157079.6,
                "faces": 3,
                "cylinder_diameters_mm": [100.0],
                "inner_cylinder_diameters_mm": [],
                "planar_levels_mm": {"x": [], "y": [], "z": [0.0, 20.0]},
            },
            part_meta={"name": "Фланец"},
            pmi_meta={},
        )

    async def _fake_compile(*_a, **_k):
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology={},
            report={
                "bounds_mm": {"x": 100.0, "y": 100.0, "z": 20.0},
                "volume_mm3": 157079.6,
                "faces": [{"cylinder_diameter_mm": 100.0}],
                "warnings": [],
            },
        )

    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))
    monkeypatch.setattr(
        native_pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG"
    )

    res = await native_pipeline.run_cad_native_pipeline(
        arr,
        router=object(),
        enable_visual_audit=True,
        precomputed_reading=reading,
    )
    assert res.ok is True
    assert len(prompts_seen) == 2
    assert "ЗАПРЕЩЕНО отвечать VERIFIED" not in prompts_seen[1]
    assert any("без правок кода" in n for n in res.notes)
    assert res.build_status != "built_verified"


@pytest.mark.asyncio
async def test_p1_cad_native_verified_cannot_mask_hard_discrepancy(monkeypatch):
    """P1.3: even if the audit model replies VERIFIED, missing key dimensions stay unverified."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import numpy as np

    from app.ai.cad_api_constructor import pipeline as api_pipeline
    from app.ai.cad_native import pipeline as native_pipeline
    from app.ai.cad_native.runner_client import NativeRunResult
    from app.services import cad_kernel

    arr = np.full((64, 64), 255, dtype=np.uint8)
    reading = api_pipeline.SheetReading(
        arr=arr,
        pil_full=None,
        overview_b64="AA==",
        merged_notes="Вал Ø100 длиной 200, канавка Ø45, отверстие Ø22, фаска 5",
        extracted_labels=["Ø100", "200", "Ø45", "Ø22", "5"],
        detected_regions=[],
        notes=[],
        is_scheme=False,
        vlm_model_name="test-vlm",
    )

    replies = [
        "```python\nimport Part\nresult = Part.makeCylinder(50.0, 20.0)\n```",
        "РАСХОЖДЕНИЯ:\n- [NONE]: нет\nVERIFIED",
    ]

    async def _fake_ask(*_a, **_k):
        return replies.pop(0)

    async def _fake_exec(*_a, **_k):
        return NativeRunResult(
            ok=True,
            brep_bytes=b"BREP",
            brep_zlib_b64="eJw=",
            brep_sha256="a" * 64,
            measurements={
                "bbox": {"x": 100.0, "y": 100.0, "z": 20.0},
                "volume_mm3": 157079.6,
                "faces": 3,
                "cylinder_diameters_mm": [100.0],
                "inner_cylinder_diameters_mm": [],
                "planar_levels_mm": {"x": [], "y": [], "z": [0.0, 20.0]},
            },
            part_meta={"name": "Вал"},
            pmi_meta={},
        )

    async def _fake_compile(*_a, **_k):
        return SimpleNamespace(
            step=b"STEP",
            fcstd=b"FCSTD",
            stl=b"\x00" * 84,
            iges=None,
            topology={},
            report={
                "bounds_mm": {"x": 100.0, "y": 100.0, "z": 20.0},
                "volume_mm3": 157079.6,
                "solid_count": 1,
                "faces": [{"cylinder_diameter_mm": 100.0}],
                "warnings": [],
            },
        )

    monkeypatch.setattr(api_pipeline, "_ask_vlm_free", _fake_ask)
    monkeypatch.setattr(api_pipeline, "_cad_thinking_enabled", lambda: False)
    monkeypatch.setattr(api_pipeline, "_resolve_cad_vlm_model", lambda: "test-vlm")
    monkeypatch.setattr(native_pipeline, "execute_freecad_script", _fake_exec)
    monkeypatch.setattr(cad_kernel, "compile_candidate", _fake_compile)
    monkeypatch.setattr(cad_kernel, "project_candidate", AsyncMock(return_value={}))
    monkeypatch.setattr(
        native_pipeline, "render_orthographic_audit_panel", lambda *_a, **_k: b"PNG"
    )

    res = await native_pipeline.run_cad_native_pipeline(
        arr,
        router=object(),
        enable_visual_audit=True,
        precomputed_reading=reading,
    )
    assert res.ok is True
    assert res.build_status != "built_verified"
