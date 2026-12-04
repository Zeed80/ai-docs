"""FastAPI inference server wrapping the vendored Deep Vectorization of
Technical Drawings line-primitive model (Egiazarian et al., ECCV 2020,
MPL-2.0, github.com/Vahe1994/Deep-Vectorization-of-Technical-Drawings —
vendored under ./vendor, unmodified, LICENSE preserved).

Replaces the from-scratch Drawing2CAD-style seq2seq model
(infra/cad-vectorizer): that model was trained ONLY on synthetic data and
never beat CV on real photos (recall ~0, see project notes). This service
wraps an ALREADY-TRAINED, openly licensed model built specifically for
raster-technical-drawing → vector-primitive recognition — the task class
the project's own research explicitly recommended, not the seq2seq/
command-generation class Drawing2CAD-style models target (those expect
vector input, not raster).

Zero-shot validated live against real test photos (2026-07-11): recall
+3.8..+23.5 points over the CV baseline on all 3 tested files, modest
precision cost. Only the "line" model is served — the companion "curve"
model was tested and found to hurt precision more than it helps recall on
this project's drawings (duplicate noisy Bezier approximations of straight
lines); circles/arcs stay on the CV path for now.

POST /vectorize takes a binarized ink PNG (same contract as
cad_recognize.cv.CvRecognizer.recognize — uint8, 255=ink) and returns line
segments, greedy patch-based detection rescaled back to the input's own
resolution. Never treated as ground truth by the caller — arbitrate against
CV exactly like the model this replaces.
"""

from __future__ import annotations

import gc
import io
import logging
import os
import pathlib
import sys
import threading
import time
from contextlib import nullcontext
from itertools import product
from typing import Annotated

import numpy as np

# Restore NumPy <1.24 scalar aliases referenced inside unmodified vendor/ modules.
for _np_alias, _np_target in (("bool", np.bool_), ("int", int), ("float", float), ("object", object)):
    if not hasattr(np, _np_alias):
        setattr(np, _np_alias, _np_target)

import torch
from fastapi import FastAPI, File, HTTPException, UploadFile
from PIL import Image
from pydantic import BaseModel

sys.path.insert(0, str(pathlib.Path(__file__).parent / "vendor"))

from merging.utils.merging_functions import assemble_vector_patches_lines
from util_files.geometric import liang_barsky_screen
from util_files.patchify import patchify
from vectorization import load_model

app = FastAPI(title="technical-vectorizer")
logger = logging.getLogger("technical_vectorizer")

_MODEL = None
_MODEL_LOCK = threading.Lock()
_LAST_USED = 0.0
# The model is only needed while digitizing a drawing; keeping it pinned in
# VRAM from container startup occupied ~1.4 GB indefinitely. Use lazy loading
# and idle unloading (same pattern as infra/vl-embedding); 0 disables unload
# (for example during batch digitization).
_IDLE_UNLOAD = float(os.environ.get("TECHNICAL_VECTORIZER_IDLE_UNLOAD", "600"))
_DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
_CHECKPOINT = pathlib.Path(os.environ.get("TECHNICAL_VECTORIZER_CHECKPOINT", "/models/model_lines.weights"))
_SPEC = str(
    pathlib.Path(__file__).parent
    / "vendor/vectorization/models/specs/resnet18_blocks3_bn_256__c2h__trans_heads4_feat256_blocks4_ffmaps512__h2o__out512.json"
)
_MODEL_OUTPUT_COUNT = 10
_PATCH_SIZE = 64
_MIN_CONFIDENCE = 0.3
_MIN_WIDTH = 0.5


class SegmentOut(BaseModel):
    x1: float
    y1: float
    x2: float
    y2: float
    confidence: float
    width: float


class VectorizeResponse(BaseModel):
    segments: list[SegmentOut]
    checkpoint_loaded: bool


def _serialize_state_dict(checkpoint: dict) -> dict:
    """The vendored model's Transformer decoder was renamed after these
    checkpoints were trained (hidden.transformer -> hidden.decoder.transformer)
    — same key migration the upstream notebooks apply before loading."""
    state = checkpoint["model_state_dict"]
    keys = [k for k in state if "hidden.transformer" in k]
    for k in keys:
        new_key = "hidden.decoder.transformer" + k[len("hidden.transformer"):]
        state[new_key] = state[k]
        del state[k]
    return checkpoint


# Last GPU load failure. "CUDA error: all CUDA-capable devices are busy or
# unavailable" while a GPU is free indicates a broken process CUDA context that
# cannot self-recover. Out-of-memory / contention happens when a sibling
# service holds the GPU and can fall back to CPU or retry once freed.
_LOAD_ERROR: dict | None = None
_BROKEN_CONTEXT = ("busy or unavailable", "unknown error", "initialization error")


