"""Tests for the graceful-degradation retry logic in the Celery task.

Focused on the branching this workstream added: a transient (node-unreachable)
error retries with backoff up to ``max_retries``, then gives up and marks the
record failed. Uses Celery's own eager-retry machinery (``.apply()``) rather
than hand-rolling a fake bound-task ``self`` — that keeps the test honest
about what Celery actually does with ``self.retry()``.
"""

from __future__ import annotations

import io

from PIL import Image

from app.ai.comfyui_client import ComfyUITransientError
from app.tasks import image_generation as img_gen_task


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    img = Image.new("RGB", (width, height), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _png_size(content: bytes) -> tuple[int, int]:
    from PIL import Image

    return Image.open(io.BytesIO(content)).size


def test_transient_error_retries_then_gives_up_and_marks_failed(monkeypatch):
    calls = {"n": 0}

    async def _raise_transient(generation_id, task_id):
        calls["n"] += 1
        raise ComfyUITransientError("ComfyUI node unreachable")

    monkeypatch.setattr(img_gen_task, "_run", _raise_transient)

    mark_failed_calls: list[str] = []

    async def _fake_mark_failed(gen_uuid, err, owner_sub=None):
        mark_failed_calls.append(err)

    monkeypatch.setattr(img_gen_task, "_mark_failed", _fake_mark_failed)

    result = img_gen_task.run_image_generation.apply(
        args=["00000000-0000-0000-0000-000000000001"]
    ).get(disable_sync_subtasks=False)

    # max_retries=3 on the task → 1 initial attempt + 3 retries = 4 calls,
    # then give up and mark failed exactly once (not on every retry).
    assert calls["n"] == 4
    assert len(mark_failed_calls) == 1
    assert "ComfyUI" in mark_failed_calls[0]
    assert "error" in result


def test_non_transient_error_is_not_retried(monkeypatch):
    """The wrapper only special-cases ComfyUITransientError — anything else
    (e.g. _run's own internal handling failing unexpectedly) fails the task
    immediately instead of being retried."""

    calls = {"n": 0}

    async def _raise_final(generation_id, task_id):
        calls["n"] += 1
        raise RuntimeError("not a ComfyUI transient issue")

    monkeypatch.setattr(img_gen_task, "_run", _raise_final)

    result = img_gen_task.run_image_generation.apply(args=["00000000-0000-0000-0000-000000000002"])

    assert calls["n"] == 1  # no retry attempted
    assert result.failed()


def test_apply_eskd_style_appends_to_user_prompt():
    prompt, negative = img_gen_task._apply_eskd_style("вал 50h6", "размытие")
    assert prompt.startswith("вал 50h6")
    assert "ЕСКД" in prompt
    assert "без рамки листа" in prompt and "без углового штампа" in prompt
    assert negative.startswith("размытие")
    assert "угловой штамп" in negative


def test_apply_eskd_style_handles_empty_prompt_and_negative():
    prompt, negative = img_gen_task._apply_eskd_style(None, None)
    assert prompt.startswith("технический чертёж по ЕСКД")
    assert negative == img_gen_task._ESKD_NEGATIVE_SUFFIX


def test_apply_quality_preset_fast_matches_existing_workflow_defaults():
    """ "fast" must reproduce exactly what every builtin workflow already
    ships with (steps=4, cfg=1, full Lightning LoRA) — it's a no-op for
    anyone not opting into "quality", not a behavior change."""
    values: dict = {}
    img_gen_task._apply_quality_preset(values, "fast")
    assert values == {"steps": 4, "cfg": 1.0, "lora_strength": 1.0}


def test_apply_quality_preset_quality_disables_lightning_lora():
    values: dict = {}
    img_gen_task._apply_quality_preset(values, "quality")
    assert values["lora_strength"] == 0.0
    assert values["steps"] > 4
    assert values["cfg"] > 1.0


def test_apply_quality_preset_none_or_unknown_leaves_values_untouched():
    values = {"prompt": "x"}
    img_gen_task._apply_quality_preset(values, None)
    assert values == {"prompt": "x"}
    img_gen_task._apply_quality_preset(values, "ultra-mega-mode")
    assert values == {"prompt": "x"}


def test_apply_quality_preset_never_overrides_an_explicit_value():
    """A user-chosen numeric steps/cfg/lora_strength always wins over the
    named preset — the preset only fills in what's still unset."""
    values = {"steps": 10, "cfg": 2.0}
    img_gen_task._apply_quality_preset(values, "fast")
    assert values["steps"] == 10  # not overwritten to the preset's 4
    assert values["cfg"] == 2.0  # not overwritten to the preset's 1.0
    assert values["lora_strength"] == 1.0  # unset -> filled from preset


def test_reconcile_result_size_skips_aspect_mismatch_to_avoid_vertical_compression():
    source = _png(800, 1200)
    result = _png(1024, 1024)

    out, changed, reason, before_size = img_gen_task._reconcile_result_size(result, source)

    assert changed is False
    assert reason == "aspect-mismatch"
    assert _png_size(out) == (1024, 1024)
    assert before_size == (1024, 1024)


def test_reconcile_result_size_resizes_only_when_aspect_matches():
    source = _png(800, 1200)
    result = _png(1210, 1800)

    out, changed, reason, before_size = img_gen_task._reconcile_result_size(result, source)

    assert changed is True
    assert reason == "resized"
    assert _png_size(out) == (1200, 1800)
    assert before_size == (1210, 1800)


def _jpeg_with_exif_orientation(w: int, h: int, orientation: int) -> bytes:
    img = Image.new("RGB", (w, h), "white")
    exif = Image.Exif()
    exif[274] = orientation
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def test_fit_image_for_comfy_bakes_exif_orientation_even_without_resize():
    raw_jpg = _jpeg_with_exif_orientation(600, 800, 6)  # visually 800x600
    out, fit_size, resized = img_gen_task._fit_image_for_comfy(raw_jpg)

    assert resized is False
    assert fit_size == (800, 600)
    decoded = Image.open(io.BytesIO(out))
    assert decoded.size == (800, 600)
    assert decoded.getexif().get(274) in (None, 1)


def test_reconcile_result_size_respects_exif_orientation_of_reference():
    source_jpg = _jpeg_with_exif_orientation(600, 800, 6)  # visually 800x600 (landscape)
    result_png = _png(1200, 900)  # matching 4:3 landscape aspect

    out, changed, reason, _ = img_gen_task._reconcile_result_size(result_png, source_jpg)

    assert changed is False
    assert reason == "same-size"
    assert _png_size(out) == (1200, 900)


def test_should_preprocess_cleanup_source_defaults_by_workflow_builtin():
    assert img_gen_task._should_preprocess_cleanup_source("cleanup", True, {}) is True
    assert img_gen_task._should_preprocess_cleanup_source("cleanup", False, {}) is False
    assert (
        img_gen_task._should_preprocess_cleanup_source(
            "cleanup", False, {"preprocess_source": True}
        )
        is True
    )
    assert (
        img_gen_task._should_preprocess_cleanup_source(
            "cleanup", True, {"preprocess_source": False}
        )
        is False
    )
    assert img_gen_task._should_preprocess_cleanup_source("edit", True, {}) is False


def test_upload_orientation_normalization_and_source_media_detection():
    from app.api.image_generation import (
        _detect_source_media_type_and_ext,
        _normalize_uploaded_raster_orientation,
    )

    raw_jpg = _jpeg_with_exif_orientation(300, 400, 6)
    norm_bytes, norm_ext, norm_ctype = _normalize_uploaded_raster_orientation(
        raw_jpg, "jpg", "image/jpeg"
    )
    assert norm_ext == "jpg"
    assert norm_ctype == "image/jpeg"
    img = Image.open(io.BytesIO(norm_bytes))
    assert img.size == (400, 300)
    assert img.getexif().get(274) in (None, 1)

    assert _detect_source_media_type_and_ext("a/b.jpg", norm_bytes) == ("image/jpeg", "jpg")
    assert _detect_source_media_type_and_ext("a/b.png", _png(10, 10)) == ("image/png", "png")
    assert _detect_source_media_type_and_ext("a/b.pdf", b"%PDF-1.7\n") == ("application/pdf", "pdf")


def test_comfy_input_budget_preserves_full_resolution_for_ideogram_workflows():
    ideogram_graph = {
        "58": {"class_type": "ImageScaleToTotalPixels", "inputs": {"megapixels": 4.0}},
        "59": {"class_type": "ReferenceMultiLatent", "inputs": {"resolution": "keep resolution"}},
    }
    max_side, max_pixels = img_gen_task._comfy_input_budget(ideogram_graph, {"megapixels": 4.0})
    assert max_side >= 3200
    assert max_pixels >= 4_500_000

    # A 2048x1536 (3.15 MP) drawing must NOT be downscaled before ComfyUI.
    src = _png(2048, 1536)
    _, fit_size, resized = img_gen_task._fit_image_for_comfy(
        src, max_side=max_side, max_pixels=max_pixels
    )
    assert resized is False
    assert fit_size == (2048, 1536)


def test_resolve_generation_seed_is_deterministic_for_cleanup_only():
    assert img_gen_task._resolve_generation_seed("cleanup", 0) == img_gen_task.CLEANUP_DEFAULT_SEED
    assert (
        img_gen_task._resolve_generation_seed("cleanup", None) == img_gen_task.CLEANUP_DEFAULT_SEED
    )
    assert img_gen_task._resolve_generation_seed("cleanup", 12345) == 12345

    gen_seeds = {img_gen_task._resolve_generation_seed("generate", 0) for _ in range(5)}
    assert len(gen_seeds) >= 2
    assert img_gen_task._resolve_generation_seed("generate", 777) == 777


def test_run_upscale_prefers_seedvr2_and_falls_back_to_esrgan(monkeypatch):
    import asyncio

    queued_graphs: list[dict] = []

    class _FakeClient:
        base_url = "http://fake-comfy:8188"

        async def upload_image(self, data: bytes, name: str) -> str:
            return name

        async def queue_workflow(self, graph: dict) -> str:
            queued_graphs.append(graph)
            return "pid-1"

        async def wait_for_result(self, prompt_id: str) -> list[dict]:
            return [{"filename": "up.png"}]

        async def fetch_image(self, out: dict) -> bytes:
            return _png(400, 300)

    monkeypatch.setattr("app.ai.cad_recognize.sheet_upscale.ensure_seedvr2_vram", lambda url: None)
    monkeypatch.setattr(img_gen_task, "_write_progress", lambda *a, **kw: None)

    seedvr2_info = {
        "SeedVR2Preprocess": {"input": {"required": {"resized_images": ["IMAGE"]}}},
        "SeedVR2Conditioning": {"input": {"required": {"model": ["MODEL"]}}},
        "SeedVR2PostProcessing": {"input": {"required": {"images": ["IMAGE"]}}},
        "ResizeImageMaskNode": {"input": {"required": {"input": ["IMAGE"]}}},
        "VAEEncodeTiled": {"input": {"required": {"pixels": ["IMAGE"]}}},
        "VAEDecodeTiled": {"input": {"required": {"samples": ["LATENT"]}}},
        "UNETLoader": {
            "input": {"required": {"unet_name": [["seedvr2_7b_int8_convrot.safetensors"]]}}
        },
        "VAELoader": {"input": {"required": {"vae_name": [["seedvr2_ema_vae_fp16.safetensors"]]}}},
    }
    out_seedvr2 = asyncio.run(
        img_gen_task._run_upscale(
            _FakeClient(), _png(200, 150), 2, seedvr2_info, "gen-1", operation="cleanup"
        )
    )
    assert _png_size(out_seedvr2) == (400, 300)
    assert any(n.get("class_type") == "SeedVR2Conditioning" for n in queued_graphs[-1].values())

    # Without SeedVR2 nodes, falls back to UpscaleModelLoader (4x-UltraSharp).
    esrgan_info = {
        "UpscaleModelLoader": {"input": {"required": {"model_name": [["4x-UltraSharp.pth"]]}}}
    }
    out_esrgan = asyncio.run(
        img_gen_task._run_upscale(
            _FakeClient(), _png(200, 150), 2, esrgan_info, "gen-2", operation="generate"
        )
    )
    assert _png_size(out_esrgan) == (400, 300)
    assert any(n.get("class_type") == "UpscaleModelLoader" for n in queued_graphs[-1].values())
