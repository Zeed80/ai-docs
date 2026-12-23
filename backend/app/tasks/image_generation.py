"""Celery task: run one ComfyUI image generation/edit job end-to-end.

Flow (mirrors the drawing_analysis task shape — async body via run_async):
    record → running
    upload source/mask images to ComfyUI
    build graph from the workflow template (inject prompt/image/mask/seed)
    queue → poll → fetch result
    store result + thumbnail in MinIO
    record → done, push "готово" (or → failed, push error)

Generation is draft-first: the result is a version node the human keeps or
re-iterates; there is no approval gate.
"""

from __future__ import annotations

import io
import random
import uuid

import structlog

from app.tasks.async_runner import run_async
from app.tasks.celery_app import celery_app

logger = structlog.get_logger()

_RESULT_BUCKET_PREFIX = "image-gen"
CLEANUP_DEFAULT_SEED = 42


def _resolve_generation_seed(operation: str, raw_seed) -> int:
    """Resolve effective seed: deterministic canonical seed for technical
    drawing ``cleanup`` when seed is 0/None, random for creative modes."""
    if raw_seed:
        return int(raw_seed)
    if operation == "cleanup":
        return CLEANUP_DEFAULT_SEED
    return random.randint(1, 2**31 - 1)


class StudioResourceBusy(RuntimeError):
    """A shared studio resource is busy; retry without marking the job failed."""


def _progress_key(gen_id: str) -> str:
    return f"studio:progress:{gen_id}"


def _write_progress(gen_id: str, value, maximum, node=None) -> None:
    """Store live sampling progress in Redis (TTL 3m) for the UI to poll —
    lighter than a DB write per step. Best-effort."""
    import json

    try:
        from app.utils.redis_client import get_sync_redis

        pct = int(round(100 * value / maximum)) if value and maximum else 0
        get_sync_redis().set(
            _progress_key(gen_id),
            json.dumps(
                {
                    "value": value,
                    "max": maximum,
                    "pct": pct,
                    "node": node,
                    "ts": __import__("time").time(),
                }
            ),
            ex=180,
        )
    except Exception:  # noqa: BLE001
        pass


def _clear_progress(gen_id: str) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().delete(_progress_key(gen_id))
    except Exception:  # noqa: BLE001
        pass


def read_progress(gen_id: str) -> dict | None:
    """Used by the API's _gen_out to surface progress for a running gen."""
    import json

    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_progress_key(gen_id))
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None


def _comfy_input_budget(graph_template: dict, params: dict) -> tuple[int, int]:
    """Choose ``(max_side, max_pixels)`` for ``_fit_image_for_comfy``.

    Workflows with ``ReferenceMultiLatent`` or ``ImageScaleToTotalPixels``
    resize inside ComfyUI to their target ``megapixels`` — pre-crushing a
    3-4 MP camera scan down to 1.25 MP destroys small Cyrillic dimension
    numbers before the VAE ever sees them. Direct-VAEEncode graphs still get a
    safe 24 GB VRAM cap (2.2 MP / 2048 px).
    """
    has_internal_scaler = False
    default_mp: float | None = None
    for node in (graph_template or {}).values():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type")
        inputs = node.get("inputs") or {}
        if cls == "ImageScaleToTotalPixels":
            has_internal_scaler = True
            if isinstance(inputs.get("megapixels"), (int, float)):
                default_mp = float(inputs["megapixels"])
        elif cls == "ReferenceMultiLatent":
            has_internal_scaler = True
            if isinstance(inputs.get("resolution.megapixels"), (int, float)):
                default_mp = float(inputs["resolution.megapixels"])

    if has_internal_scaler:
        raw_mp = params.get("megapixels", default_mp if default_mp is not None else 4.0)
        try:
            target_mp = max(1.0, min(8.0, float(raw_mp)))
        except (TypeError, ValueError):
            target_mp = 4.0
        max_pixels = max(4_500_000, int(target_mp * 1_048_576 * 1.15))
        max_side = max(3200, int((max_pixels * 2.5) ** 0.5))
        return max_side, max_pixels
    return 2048, 2_200_000


def _apply_ideogram46_json_caption(
    graph: dict,
    inject_map: dict,
    operation: str,
    *,
    has_reference: bool,
    flat_2d: bool = True,
) -> dict:
    """When queueing an Ideogram 4.6 graph with Magic Prompt switched off,
    normalize/minify the active prompt text into Ideogram 4.6's exact DiT
    training JSON format."""
    from app.ai.ideogram_prompt import (
        ensure_ideogram46_caption,
        is_ideogram4_graph,
        is_magic_prompt_enabled,
    )

    if not is_ideogram4_graph(graph) or is_magic_prompt_enabled(graph):
        return graph

    prompt_target = (inject_map or {}).get("prompt")
    targets = prompt_target if isinstance(prompt_target, list) else [prompt_target]
    for tgt in targets:
        if not isinstance(tgt, dict):
            continue
        nid = str(tgt.get("node") or "")
        inp = str(tgt.get("input") or "")
        node = graph.get(nid)
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        raw_val = node["inputs"].get(inp)
        if isinstance(raw_val, str):
            node["inputs"][inp] = ensure_ideogram46_caption(
                raw_val,
                operation,
                has_reference=has_reference,
                flat_2d=flat_2d,
                pretty=False,
            )
    return graph


