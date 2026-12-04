"""Contract and unit tests for Stage 3B CAD sidecar modernization (CAD-01 & CAD-02)."""

from __future__ import annotations

import ast
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

import numpy as np
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
TECH_VEC_DIR = REPO_ROOT / "infra" / "technical-vectorizer"
CAD_KERNEL_DIR = REPO_ROOT / "infra" / "cad-kernel"


def _load_geometric_module():
    """Load vendor/util_files/geometric.py directly (depends only on numpy)."""
    geom_path = TECH_VEC_DIR / "vendor" / "util_files" / "geometric.py"
    spec = importlib.util.spec_from_file_location("_test_vendor_geometric", geom_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_serve_module(monkeypatch: pytest.MonkeyPatch):
    """Load infra/technical-vectorizer/serve.py in an isolated namespace."""
    # Track NumPy attributes added by serve.py shim so we restore numpy cleanly.
    shim_attrs = ("bool", "int", "float", "object")
    had_attr = {name: name in np.__dict__ for name in shim_attrs}
    orig_attr = {name: np.__dict__[name] for name in shim_attrs if name in np.__dict__}
    for name in shim_attrs:
        if name in np.__dict__:
            monkeypatch.delattr(np, name, raising=False)

    # Stub torch if not installed on host, plus heavy vendor submodules.
    if "torch" not in sys.modules:
        fake_torch = types.ModuleType("torch")
        fake_torch.float32 = "float32"
        fake_torch.float16 = "float16"

        class _FakeDevice:
            def __init__(self, device_str: str):
                self.type = device_str.split(":", 1)[0]
                self._raw = device_str

            def __str__(self) -> str:
                return self._raw

        fake_torch.device = _FakeDevice
        fake_torch.cuda = SimpleNamespace(
            is_available=lambda: False,
            empty_cache=lambda: None,
            ipc_collect=lambda: None,
        )
        fake_torch.load = lambda *args, **kwargs: {"model_state_dict": {}}
        fake_torch.as_tensor = lambda x: x
        fake_torch.from_numpy = lambda x: x
        fake_torch.stack = lambda xs, dim=0: xs
        fake_torch.no_grad = lambda: None
        fake_torch.autocast = lambda **kwargs: None
        monkeypatch.setitem(sys.modules, "torch", fake_torch)

    geom_mod = _load_geometric_module()

    fake_vectorization = types.ModuleType("vectorization")
    fake_vectorization.load_model = lambda spec: None
    fake_util_files = types.ModuleType("util_files")
    fake_patchify = types.ModuleType("util_files.patchify")
    fake_patchify.patchify = lambda *args, **kwargs: None
    fake_geometric = types.ModuleType("util_files.geometric")
    fake_geometric.liang_barsky_screen = geom_mod.liang_barsky_screen
    fake_merging = types.ModuleType("merging")
    fake_merging_utils = types.ModuleType("merging.utils")
    fake_merging_funcs = types.ModuleType("merging.utils.merging_functions")
    fake_merging_funcs.assemble_vector_patches_lines = lambda *args, **kwargs: None

    for mod_name, mod_obj in (
        ("vectorization", fake_vectorization),
        ("util_files", fake_util_files),
        ("util_files.patchify", fake_patchify),
        ("util_files.geometric", fake_geometric),
        ("merging", fake_merging),
        ("merging.utils", fake_merging_utils),
        ("merging.utils.merging_functions", fake_merging_funcs),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    class _NoopThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            pass

        def is_alive(self) -> bool:
            return True

    import threading

    monkeypatch.setattr(threading, "Thread", _NoopThread)
    monkeypatch.setattr(sys, "path", list(sys.path))

    serve_path = TECH_VEC_DIR / "serve.py"
    spec = importlib.util.spec_from_file_location("_test_tech_vec_serve", serve_path)
    assert spec is not None and spec.loader is not None
    serve_mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(serve_mod)
    finally:
        # Remove test module entry if registered and restore numpy if needed on cleanup.
        sys.modules.pop("_test_tech_vec_serve", None)

    def _restore_numpy() -> None:
        for name in shim_attrs:
            if had_attr[name]:
                setattr(np, name, orig_attr[name])
            elif name in np.__dict__:
                delattr(np, name)

    return serve_mod, _restore_numpy


def test_technical_vectorizer_dockerfile_contract() -> None:
    dockerfile = (TECH_VEC_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime" in dockerfile
    assert ":1.7.1" not in dockerfile
    assert "libgl1-mesa-glx" not in dockerfile
    assert "libgl1" in dockerfile
    assert "libglib2.0-0" in dockerfile
    assert "libcairo2-dev" in dockerfile
    assert "pkg-config" in dockerfile
    assert "libspatialindex-dev" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert "ENV TECHNICAL_VECTORIZER_CHECKPOINT=/models/model_lines.weights" in dockerfile
    assert "EXPOSE 8091" in dockerfile


def test_technical_vectorizer_requirements_contract() -> None:
    reqs = (TECH_VEC_DIR / "requirements.txt").read_text(encoding="utf-8")
    lines = {
        line.strip() for line in reqs.splitlines() if line.strip() and not line.startswith("#")
    }
    assert "numpy==1.21.6" not in lines
    assert "numpy>=1.26,<2" in lines
    assert "fastapi>=0.115,<1" in lines
    assert "uvicorn[standard]>=0.34" in lines
    assert "pydantic>=2.7,<3" in lines
    assert "python-multipart>=0.0.18" in lines
    for pkg in ("cairocffi", "Rtree", "opencv-python-headless", "einops", "fvcore"):
        assert pkg in lines


def test_cad_kernel_dockerfile_contract() -> None:
    dockerfile = (CAD_KERNEL_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert (
        "FROM debian:sid@sha256:7469781d68f44940c9494eeba6e7ab89063947f794320d61c193bf027aeb7761"
        in dockerfile
    )
    assert (
        "ARG DEBIAN_SNAPSHOT_URL=http://snapshot.debian.org/archive/debian/20261201T000000Z"
        in dockerfile
    )
    assert "snapshot.debian.org" in dockerfile
    assert "Acquire::Check-Valid-Until=false" in dockerfile
    assert "freecad-common=1.1.3+dfsg-3" in dockerfile
    assert "freecad-python3=1.1.3+dfsg-3+b4" in dockerfile
    assert "USER cadkernel" in dockerfile
    assert "EXPOSE 8092" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile


def test_serve_numpy_shim_and_clip_to_box(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_mod, restore_numpy = _load_serve_module(monkeypatch)
    try:
        assert getattr(np, "bool") is np.bool_
        assert getattr(np, "int") is int
        assert getattr(np, "float") is float
        assert getattr(np, "object") is object

        # Partially out-of-bounds line clipped into [0, 64] x [0, 64]
        clipped = serve_mod._clip_to_box(np.array([-10.0, 32.0, 74.0, 32.0, 0.91, 2.5]))
        assert clipped.dtype == np.float64
        assert clipped.shape == (6,)
        assert np.allclose(clipped, [0.0, 32.0, 64.0, 32.0, 0.91, 2.5])

        # Completely outside line becomes NaNs
        dropped = serve_mod._clip_to_box(np.array([-20.0, -10.0, -5.0, -10.0, 0.9, 1.0]))
        assert dropped.shape == (6,)
        assert np.isnan(dropped).all()
    finally:
        restore_numpy()


def test_serve_serialize_state_dict_and_checkpoint_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_mod, restore_numpy = _load_serve_module(monkeypatch)
    try:
        ckpt = {
            "model_state_dict": {
                "hidden.transformer.layers.0.weight": "w0",
                "backbone.conv1.weight": "w1",
            }
        }
        migrated = serve_mod._serialize_state_dict(ckpt)
        state = migrated["model_state_dict"]
        assert "hidden.transformer.layers.0.weight" not in state
        assert state["hidden.decoder.transformer.layers.0.weight"] == "w0"
        assert state["backbone.conv1.weight"] == "w1"

        calls: list[dict] = []

        def _fake_load_new(path, **kwargs):
            calls.append(kwargs)
            return {"model_state_dict": {}}

        monkeypatch.setattr(serve_mod.torch, "load", _fake_load_new)
        serve_mod._load_checkpoint_file(pathlib.Path("/tmp/model.weights"))
        assert calls == [{"map_location": "cpu", "weights_only": False}]

        legacy_calls: list[dict] = []

        def _fake_load_legacy(path, **kwargs):
            legacy_calls.append(kwargs)
            if "weights_only" in kwargs:
                raise TypeError("unexpected keyword argument 'weights_only'")
            return {"model_state_dict": {}}

        monkeypatch.setattr(serve_mod.torch, "load", _fake_load_legacy)
        serve_mod._load_checkpoint_file(pathlib.Path("/tmp/model.weights"))
        assert legacy_calls == [
            {"map_location": "cpu", "weights_only": False},
            {"map_location": "cpu"},
        ]
    finally:
        restore_numpy()


def test_serve_cpu_fallback_on_gpu_oom(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    serve_mod, restore_numpy = _load_serve_module(monkeypatch)
    try:
        fake_ckpt = tmp_path / "model_lines.weights"
        fake_ckpt.write_bytes(b"stub")
        monkeypatch.setattr(serve_mod, "_CHECKPOINT", fake_ckpt)

        class _FakeParam:
            def __init__(self, dev):
                self.device = dev

        class _FakeModel:
            def __init__(self):
                self.device = serve_mod.torch.device("cpu")

            def to(self, dev):
                if dev.type == "cuda":
                    raise RuntimeError("CUDA out of memory. Tried to allocate 512.00 MiB")
                self.device = dev
                return self

            def load_state_dict(self, state):
                return None

            def eval(self):
                return self

            def parameters(self):
                return iter([_FakeParam(self.device)])

        monkeypatch.setattr(serve_mod, "load_model", lambda spec: _FakeModel())
        monkeypatch.setattr(serve_mod, "_DEVICE", serve_mod.torch.device("cuda"))
        monkeypatch.setattr(serve_mod, "_MODEL", None)
        monkeypatch.setattr(serve_mod, "_LOAD_ERROR", None)
        monkeypatch.setenv("TECHNICAL_VECTORIZER_CPU_FALLBACK", "1")

        loaded = serve_mod._load_model()
        assert loaded.device.type == "cpu"
        assert serve_mod._LOAD_ERROR is not None
        assert serve_mod._LOAD_ERROR["fallback_cpu"] is True
        assert serve_mod._LOAD_ERROR["broken_context"] is False

        health_payload = serve_mod.health()
        assert health_payload["ok"] is True
        assert health_payload["last_load_error"]["fallback_cpu"] is True

        # With fallback disabled, OOM propagates and records _LOAD_ERROR without CPU fallback.
        monkeypatch.setattr(serve_mod, "_MODEL", None)
        monkeypatch.setattr(serve_mod, "_LOAD_ERROR", None)
        monkeypatch.setenv("TECHNICAL_VECTORIZER_CPU_FALLBACK", "0")
        with pytest.raises(RuntimeError, match="out of memory"):
            serve_mod._load_model()
        assert serve_mod._LOAD_ERROR is not None
        assert serve_mod._LOAD_ERROR["broken_context"] is False
    finally:
        restore_numpy()


def test_serve_fp16_autocast_contract() -> None:
    source = (TECH_VEC_DIR / "serve.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert tree is not None
    assert "TECHNICAL_VECTORIZER_FP16" in source
    assert 'torch.autocast(device_type="cuda", dtype=torch.float16)' in source
    assert "weights_only=False" in source