def _note_load_failure(exc: BaseException) -> None:
    global _LOAD_ERROR
    text = str(exc)
    broken = any(marker in text for marker in _BROKEN_CONTEXT)
    _LOAD_ERROR = {"error": text[:300], "at": time.time(), "broken_context": broken}
    if broken:
        # Exit after returning 500 so Docker (restart: unless-stopped) restarts
        # the container with a fresh CUDA context.
        logger.error("technical_vectorizer_cuda_context_broken — restarting process")
        threading.Timer(1.0, lambda: os._exit(3)).start()


def _load_checkpoint_file(checkpoint_path: pathlib.Path) -> dict:
    """Load a serialized checkpoint on CPU across PyTorch <2.6 and 2.6+."""
    try:
        return torch.load(checkpoint_path, map_location="cpu", weights_only=False)
    except TypeError:
        return torch.load(checkpoint_path, map_location="cpu")


def _load_model():
    """Load the model on demand under lock so concurrent FastAPI thread-pool
    requests do not load weights twice."""
    global _MODEL, _LAST_USED, _LOAD_ERROR
    with _MODEL_LOCK:
        _LAST_USED = time.time()
        if _MODEL is not None:
            return _MODEL
        started = time.time()
        load_error_warning: dict | None = None
        accelerator_err = getattr(torch, "AcceleratorError", RuntimeError)
        try:
            model = load_model(_SPEC).to(_DEVICE)
        except (RuntimeError, accelerator_err) as exc:
            err_lower = str(exc).lower()
            cpu_fallback = os.environ.get("TECHNICAL_VECTORIZER_CPU_FALLBACK", "1") == "1"
            recoverable = "out of memory" in err_lower or "busy or unavailable" in err_lower
            if cpu_fallback and recoverable:
                load_error_warning = {
                    "error": str(exc)[:300],
                    "at": time.time(),
                    "broken_context": False,
                    "fallback_cpu": True,
                }
                logger.warning("technical_vectorizer_gpu_fallback_to_cpu error=%s", str(exc)[:300])
                model = load_model(_SPEC).to(torch.device("cpu"))
            else:
                _note_load_failure(exc)
                raise
        if _CHECKPOINT.exists():
            # Load onto CPU first because load_state_dict copies into the
            # target device parameters; loading straight onto CUDA would create
            # a second temporary copy in VRAM.
            checkpoint = _serialize_state_dict(_load_checkpoint_file(_CHECKPOINT))
            model.load_state_dict(checkpoint["model_state_dict"])
            app.state.checkpoint_loaded = True
        else:
            app.state.checkpoint_loaded = False
            logger.warning("technical_vectorizer_checkpoint_missing", extra={"path": str(_CHECKPOINT)})
        model.eval()
        _MODEL = model
        _LOAD_ERROR = load_error_warning
        first_param = next(model.parameters(), None)
        loaded_device = first_param.device if first_param is not None else _DEVICE
        logger.info(
            "technical_vectorizer_loaded seconds=%.1f device=%s",
            time.time() - started, loaded_device,
        )
        return model


def _unload_model() -> None:
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            return
        _MODEL = None
        # Run gc before empty_cache: nn.Module holds reference cycles, and
        # tensors remain alive until collected.
        gc.collect()
        if _DEVICE.type == "cuda":
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
        logger.info("technical_vectorizer_unloaded reason=idle")


def _idle_watch() -> None:
    # Poll faster than the idle window so short timeouts fire promptly.
    while True:
        time.sleep(5)
        try:
            if _MODEL is not None and _IDLE_UNLOAD > 0 and time.time() - _LAST_USED > _IDLE_UNLOAD:
                _unload_model()
        except Exception:
            # Keep the idle watcher alive rather than silently leaking VRAM.
            logger.exception("technical_vectorizer_idle_watch_failed")


_IDLE_THREAD = threading.Thread(target=_idle_watch, daemon=True)
_IDLE_THREAD.start()


@app.get("/health")
def health() -> dict:
    """Liveness only — intentionally does NOT load the model.

    Healthchecks run every 30s; loading weights here would pin ~1.4 GB of VRAM
    forever and defeat idle unloading. Deployment readiness is checked via
    checkpoint file presence.
    """
    if not _CHECKPOINT.exists():
        raise HTTPException(503, f"model checkpoint missing: {_CHECKPOINT}")
    if _LOAD_ERROR and _LOAD_ERROR.get("broken_context"):
        raise HTTPException(503, f"CUDA context broken: {_LOAD_ERROR['error']}")
    return {
        "ok": True,
        "device": str(_DEVICE),
        "checkpoint": str(_CHECKPOINT),
        "checkpoint_loaded": _CHECKPOINT.exists(),
        "loaded": _MODEL is not None,
        "idle_unload_seconds": _IDLE_UNLOAD,
        "idle_seconds": round(time.time() - _LAST_USED, 1) if _LAST_USED else None,
        # Expose watcher health so a hung model and a dead thread are distinguishable.
        "idle_watcher_alive": _IDLE_THREAD.is_alive(),
        # Surface the most recent load failure (e.g. VRAM OOM / CPU fallback).
        "last_load_error": _LOAD_ERROR,
    }