def _fit_image_for_comfy(
    content: bytes,
    *,
    max_side: int = 1280,
    max_pixels: int = 1_250_000,
) -> tuple[bytes, tuple[int, int], bool]:
    """Cap image-to-image inputs before ComfyUI.

    User-selected generated results may be 2x/4x upscaled. Qwen/Flux edit
    graphs can encode that raw image into a huge latent and OOM a 24GB GPU.
    Keep the stored source intact, but send a bounded working copy to ComfyUI.
    """
    from PIL import Image as _PILImage
    from PIL import ImageOps as _PILImageOps

    raw_img = _PILImage.open(io.BytesIO(content))
    needs_transpose = raw_img.getexif().get(274) not in (None, 1)
    img = _PILImageOps.exif_transpose(raw_img).convert("RGB")
    w, h = img.size
    scale = min(1.0, max_side / max(w, h), (max_pixels / max(w * h, 1)) ** 0.5)
    if scale >= 0.999 and not needs_transpose:
        return content, (w, h), False
    if scale >= 0.999:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), (w, h), False
    target = (
        max(64, round(w * scale / 8) * 8),
        max(64, round(h * scale / 8) * 8),
    )
    resized = img.resize(target, _PILImage.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    return buf.getvalue(), target, True


def _resize_mask_for_comfy(content: bytes, size: tuple[int, int]) -> bytes:
    from PIL import Image as _PILImage
    from PIL import ImageOps as _PILImageOps

    img = _PILImage.open(io.BytesIO(content))
    img = _PILImageOps.exif_transpose(img).convert("L")
    if img.size == size:
        return content
    img = img.resize(size, _PILImage.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _reconcile_result_size(
    result_bytes: bytes,
    ref_bytes: bytes,
    *,
    aspect_tolerance: float = 0.015,
) -> tuple[bytes, bool, str, tuple[int, int] | None]:
    """Resize image-to-image results only when that cannot distort geometry.

    ComfyUI workflows may intentionally emit a model-native bucket. Forcing
    every result into the source aspect ratio stretches non-standard sheets;
    keep such results untouched and only resize when source/result aspects are
    already effectively the same.

    Returns the original (pre-resize) result size alongside the outcome so
    callers that just want it for logging don't need to decode the PNG again.
    """
    from PIL import Image as _PILImage
    from PIL import ImageOps as _PILImageOps

    ref_w, ref_h = _PILImageOps.exif_transpose(_PILImage.open(io.BytesIO(ref_bytes))).size
    out_img = _PILImage.open(io.BytesIO(result_bytes))
    out_w, out_h = out_img.size
    original_size = (out_w, out_h)
    if min(ref_w, ref_h, out_w, out_h) <= 0:
        return result_bytes, False, "invalid-size", original_size
    ref_aspect = ref_w / ref_h
    out_aspect = out_w / out_h
    delta = abs(ref_aspect - out_aspect) / max(ref_aspect, out_aspect)
    if delta > aspect_tolerance:
        return result_bytes, False, "aspect-mismatch", original_size

    # Match the source's frame at the diffusion's own resolution, preserving
    # aspect. This is only safe after the aspect check above.
    scale = max(max(out_img.size) / max(ref_w, ref_h), 1.0)
    target = (round(ref_w * scale), round(ref_h * scale))
    if out_img.size == target:
        return result_bytes, False, "same-size", original_size
    resized = out_img.convert("RGB").resize(target, _PILImage.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    return buf.getvalue(), True, "resized", original_size


# Applied to every diffusion prompt (generate/edit/cleanup/inpaint — everything
# that isn't the deterministic `techdraw` path). Two things diffusion won't do
# on its own: (1) draw in ЕСКД line conventions rather than a generic "blueprint"
# look, (2) leave off a sheet frame/title block — which it can't render legibly
# anyway (see text_preserve.py: diffusion garbles text every time), so asking it
# not to attempt one avoids wasted/corrupted content instead of just tolerating it.
_ESKD_STYLE_SUFFIX = (
    ", технический чертёж по ЕСКД: чёрно-белая линейная графика на белом фоне, "
    "сплошные основные линии контура, тонкие сплошные линии для размеров, "
    "штрихпунктирные осевые и центровые линии, штриховка сечений под 45°, "
    "без рамки листа, без углового штампа, без основной надписи, без таблицы"
)
_ESKD_NEGATIVE_SUFFIX = (
    "рамка листа, угловой штамп, основная надпись, таблица спецификации, "
    "цветной фон, размытие, водяной знак"
)


def _apply_eskd_style(prompt: str | None, negative: str | None) -> tuple[str, str]:
    p = (prompt or "").strip()
    n = (negative or "").strip()
    style_marker = "технический чертёж по ЕСКД"
    negative_marker = "рамка листа"
    if p and style_marker not in p:
        p = f"{p}{_ESKD_STYLE_SUFFIX}"
    elif not p:
        p = _ESKD_STYLE_SUFFIX.lstrip(", ")
    if n and negative_marker not in n:
        n = f"{n}, {_ESKD_NEGATIVE_SUFFIX}"
    elif not n:
        n = _ESKD_NEGATIVE_SUFFIX
    return p, n


# "fast" (default, unchanged): Lightning-4steps LoRA at full strength, cfg=1
# — the values every builtin edit/cleanup/inpaint workflow already ships
# with. "quality": no Lightning LoRA (strength 0 — LoraLoaderModelOnly at 0
# is a no-op passthrough of the base model, no graph restructuring needed),
# real step count and CFG. Measured live across 6+ same-instruction runs at
# different seeds ("remove this chamfer" on a real shaft drawing): "fast"
# never once performed the requested edit (0/6); "quality" performed it in
# roughly half its runs. Diffusion sampling isn't seed-deterministic on this
# server even at a fixed seed, so "quality" meaningfully raises the odds of
# the model actually doing what was asked — it does not guarantee it. Not
# worth defaulting on for every request given the ~7-8x time cost; exposed
# as an explicit studio toggle instead.
_QUALITY_PRESETS: dict[str, dict[str, float]] = {
    "fast": {"steps": 4, "cfg": 1.0, "lora_strength": 1.0},
    "quality": {"steps": 25, "cfg": 3.0, "lora_strength": 0.0},
}


def _apply_quality_preset(values: dict, quality: str | None) -> None:
    """Fill in steps/cfg/lora_strength from the named preset — but never
    override a value the caller already set explicitly (a user-chosen
    numeric steps/cfg/lora_strength always wins over the named preset)."""
    preset = _QUALITY_PRESETS.get(quality or "")
    if not preset:
        return
    for key, val in preset.items():
        values.setdefault(key, val)


@celery_app.task(
    bind=True,
    name="image_generation.run_image_generation",
    max_retries=3,
    soft_time_limit=2400,  # HD tiled cleanup runs 4-6 diffusions (~10-20 min)
    time_limit=2460,
)
def run_image_generation(self, generation_id: str) -> dict:
    from app.ai.comfyui_client import ComfyUITransientError

    try:
        return run_async(_run(generation_id, self.request.id))
    except StudioResourceBusy as exc:
        backoff = 90 + random.randint(0, 30)
        logger.info(
            "image_gen_waiting_resource_retry",
            generation_id=generation_id,
            retry=self.request.retries + 1,
            countdown=backoff,
            error=str(exc),
        )
        raise self.retry(exc=exc, countdown=backoff, max_retries=None)
    except ComfyUITransientError as exc:
        if self.request.retries < self.max_retries:
            backoff = min(120, (2**self.request.retries) * 10) + random.randint(0, 5)
            logger.warning(
                "image_gen_transient_retry",
                generation_id=generation_id,
                retry=self.request.retries + 1,
                countdown=backoff,
                error=str(exc),
            )
            raise self.retry(exc=exc, countdown=backoff)
        logger.warning("image_gen_retries_exhausted", generation_id=generation_id, error=str(exc))
        run_async(
            _mark_failed(
                uuid.UUID(generation_id),
                f"ComfyUI недоступен после нескольких попыток: {exc}",
            )
        )
        return {"error": str(exc)}


def _pick_upscale_model(object_info: dict) -> str | None:
    """Choose an upscale model available on the node. Prefer a sharp
    line-art-friendly one (UltraSharp / 4x) — ideal for technical drawings."""
    from app.ai.comfyui_models import extract_combo_options

    try:
        mn = object_info["UpscaleModelLoader"]["input"]["required"]["model_name"]
        models = extract_combo_options(mn)
    except Exception:  # noqa: BLE001
        return None
    if not models:
        return None
    for pref in ("ultrasharp", "4x", "esrgan"):
        for m in models:
            if pref in m.lower():
                return m
    return models[0]


async def _run_upscale(
    client,
    image_bytes: bytes,
    factor: int,
    object_info: dict,
    generation_id: str,
    *,
    operation: str = "generate",
) -> bytes:
    """Unified high-quality upscale of the FINAL result — mode-agnostic
    (runs on the produced image for generate/edit/cleanup/inpaint/techdraw).

    Prefers the same SeedVR2 7B tiled upscaler (+ RGB tile-agreement safeguard
    on technical drawings) used in CAD digitization when SeedVR2 nodes and
    weights are installed on ComfyUI; falls back to UpscaleModelLoader
    (4x-UltraSharp / ESRGAN) on servers without SeedVR2.
    Best-effort: any failure keeps the un-upscaled result."""
    import asyncio as _asyncio
    import math as _math

    import numpy as _np
    from PIL import Image as _PILImage
    from PIL import ImageOps as _PILImageOps

    from app.ai.cad_recognize.sheet_upscale import (
        MAX_SIDE_PX,
        build_seedvr2_upscale_workflow,
        ensure_seedvr2_vram,
        fill_hollow_strokes,
        has_seedvr2_support,
        patch_disagreeing_rgb,
    )

    src_img = _PILImageOps.exif_transpose(_PILImage.open(io.BytesIO(image_bytes))).convert("RGB")
    w, h = src_img.size
    effective_scale = min(float(factor), MAX_SIDE_PX / float(max(w, h, 1)))
    if effective_scale <= 1.02:
        logger.info(
            "upscale_skipped_at_max_side",
            generation_id=generation_id,
            size=[w, h],
            factor=factor,
        )
        return image_bytes

    target_w = max(1, round(w * effective_scale))
    target_h = max(1, round(h * effective_scale))

    if has_seedvr2_support(object_info):
        sr_multiplier = max(2, min(int(_math.ceil(effective_scale)), 4))
        _write_progress(generation_id, None, None, node="SeedVR2")
        if hasattr(client, "base_url") and client.base_url:
            await _asyncio.to_thread(ensure_seedvr2_vram, client.base_url)

        src_buf = io.BytesIO()
        src_img.save(src_buf, format="PNG")
        name = await client.upload_image(src_buf.getvalue(), f"upscale_{generation_id}.png")
        graph = build_seedvr2_upscale_workflow(name, sr_multiplier, object_info)
        prompt_id = await client.queue_workflow(graph)
        progress_task = None
        if hasattr(client, "stream_progress"):
            progress_task = _asyncio.create_task(
                client.stream_progress(
                    prompt_id,
                    lambda p: _write_progress(generation_id, p["value"], p["max"], "SeedVR2"),
                )
            )
        try:
            outputs = await client.wait_for_result(prompt_id)
        finally:
            if progress_task is not None:
                progress_task.cancel()
        raw_upscaled = await client.fetch_image(outputs[0])
        up_img = _PILImage.open(io.BytesIO(raw_upscaled)).convert("RGB")
        if sr_multiplier >= 5:
            up_img = _PILImage.fromarray(fill_hollow_strokes(_np.asarray(up_img), sr_multiplier))
        if up_img.size != (target_w, target_h):
            up_img = up_img.resize((target_w, target_h), _PILImage.LANCZOS)

        patched_tiles = 0
        if operation in ("cleanup", "edit", "eskd"):
            up_arr, patched_tiles, _agr = patch_disagreeing_rgb(
                _np.asarray(src_img), _np.asarray(up_img)
            )
            up_img = _PILImage.fromarray(up_arr)

        out_buf = io.BytesIO()
        up_img.save(out_buf, format="PNG")
        logger.info(
            "upscaled",
            generation_id=generation_id,
            engine="seedvr2",
            factor=factor,
            sr_multiplier=sr_multiplier,
            patched_tiles=patched_tiles,
            from_size=[w, h],
            to=[target_w, target_h],
        )
        return out_buf.getvalue()

    model_name = _pick_upscale_model(object_info)
    if not model_name:
        logger.warning("upscale_no_model", generation_id=generation_id)
        return image_bytes

    _write_progress(generation_id, None, None, node="upscale")
    name = await client.upload_image(image_bytes, f"upscale_{generation_id}.png")
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": name}},
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": model_name}},
        "3": {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]},
        },
        # Lanczos-resize the model output to the EXACT requested size (the
        # model's native factor may be 4x; this lands 2x/3x precisely and
        # trims any rounding).
        "4": {
            "class_type": "ImageScale",
            "inputs": {
                "image": ["3", 0],
                "upscale_method": "lanczos",
                "width": target_w,
                "height": target_h,
                "crop": "disabled",
            },
        },
        "5": {
            "class_type": "SaveImage",
            "inputs": {"images": ["4", 0], "filename_prefix": "upscaled"},
        },
    }
    prompt_id = await client.queue_workflow(graph)
    outputs = await client.wait_for_result(prompt_id)
    upscaled = await client.fetch_image(outputs[0])
    logger.info(
        "upscaled",
        generation_id=generation_id,
        engine="esrgan",
        model=model_name,
        factor=factor,
        from_size=[w, h],
        to=[target_w, target_h],
    )
    return upscaled


