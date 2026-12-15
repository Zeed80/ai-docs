"""Unit tests for the `cad_native` FreeCAD Part Python engine and `brep` feature kind."""

from __future__ import annotations

import base64
import hashlib
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from app.ai.cad_api_constructor import pipeline as api_pipeline
from app.ai.cad_emg_compat import feature_tree_from_graph, spec_feature_tree_as_graph
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
from app.ai.cad_native import pipeline as native_pipeline
from app.ai.cad_native.runner_client import NativeRunResult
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