def _preprocess_patches(patches_rgb: np.ndarray) -> torch.Tensor:
    patch_height, patch_width = patches_rgb.shape[1:3]
    image = torch.as_tensor(patches_rgb).type(torch.float32).reshape(-1, patch_height, patch_width) / 255
    image = 1 - image
    mask = (image > 0).type(torch.float32)
    xs = np.arange(1, patch_width + 1, dtype=np.float32)[None].repeat(patch_height, 0) / patch_width
    ys = np.arange(1, patch_height + 1, dtype=np.float32)[..., None].repeat(patch_width, 1) / patch_height
    xs = torch.from_numpy(xs)[None]
    ys = torch.from_numpy(ys)[None]
    return torch.stack([image, xs * mask, ys * mask], dim=1)


def _split_to_patches(gray: np.ndarray, patch_size: int):
    rgb = gray[..., None].astype(np.float64)
    rgb_t = np.full((rgb.shape[0] + 33, rgb.shape[1] + 33, 1), 255.0)
    rgb_t[: rgb.shape[0], : rgb.shape[1], :] = rgb
    height, width, channels = rgb_t.shape
    patches = patchify(rgb_t, patch_size=(patch_size, patch_size, channels), step=patch_size)
    patches = patches.reshape((-1, patch_size, patch_size, channels))
    height_offsets = np.arange(0, height - patch_size, step=patch_size)
    width_offsets = np.arange(0, width - patch_size, step=patch_size)
    offsets = np.array(list(product(height_offsets, width_offsets)))
    return patches, offsets


def _clip_to_box(y_pred, box_size=(64, 64)):
    width, height = box_size
    bbox = (0, 0, width, height)
    point1, point2 = y_pred[:2], y_pred[2:4]
    try:
        clipped1, clipped2, _is_drawn = liang_barsky_screen(point1, point2, bbox)
    except Exception:  # noqa: BLE001 — degenerate line, drop it
        return np.asarray([np.nan] * len(y_pred))
    if clipped1 and clipped2:
        return np.concatenate([
            np.asarray(clipped1, dtype=np.float64),
            np.asarray(clipped2, dtype=np.float64),
            np.asarray(y_pred[4:], dtype=np.float64),
        ])
    return np.asarray([np.nan] * len(y_pred))


@app.post("/vectorize", response_model=VectorizeResponse)
async def vectorize(file: Annotated[UploadFile, File(...)]) -> VectorizeResponse:
    content = await file.read()
    try:
        img = Image.open(io.BytesIO(content)).convert("L")
    except Exception as exc:
        raise HTTPException(400, f"invalid image: {exc}") from exc

    arr = np.asarray(img)
    pad_h = (32 - arr.shape[0] % 32) % 32
    pad_w = (32 - arr.shape[1] % 32) % 32
    padded = np.full((arr.shape[0] + pad_h, arr.shape[1] + pad_w), 255, dtype=np.uint8)
    padded[: arr.shape[0], : arr.shape[1]] = arr

    model = _load_model()
    if not getattr(app.state, "checkpoint_loaded", False):
        raise HTTPException(503, f"model checkpoint not loaded: {_CHECKPOINT}")

    try:
        patches_rgb, offsets = _split_to_patches(padded, _PATCH_SIZE)
        patch_images = _preprocess_patches(patches_rgb)
        first_param = next(model.parameters(), None)
        run_device = first_param.device if first_param is not None else _DEVICE
        use_fp16 = (
            run_device.type == "cuda"
            and os.environ.get("TECHNICAL_VECTORIZER_FP16", "1") == "1"
        )
        outputs = []
        for start in range(0, patch_images.shape[0], 400):
            end = min(start + 400, patch_images.shape[0])
            batch = patch_images[start:end].to(run_device).float()
            with torch.no_grad(), (
                torch.autocast(device_type="cuda", dtype=torch.float16)
                if use_fp16
                else nullcontext()
            ):
                out = model(batch, _MODEL_OUTPUT_COUNT)
                outputs.append(out.detach().cpu().numpy())
        patches_vector = np.concatenate(outputs, axis=0) * _PATCH_SIZE

        clipped = np.array([_clip_to_box(row) for row in patches_vector.reshape(-1, 6)])
        clipped = clipped.reshape(-1, _MODEL_OUTPUT_COUNT, 6)
        primitives = assemble_vector_patches_lines(clipped, np.array(offsets)).reshape(-1, 6)
        primitives = primitives[~np.isnan(primitives).any(axis=1)]
        primitives = primitives[primitives[:, 4] > _MIN_CONFIDENCE]
        primitives = primitives[primitives[:, 5] > _MIN_WIDTH]
    except Exception as exc:  # any model failure must be a clear, loggable 500
        logger.exception("technical_vectorizer_inference_failed")
        raise HTTPException(500, f"model inference failed: {exc}") from exc

    segments = [
        SegmentOut(x1=float(p[0]), y1=float(p[1]), x2=float(p[2]), y2=float(p[3]),
                   confidence=float(min(1.0, max(0.0, p[4]))), width=float(p[5]))
        for p in primitives
    ]
    return VectorizeResponse(segments=segments, checkpoint_loaded=True)