def _make_thumbnail(content: bytes, max_px: int = 480) -> bytes | None:
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(content))
        img = img.convert("RGB")
        img.thumbnail((max_px, max_px))
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.warning("image_gen_thumbnail_failed", error=str(exc))
        return None


async def _resolve_workflow(db, gen):
    """Return the ComfyWorkflow for this job (pinned id, else enabled builtin)."""
    from sqlalchemy import select

    from app.db.models import ComfyWorkflow

    if gen.workflow_id:
        wf = await db.get(ComfyWorkflow, gen.workflow_id)
        if wf and (wf.is_builtin or wf.owner_sub in (None, gen.owner_sub)):
            return wf
        return None
    # Fall back to the first enabled workflow matching the operation.
    row = (
        await db.execute(
            select(ComfyWorkflow)
            .where(
                ComfyWorkflow.operation == gen.operation,
                ComfyWorkflow.enabled.is_(True),
            )
            .order_by(ComfyWorkflow.is_builtin.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return row


async def _mark_failed(gen_uuid: uuid.UUID, err: str, owner_sub: str | None = None) -> None:
    """Persist a final (non-retryable) failure + best-effort push notification."""
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import push, studio_queue

    factory = _get_session_factory()
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if not gen:
            return
        gen.status = ImageGenStatus.failed
        gen.error = err[:2000]
        job = await studio_queue.job_for_generation(db, gen_uuid)
        await studio_queue.mark_job_failed(db, job, error=err)
        await db.commit()
        _clear_progress(str(gen_uuid))
        target_owner = owner_sub or gen.owner_sub
        if target_owner:
            try:
                await push.push_to_user(
                    db=db,
                    user_sub=target_owner,
                    title="Ошибка генерации изображения",
                    body=err[:200],
                    action_url=f"/studio?job={job.id}" if job else f"/studio?id={gen_uuid}",
                    notification_type="image_failed",
                )
            except Exception:  # noqa: BLE001
                pass


_HD_MAX_LONG_SIDE = 2600  # ~4 tiles for A4/A3 sheets; keeps runtime sane


async def _is_cancelled(gen_uuid: uuid.UUID) -> bool:
    from app.db.models import ImageGeneration, ImageGenStatus, StudioJobStatus
    from app.db.session import _get_session_factory
    from app.services import studio_queue

    factory = _get_session_factory()
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen and gen.status == ImageGenStatus.cancelled:
            return True
        job = await studio_queue.job_for_generation(db, gen_uuid)
        return bool(
            job and job.status in {StudioJobStatus.cancel_requested, StudioJobStatus.cancelled}
        )


async def _mark_cancelled(
    gen_uuid: uuid.UUID, reason: str = "Задача отменена пользователем."
) -> None:
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import studio_queue

    factory = _get_session_factory()
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen:
            gen.status = ImageGenStatus.cancelled
            gen.error = reason
        job = await studio_queue.job_for_generation(db, gen_uuid)
        await studio_queue.mark_job_cancelled(db, job, error=reason)
        await db.commit()
        _clear_progress(str(gen_uuid))


async def _run_hd_tiles(
    client,
    graph_template: dict,
    inject_map: dict,
    values: dict,
    source_bytes: bytes,
    object_info: dict,
    generation_id: str,
) -> tuple[bytes, str]:
    """Upscale the sheet, diffuse it tile by tile through the SAME workflow
    graph and stitch with seam blending. Returns (png_bytes, last_prompt_id)."""
    import io as _io

    from PIL import Image as _PILImage
    from PIL import ImageOps as _PILImageOps

    from app.ai.comfyui_client import build_workflow
    from app.ai.comfyui_models import auto_resolve_models
    from app.ai.hd_tiles import split_tiles, stitch_tiles

    src = _PILImageOps.exif_transpose(_PILImage.open(_io.BytesIO(source_bytes))).convert("RGB")
    scale = min(2.0, _HD_MAX_LONG_SIDE / max(src.size))
    if scale > 1.0:
        src = src.resize((round(src.width * scale), round(src.height * scale)), _PILImage.LANCZOS)
    width, height = src.size
    boxes = split_tiles(width, height)
    logger.info(
        "hd_tiles_start", generation_id=generation_id, size=[width, height], tiles=len(boxes)
    )

    rendered = []
    prompt_id = ""
    for idx, box in enumerate(boxes):
        crop = src.crop(box)
        buf = _io.BytesIO()
        crop.save(buf, format="PNG")
        tile_name = await client.upload_image(buf.getvalue(), f"hd_{generation_id}_{idx}.png")
        tile_values = dict(values)
        tile_values["image"] = tile_name
        if "megapixels" in inject_map or "megapixels" in tile_values:
            try:
                tile_values["megapixels"] = min(float(tile_values.get("megapixels") or 1.5), 1.5)
            except (TypeError, ValueError):
                tile_values["megapixels"] = 1.5
        graph = build_workflow(graph_template, inject_map, tile_values)
        graph = _apply_ideogram46_json_caption(graph, inject_map, "cleanup", has_reference=True)
        graph, missing = auto_resolve_models(graph, object_info)
        if missing:
            raise RuntimeError(f"HD: не хватает моделей: {missing}")
        prompt_id = await client.queue_workflow(graph)
        outputs = await client.wait_for_result(prompt_id)
        tile_png = await client.fetch_image(outputs[0])
        rendered.append((box, _PILImage.open(_io.BytesIO(tile_png))))
        logger.info("hd_tile_done", generation_id=generation_id, tile=idx + 1, total=len(boxes))

    stitched = stitch_tiles(width, height, rendered)
    out = _io.BytesIO()
    stitched.save(out, format="PNG")
    return out.getvalue(), prompt_id


def _should_preprocess_cleanup_source(operation: str, wf_is_builtin: bool, params: dict) -> bool:
    """Decide whether to run classical-CV dewarp/deskew/CLAHE before diffusion.

    Builtin cleanup workflows expect pre-conditioned sheets, whereas custom
    imported ComfyUI workflows (e.g. Ideogram 4.6 / Flux.2 edit graphs) handle
    perspective/stain cleanup themselves and can be badly cropped by classical
    paper-saturation dewarping on yellowed blueprints. Callers can still
    override via ``params["preprocess_source"]``.
    """
    if operation != "cleanup":
        return False
    override = params.get("preprocess_source")
    if isinstance(override, bool):
        return override
    if isinstance(override, str):
        low = override.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return bool(wf_is_builtin)


async def _run(generation_id: str, task_id: str | None) -> dict:
    from app.ai.comfyui_client import (
        ComfyUIClient,
        ComfyUIError,
        ComfyUITransientError,
        build_workflow,
    )
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import studio_queue
    from app.storage import download_file, upload_file

    factory = _get_session_factory()
    gen_uuid = uuid.UUID(generation_id)

    # ── Load job + mark running ──────────────────────────────────────────────
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if not gen:
            return {"error": "generation not found"}
        job = await studio_queue.job_for_generation(db, gen_uuid)
        job_status = (
            job.status.value
            if job and hasattr(job.status, "value")
            else (str(job.status) if job else None)
        )
        if gen.status == ImageGenStatus.cancelled or (
            job_status in {"cancel_requested", "cancelled"}
        ):
            await _mark_cancelled(gen_uuid)
            return {"cancelled": True}
        wf = await _resolve_workflow(db, gen)
        if not wf:
            gen.status = ImageGenStatus.failed
            gen.error = "Не найден воркфлоу для операции."
            await studio_queue.mark_job_failed(db, job, error=gen.error)
            await db.commit()
            return {"error": "no workflow"}

        try:
            from app.ai import gpu_lock

            if gpu_lock.is_locked():
                gen.status = ImageGenStatus.queued
                await studio_queue.mark_job_waiting(db, job, reason=gpu_lock.LOCK_MESSAGE)
                await db.commit()
                raise StudioResourceBusy(gpu_lock.LOCK_MESSAGE)
        except StudioResourceBusy:
            raise
        except Exception:  # noqa: BLE001 — Redis hiccup must not block generation
            pass

        gen.status = ImageGenStatus.running
        gen.celery_task_id = task_id
        gen.workflow_snapshot = {
            "id": str(wf.id),
            "key": wf.key,
            "title": wf.title,
            "operation": wf.operation,
            "base_family": wf.base_family,
            "is_builtin": wf.is_builtin,
            "graph": wf.graph or {},
            "inject_map": wf.inject_map or {},
            "params_schema": wf.params_schema or {},
        }
        await studio_queue.mark_job_running(db, job, task_id=task_id)
        await db.commit()

        owner_sub = gen.owner_sub
        operation = gen.operation
        wf_is_builtin = bool(wf.is_builtin)
        prompt = gen.prompt
        negative = gen.negative_prompt
        params = dict(gen.params or {})
        # Custom workflows (trained-LoRA clones) ship their own tuned
        # steps/cfg/strengths — the generic fast/quality preset would
        # override them (confirmed live: "Быстро" re-enabled the Lightning
        # LoRA node in a v2-LoRA clone via the inherited inject_map).
        if not wf.is_builtin:
            params.pop("quality", None)
        # Workflow-declared parameter defaults (params_schema.*.default) fill
        # anything the caller didn't set — this is how custom workflows (e.g.
        # trained-LoRA clones) carry their own tuned behaviour, like
        # postprocess="text_only", without frontend changes.
        for key, spec in (wf.params_schema or {}).items():
            if isinstance(spec, dict) and "default" in spec:
                params.setdefault(key, spec["default"])
        source_paths = list(gen.source_image_paths or [])
        mask_path = gen.mask_path
        existing_prompt_id = gen.comfyui_prompt_id
        graph_template = dict(wf.graph or {})
        inject_map = dict(wf.inject_map or {})

    # ── Run on ComfyUI ───────────────────────────────────────────────────────
    try:
        client = ComfyUIClient.from_registry()
        if not await client.health():
            raise ComfyUITransientError(
                "ComfyUI сервер сейчас недоступен. Попробуйте ещё раз через минуту "
                "или обратитесь к администратору."
            )

        # ── Fast-path: reuse an already-running or already-completed ComfyUI prompt ──
        # Protects against duplicate 6-minute GPU runs when a worker restarts or
        # retries after a transient error/timeout while ComfyUI kept executing.
        reused_result_bytes: bytes | None = None
        reused_prompt_id: str | None = None
        if existing_prompt_id and not (params.get("hd") and operation == "cleanup"):
            try:
                prev_hist = await client.get_history_entry(existing_prompt_id)
                if prev_hist:
                    prev_status = prev_hist.get("status") or {}
                    if (
                        not client._status_has_error(prev_status)
                        and prev_status.get("completed") is True
                    ):
                        prev_outputs = client._extract_outputs(
                            prev_hist.get("outputs") or {}, include_temp_fallback=True
                        )
                        if prev_outputs:
                            reused_result_bytes = await client.fetch_image(prev_outputs[0])
                            reused_prompt_id = existing_prompt_id
                            logger.info(
                                "image_gen_reused_completed_comfy_prompt",
                                generation_id=generation_id,
                                prompt_id=existing_prompt_id,
                            )
                elif await client.is_prompt_in_queue(existing_prompt_id) is True:
                    import asyncio as _asyncio

                    logger.info(
                        "image_gen_reattached_active_comfy_prompt",
                        generation_id=generation_id,
                        prompt_id=existing_prompt_id,
                    )
                    progress_task = _asyncio.create_task(
                        client.stream_progress(
                            existing_prompt_id,
                            lambda p: _write_progress(
                                generation_id, p["value"], p["max"], p["node"]
                            ),
                        )
                    )
                    try:
                        prev_outputs = await client.wait_for_result(
                            existing_prompt_id,
                            should_cancel=lambda: _is_cancelled(gen_uuid),
                        )
                    finally:
                        progress_task.cancel()
                    reused_result_bytes = await client.fetch_image(prev_outputs[0])
                    reused_prompt_id = existing_prompt_id
            except Exception as exc:  # noqa: BLE001 — fall through to fresh queue
                logger.warning(
                    "image_gen_reuse_check_failed",
                    generation_id=generation_id,
                    prompt_id=existing_prompt_id,
                    error=str(exc)[:200],
                )

        if reused_result_bytes is not None and reused_prompt_id is not None:
            prompt_id = reused_prompt_id
            result_bytes = reused_result_bytes
            object_info = await client.object_info()
            if _should_preprocess_cleanup_source(operation, wf_is_builtin, params) and source_paths:
                try:
                    from app.ai.drawing_cleanup import enhance_source_for_diffusion

                    enhanced_source = enhance_source_for_diffusion(download_file(source_paths[0]))
                except Exception:  # noqa: BLE001
                    enhanced_source = None
        else:
            # Ollama and ComfyUI share the one GPU. A resident LLM (Ollama keeps a
            # model warm after agent/OCR calls — ~20GB for gemma4:31b) leaves no
            # room for the diffusion model and the run OOMs. Evict Ollama weights
            # first; they reload on the next inference request. Best-effort.
            try:
                from app.ai import gpu_lock

                gpu_lock.unload_llm_servers()
            except Exception:  # noqa: BLE001
                pass

            uploaded: list[str] = []
            enhanced_source = None
            detected_flat_2d = True
            comfy_source_size: tuple[int, int] | None = None
            comfy_source_content: bytes | None = None
            preprocess_cleanup = _should_preprocess_cleanup_source(operation, wf_is_builtin, params)
            perspective_mode = str(params.get("perspective_fix") or "auto")
            for idx, path in enumerate(source_paths):
                content = download_file(path)
                if operation == "cleanup":
                    # Vanishing-point trapezoidal/perspective rectification for
                    # flat 2D technical drawings ONLY (skips 3D/isometric views
                    # automatically when perspective_mode == "auto").
                    rectified_applied = False
                    try:
                        from app.ai.drawing_cleanup import rectify_flat_drawing_perspective

                        content, is_flat_2d, rect_info = rectify_flat_drawing_perspective(
                            content, mode=perspective_mode
                        )
                        if idx == 0:
                            detected_flat_2d = is_flat_2d
                        rectified_applied = bool(rect_info.get("applied"))
                    except Exception as exc:  # noqa: BLE001 — best-effort
                        logger.warning(
                            "rectify_perspective_failed",
                            generation_id=generation_id,
                            error=str(exc),
                        )

                    if preprocess_cleanup and not rectified_applied:
                        # Fallback classical CV conditioning for builtin models
                        # when vanishing-point rectification did not fire.
                        try:
                            from app.ai.drawing_cleanup import enhance_source_for_diffusion

                            content = enhance_source_for_diffusion(content)
                        except Exception as exc:  # noqa: BLE001 — best-effort
                            logger.warning(
                                "enhance_source_failed",
                                generation_id=generation_id,
                                error=str(exc),
                            )
                    if idx == 0 and (rectified_applied or preprocess_cleanup):
                        # Text preservation and size reconciliation must compare
                        # against the rectified frame, not the skewed trapezoid.
                        enhanced_source = content
                upload_content = content
                resized_for_comfy = False
                if operation in ("edit", "inpaint", "cleanup"):
                    try:
                        fit_max_side, fit_max_pixels = _comfy_input_budget(graph_template, params)
                        upload_content, fit_size, resized_for_comfy = _fit_image_for_comfy(
                            content, max_side=fit_max_side, max_pixels=fit_max_pixels
                        )
                        if idx == 0:
                            comfy_source_size = fit_size
                            comfy_source_content = upload_content
                        if resized_for_comfy:
                            logger.info(
                                "source_resized_for_comfy",
                                generation_id=generation_id,
                                source_index=idx,
                                size=list(fit_size),
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "source_resize_for_comfy_failed",
                            generation_id=generation_id,
                            source_index=idx,
                            error=str(exc),
                        )
                        upload_content = content
                server_name = await client.upload_image(
                    upload_content,
                    f"src_{generation_id}_{idx}.png",
                )
                uploaded.append(server_name)

            mask_name = None
            if mask_path:
                mask_content = download_file(mask_path)
                if comfy_source_size:
                    try:
                        mask_content = _resize_mask_for_comfy(mask_content, comfy_source_size)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "mask_resize_for_comfy_failed",
                            generation_id=generation_id,
                            error=str(exc),
                        )
                mask_name = await client.upload_image(mask_content, f"mask_{generation_id}.png")

            # ControlNet conditioning image (optional): only for workflows that
            # declare it in inject_map. Preprocessing (canny) happens here, not as
            # a ComfyUI custom node — see drawing_preprocessor.canny_edge_map.
            controlnet_name = None
            if "controlnet_image" in inject_map and uploaded:
                from app.ai.drawing_preprocessor import canny_edge_map

                source_content = comfy_source_content or download_file(source_paths[0])
                edge_png = canny_edge_map(source_content)
                controlnet_name = await client.upload_image(
                    edge_png, f"controlnet_{generation_id}.png"
                )

            seed = _resolve_generation_seed(operation, params.get("seed"))

            if operation in ("generate", "eskd"):
                prompt, negative = _apply_eskd_style(prompt, negative)

            values: dict = {
                "prompt": prompt,
                "negative": negative,
                "seed": seed,
            }
            if uploaded:
                values["image"] = uploaded[0]
            if mask_name:
                values["mask"] = mask_name
            if controlnet_name:
                values["controlnet_image"] = controlnet_name
            _standard_param_keys = {
                "width",
                "height",
                "steps",
                "cfg",
                "denoise",
                "lora_strength",
                "guidance",
                "controlnet_strength",
                "sampler_name",
                "scheduler",
                "megapixels",
            }
            _reserved_inject_keys = {
                "prompt",
                "negative",
                "image",
                "mask",
                "controlnet_image",
                "seed",
            }
            for key in _standard_param_keys | (set(inject_map.keys()) - _reserved_inject_keys):
                if params.get(key) is not None:
                    values[key] = params[key]

            _apply_quality_preset(values, params.get("quality"))

            graph = build_workflow(graph_template, inject_map, values)
            graph = _apply_ideogram46_json_caption(
                graph,
                inject_map,
                operation,
                has_reference=bool(uploaded),
                flat_2d=detected_flat_2d,
            )

            # Make the graph runnable on this server: swap in installed model files
            # for any preferred names that aren't present. Fail clearly if a required
            # model is missing (so the user knows what to download in settings).
            from app.ai.comfyui_models import auto_resolve_models

            object_info = await client.object_info()
            graph, missing = auto_resolve_models(graph, object_info)
            if missing:
                names = ", ".join(f"{m.requested} ({m.category})" for m in missing)
                raise ComfyUIError(
                    "На сервере ComfyUI не хватает моделей: "
                    f"{names}. Скачайте их в Настройки → ComfyUI → Модели."
                )

            if params.get("hd") and operation == "cleanup" and uploaded:
                hd_source = enhanced_source or download_file(source_paths[0])
                result_bytes, prompt_id = await _run_hd_tiles(
                    client,
                    graph_template,
                    inject_map,
                    dict(values),
                    hd_source,
                    object_info,
                    generation_id,
                )
            else:
                import asyncio as _asyncio

                prompt_id = await client.queue_workflow(graph)
                async with factory() as db:
                    gen = await db.get(ImageGeneration, gen_uuid)
                    if gen:
                        gen.comfyui_prompt_id = prompt_id
                        await db.commit()
                # Live progress via WS runs alongside the authoritative HTTP poll.
                progress_task = _asyncio.create_task(
                    client.stream_progress(
                        prompt_id,
                        lambda p: _write_progress(generation_id, p["value"], p["max"], p["node"]),
                    )
                )
                try:
                    outputs = await client.wait_for_result(
                        prompt_id,
                        should_cancel=lambda: _is_cancelled(gen_uuid),
                    )
                finally:
                    progress_task.cancel()
                result_bytes = await client.fetch_image(outputs[0])

        if await _is_cancelled(gen_uuid):
            await _mark_cancelled(gen_uuid)
            return {"cancelled": True}

        # Size reconciliation (image-to-image ops): some workflows snap the
        # input to model buckets. Resize only when source/result aspects are
        # already effectively equal; forcing a different aspect visibly
        # compresses non-standard sheets compared with the raw ComfyUI output.
        if operation in ("cleanup", "edit", "inpaint") and (enhanced_source or source_paths):
            try:
                ref_bytes = enhanced_source or download_file(source_paths[0])
                result_bytes, changed, reason, before_size = _reconcile_result_size(
                    result_bytes, ref_bytes
                )
                if changed:
                    logger.info(
                        "result_resized_to_source",
                        generation_id=generation_id,
                        out=list(before_size or ()),
                        reason=reason,
                    )
                elif reason == "aspect-mismatch":
                    logger.info(
                        "result_resize_skipped_aspect_mismatch",
                        generation_id=generation_id,
                        out=list(before_size or ()),
                    )
            except Exception as exc:  # noqa: BLE001 — best-effort
                logger.warning("result_resize_failed", generation_id=generation_id, error=str(exc))

        # Affine layout estimation (cleanup only): diffusion re-layouts the
        # sheet slightly, while the proportional text paste below assumes the
        # output's layout matches the source's. Estimate the drift and AIM
        # the pastes through it — never warp the clean result itself (that
        # drags it onto the source photo's residual tilt; confirmed live:
        # straight windows became parallelograms). Best-effort: None keeps
        # plain proportional mapping.
        # Post-processing mode.
        # - "auto" (or omitted) on cleanup → "rescue_text": keeps raw ComfyUI
        #   pixels untouched everywhere diffusion drew cleanly, and ONLY
        #   restores multi-character inscriptions/headings that diffusion erased.
        # - "none" → explicit opt-out: raw ComfyUI result untouched.
        # - "crisp" → smooth anti-aliased monochrome CAD finish + missing-text rescue.
        # - "text_only" / "crisp_text" → crisp finish + full OCR ink paste.
        # - "full" → binarize + vector reconstruction + full OCR ink paste.
        raw_pp = params.get("postprocess")
        if raw_pp is None or str(raw_pp).strip() in ("", "auto"):
            postprocess = "rescue_text" if operation == "cleanup" else "none"
        else:
            postprocess = str(raw_pp).strip()

        source_to_result = None
        align_ref = enhanced_source or (download_file(source_paths[0]) if source_paths else None)
        if (
            operation in ("cleanup", "edit")
            and align_ref
            and postprocess in ("rescue_text", "crisp", "text_only", "crisp_text", "full")
        ):
            try:
                from app.ai.image_align import estimate_source_to_result

                source_to_result = estimate_source_to_result(result_bytes, align_ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning("align_failed", generation_id=generation_id, error=str(exc))

        if operation == "cleanup" and postprocess == "full":
            try:
                from app.ai.drawing_cleanup import regularize_technical_drawing

                result_bytes = regularize_technical_drawing(
                    result_bytes, vectorize=params.get("vectorize") is not False
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "regularize_drawing_failed", generation_id=generation_id, error=str(exc)
                )
        elif operation == "cleanup" and postprocess in ("crisp", "text_only", "crisp_text"):
            try:
                from app.ai.drawing_cleanup import crisp_monochrome_finish

                result_bytes = crisp_monochrome_finish(result_bytes)
            except Exception as exc:  # noqa: BLE001
                logger.warning("crisp_finish_failed", generation_id=generation_id, error=str(exc))

        # Deterministic zero-garbage rescue of erased/dropped headings & labels.
        if operation == "cleanup" and source_paths and postprocess in ("rescue_text", "crisp"):
            try:
                from app.ai.text_preserve import rescue_missing_text_regions

                source_for_ocr = enhanced_source or download_file(source_paths[0])
                result_bytes, rescued_count = rescue_missing_text_regions(
                    result_bytes,
                    source_for_ocr,
                    source_to_result=source_to_result,
                )
                if rescued_count:
                    logger.info(
                        "missing_text_rescued",
                        generation_id=generation_id,
                        rescued=rescued_count,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "missing_text_rescue_failed", generation_id=generation_id, error=str(exc)
                )

        # Text preservation (edit/cleanup only): diffusion garbles existing
        # dimension/label text on every pass (confirmed live, with or without
        # ControlNet) — paste the original ink back at its OCR-detected
        # location instead of trusting the model to reproduce it. Best-effort:
        # never fail the generation over this.
        if (
            operation in ("edit", "cleanup")
            and source_paths
            and postprocess in ("text_only", "crisp_text", "full")
        ):
            try:
                from app.ai.text_preserve import composite_text_regions, detect_text_regions

                source_for_ocr = enhanced_source or download_file(source_paths[0])
                regions = detect_text_regions(source_for_ocr)
                if regions:
                    from PIL import Image as _PILImage
                    from PIL import ImageOps as _PILImageOps

                    src_w, src_h = _PILImageOps.exif_transpose(
                        _PILImage.open(io.BytesIO(source_for_ocr))
                    ).size
                    result_bytes = composite_text_regions(
                        result_bytes,
                        source_for_ocr,
                        regions,
                        src_w,
                        src_h,
                        # Always crisp for cleanup: soft photo-toned pastes on
                        # a dense sheet read as dozens of dirty gray patches
                        # (user-confirmed "франкенштейн"); after autocontrast
                        # the background is near-white, so black-on-white
                        # pastes blend fine in text_only too.
                        binarize_ink=(operation == "cleanup"),
                        source_to_result=source_to_result,
                    )
                    logger.info(
                        "text_preserve_applied", generation_id=generation_id, regions=len(regions)
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("text_preserve_failed", generation_id=generation_id, error=str(exc))

        # High-quality upscale of the final image (any mode). Applied last so
        # it enlarges the fully post-processed result. best-effort.
        try:
            factor = int(params.get("upscale", 1) or 1)
        except (TypeError, ValueError):
            factor = 1
        if factor > 1:
            try:
                result_bytes = await _run_upscale(
                    client,
                    result_bytes,
                    min(factor, 4),
                    object_info,
                    generation_id,
                    operation=operation,
                )
            except Exception as exc:  # noqa: BLE001 — keep the base result
                logger.warning("upscale_failed", generation_id=generation_id, error=str(exc)[:200])

        result_path = f"{_RESULT_BUCKET_PREFIX}/{owner_sub or 'shared'}/{generation_id}.png"
        upload_file(result_bytes, result_path, "image/png")

        thumb_path = None
        thumb_bytes = _make_thumbnail(result_bytes)
        if thumb_bytes:
            thumb_path = (
                f"{_RESULT_BUCKET_PREFIX}/{owner_sub or 'shared'}/{generation_id}_thumb.png"
            )
            upload_file(thumb_bytes, thumb_path, "image/png")

    except ComfyUITransientError:
        # Node unreachable right now — let the Celery task wrapper decide
        # retry-vs-give-up; do NOT mark the record failed yet (it may still
        # succeed on the next attempt).
        raise
    except Exception as exc:  # noqa: BLE001
        if await _is_cancelled(gen_uuid):
            await _mark_cancelled(gen_uuid)
            return {"cancelled": True}
        err = str(exc) if isinstance(exc, ComfyUIError) else f"{type(exc).__name__}: {exc}"
        logger.warning("image_gen_failed", generation_id=generation_id, error=err)
        await _mark_failed(gen_uuid, err, owner_sub)
        return {"error": err}

    # ── Persist result + notify ──────────────────────────────────────────────
    from app.services import push

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen:
            if gen.status == ImageGenStatus.cancelled:
                job = await studio_queue.job_for_generation(db, gen_uuid)
                await studio_queue.mark_job_cancelled(
                    db, job, error="Задача отменена пользователем."
                )
                await db.commit()
                return {"cancelled": True}
            gen.status = ImageGenStatus.done
            gen.result_path = result_path
            gen.thumbnail_path = thumb_path
            gen.comfyui_prompt_id = prompt_id
            job = await studio_queue.job_for_generation(db, gen_uuid)
            await studio_queue.mark_job_done(db, job)
            await db.commit()
            _clear_progress(str(gen_uuid))
            if owner_sub:
                try:
                    await push.push_to_user(
                        db=db,
                        user_sub=owner_sub,
                        title="Изображение готово",
                        body="Результат доступен в Графической студии.",
                        action_url=f"/studio?job={job.id}"
                        if job
                        else f"/studio?id={generation_id}",
                        notification_type="image_ready",
                    )
                except Exception:  # noqa: BLE001
                    pass

    return {"ok": True, "generation_id": generation_id, "result_path": result_path}


async def try_recover_completed_generation(gen_id: uuid.UUID) -> bool:
    """Harvest a late-completed ComfyUI result for a generation without result_path.

    If a generation previously failed on wait timeout or worker restart, but
    ComfyUI still has its ``comfyui_prompt_id`` completed in ``/history``, this
    fetches the output image, uploads it + thumbnail to MinIO, and marks both
    ``ImageGeneration`` and its ``StudioJob`` as ``done``.
    """
    from app.ai.comfyui_client import ComfyUIClient
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import studio_queue
    from app.storage import download_file, upload_file

    factory = _get_session_factory()
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_id)
        if not gen or not gen.comfyui_prompt_id or gen.result_path:
            return False
        prompt_id = gen.comfyui_prompt_id
        owner_sub = gen.owner_sub
        operation = gen.operation
        source_paths = list(gen.source_image_paths or [])

    client = ComfyUIClient.from_registry()
    hist = await client.get_history_entry(prompt_id)
    if not hist:
        return False
    status = hist.get("status") or {}
    if client._status_has_error(status) or status.get("completed") is not True:
        return False
    outputs = client._extract_outputs(hist.get("outputs") or {}, include_temp_fallback=True)
    if not outputs:
        return False

    result_bytes = await client.fetch_image(outputs[0])
    if operation in ("cleanup", "edit", "inpaint") and source_paths:
        try:
            ref_bytes = download_file(source_paths[0])
            result_bytes, _changed, _reason, _before = _reconcile_result_size(
                result_bytes, ref_bytes
            )
        except Exception:  # noqa: BLE001
            pass

    result_path = f"{_RESULT_BUCKET_PREFIX}/{owner_sub or 'shared'}/{gen_id}.png"
    upload_file(result_bytes, result_path, "image/png")
    thumb_path = None
    thumb_bytes = _make_thumbnail(result_bytes)
    if thumb_bytes:
        thumb_path = f"{_RESULT_BUCKET_PREFIX}/{owner_sub or 'shared'}/{gen_id}_thumb.png"
        upload_file(thumb_bytes, thumb_path, "image/png")

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_id)
        if not gen:
            return False
        gen.status = ImageGenStatus.done
        gen.error = None
        gen.result_path = result_path
        gen.thumbnail_path = thumb_path
        job = await studio_queue.job_for_generation(db, gen_id)
        await studio_queue.mark_job_done(db, job)
        await db.commit()
    logger.info(
        "image_gen_recovered_from_comfy_history",
        generation_id=str(gen_id),
        prompt_id=prompt_id,
    )
    return True
