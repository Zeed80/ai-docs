"""ComfyUI client for Baidu Unlimited-SVG with GPU lock arbitration and retry."""

from __future__ import annotations

import time
import urllib.parse
import uuid
from dataclasses import dataclass

import httpx
import structlog

logger = structlog.get_logger()

DEFAULT_CHECKPOINT = "unlimited_svg_bf16.safetensors"
DEFAULT_TIMEOUT_S = 360.0
DEFAULT_POLL_INTERVAL_S = 1.0


@dataclass(frozen=True)
class UnlimitedSvgAttempt:
    temperature: float
    repetition_penalty: float
    top_p: float
    seed: int
    label: str


# Attempt 1: deterministic greedy (highest geometric fidelity for CAD/schemes).
# Attempt 2: gentle sampling + repetition penalty to break greedy XML loops on
# dense Cyrillic schemes (observed on GOST structural diagrams).
DEFAULT_ATTEMPTS: tuple[UnlimitedSvgAttempt, ...] = (
    UnlimitedSvgAttempt(
        temperature=0.0,
        repetition_penalty=1.0,
        top_p=1.0,
        seed=0,
        label="greedy",
    ),
    UnlimitedSvgAttempt(
        temperature=0.25,
        repetition_penalty=1.05,
        top_p=0.95,
        seed=42,
        label="sampled_retry",
    ),
)


@dataclass
class UnlimitedSvgOutput:
    svg_bytes: bytes
    elapsed_s: float
    attempt_label: str
    temperature: float
    attempts_tried: int


def _build_workflow(
    uploaded_image: str,
    *,
    checkpoint: str,
    prefix: str,
    attempt: UnlimitedSvgAttempt,
    max_tokens: int = 30000,
    image_size: int = 2048,
) -> dict:
    return {
        "1": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": checkpoint,
                "type": "stable_diffusion",
                "device": "default",
            },
        },
        "2": {
            "class_type": "LoadImage",
            "inputs": {
                "image": uploaded_image,
            },
        },
        "3": {
            "class_type": "UnlimitedSVG_ImageToSVG",
            "inputs": {
                "model": ["1", 0],
                "image": ["2", 0],
                "temperature": attempt.temperature,
                "max_tokens": max_tokens,
                "seed": attempt.seed,
                "top_p": attempt.top_p,
                "top_k": 0,
                "repetition_penalty": attempt.repetition_penalty,
                "no_repeat_ngram_size": 0,
                "image_size": image_size,
                "prompt": "<image> SVG:",
                "auto_close_svg": True,
                "crop_to_aspect": True,
            },
        },
        "4": {
            "class_type": "SaveSVGNode",
            "inputs": {
                "svg": ["3", 0],
                "filename_prefix": prefix,
            },
        },
    }


def _extract_svg_file_ref(hist_entry: dict) -> dict | None:
    outputs = hist_entry.get("outputs") or {}
    for node_out in outputs.values():
        if not isinstance(node_out, dict):
            continue
        for key in ("svg", "images", "files"):
            items = node_out.get(key)
            if isinstance(items, list) and items:
                first = items[0]
                if isinstance(first, dict) and first.get("filename"):
                    return first
    return None


def _run_single_attempt(
    client: httpx.Client,
    comfy_url: str,
    uploaded_name: str,
    *,
    checkpoint: str,
    attempt: UnlimitedSvgAttempt,
    timeout_s: float,
    max_tokens: int,
    image_size: int,
) -> bytes:
    prefix = f"cad_flat/{uuid.uuid4().hex[:10]}"
    workflow = _build_workflow(
        uploaded_name,
        checkpoint=checkpoint,
        prefix=prefix,
        attempt=attempt,
        max_tokens=max_tokens,
        image_size=image_size,
    )
    try:
        from app.ai.comfyui_models import auto_resolve_models

        oi_resp = client.get(f"{comfy_url}/object_info", timeout=15.0)
        if oi_resp.status_code == 200 and isinstance(oi_resp.json(), dict):
            workflow, _missing = auto_resolve_models(workflow, oi_resp.json())
    except Exception:  # noqa: BLE001 — keep original workflow if /object_info unavailable
        pass
    resp = client.post(f"{comfy_url}/prompt", json={"prompt": workflow}, timeout=30.0)
    if resp.status_code >= 400:
        raise RuntimeError(f"ComfyUI /prompt HTTP {resp.status_code}: {resp.text[:300]}")
    prompt_id = resp.json().get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI /prompt did not return prompt_id")

    deadline = time.monotonic() + timeout_s
    hist_entry: dict | None = None
    while time.monotonic() < deadline:
        hresp = client.get(f"{comfy_url}/history/{prompt_id}", timeout=15.0)
        hresp.raise_for_status()
        hist = hresp.json()
        entry = hist.get(prompt_id) if isinstance(hist, dict) else None
        if isinstance(entry, dict):
            status = entry.get("status") or {}
            completed = status.get("completed")
            status_str = status.get("status_str")
            if (
                status_str == "error"
                or completed is True
                or (
                    completed is None
                    and (_extract_svg_file_ref(entry) is not None or status_str == "success")
                )
            ):
                hist_entry = entry
                break
        time.sleep(DEFAULT_POLL_INTERVAL_S)

    if hist_entry is None:
        try:
            client.post(f"{comfy_url}/interrupt", timeout=5.0)
        except Exception:  # noqa: BLE001
            pass
        raise TimeoutError(f"Unlimited-SVG timed out after {timeout_s:.0f}s")

    status = hist_entry.get("status") or {}
    if status.get("status_str") != "success":
        err_msg = "ComfyUI execution failed"
        for msg in status.get("messages") or []:
            if isinstance(msg, list) and len(msg) >= 2 and msg[0] == "execution_error":
                err_msg = str((msg[1] or {}).get("exception_message") or err_msg).strip()
        raise RuntimeError(err_msg)

    ref = _extract_svg_file_ref(hist_entry)
    if not ref:
        raise RuntimeError("ComfyUI finished without SVG output")

    qs = urllib.parse.urlencode(
        {
            "filename": ref["filename"],
            "subfolder": ref.get("subfolder", ""),
            "type": ref.get("type", "output"),
        }
    )
    fresp = client.get(f"{comfy_url}/view?{qs}", timeout=30.0)
    fresp.raise_for_status()
    svg_bytes = fresp.content
    if b"<svg" not in svg_bytes.lower():
        raise RuntimeError("Downloaded file does not contain <svg>")
    return svg_bytes


def vectorize_image_via_unlimited_svg(
    image_bytes: bytes,
    *,
    comfy_url: str | None = None,
    checkpoint: str = DEFAULT_CHECKPOINT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_tokens: int = 30000,
    image_size: int = 2048,
    attempts: tuple[UnlimitedSvgAttempt, ...] = DEFAULT_ATTEMPTS,
    manage_gpu_lock: bool = True,
) -> UnlimitedSvgOutput:
    """Send a raster sheet to ComfyUI Unlimited-SVG and return structured SVG bytes.

    Arbitrates the shared RTX 3090 VRAM via ``gpu_lock`` (unloading Strata/Ollama
    before generation and releasing ComfyUI memory in ``finally``).
    """
    from app.config import settings

    base_url = (comfy_url or settings.comfyui_url).rstrip("/")
    t0 = time.monotonic()

    if manage_gpu_lock:
        from app.ai import gpu_lock

        try:
            gpu_lock.unload_llm_servers()
        except Exception as exc:  # noqa: BLE001 — best-effort arbitration
            logger.warning("cad_flat_unload_llm_failed", error=str(exc)[:200])

    try:
        with httpx.Client() as client:
            upload_name = f"cad_flat_{uuid.uuid4().hex[:12]}.png"
            up = client.post(
                f"{base_url}/upload/image",
                files={"image": (upload_name, image_bytes, "image/png")},
                data={"overwrite": "true"},
                timeout=30.0,
            )
            up.raise_for_status()
            up_body = up.json()
            sub = up_body.get("subfolder") or ""
            fname = up_body.get("name") or upload_name
            uploaded_name = f"{sub}/{fname}" if sub else fname

            last_error: Exception | None = None
            for idx, attempt in enumerate(attempts, start=1):
                try:
                    svg_bytes = _run_single_attempt(
                        client,
                        base_url,
                        uploaded_name,
                        checkpoint=checkpoint,
                        attempt=attempt,
                        timeout_s=timeout_s,
                        max_tokens=max_tokens,
                        image_size=image_size,
                    )
                    elapsed = round(time.monotonic() - t0, 2)
                    logger.info(
                        "cad_flat_unlimited_svg_ok",
                        attempt=attempt.label,
                        attempts_tried=idx,
                        elapsed_s=elapsed,
                        svg_bytes=len(svg_bytes),
                    )
                    return UnlimitedSvgOutput(
                        svg_bytes=svg_bytes,
                        elapsed_s=elapsed,
                        attempt_label=attempt.label,
                        temperature=attempt.temperature,
                        attempts_tried=idx,
                    )
                except Exception as exc:  # noqa: BLE001 — try next fallback attempt
                    last_error = exc
                    logger.warning(
                        "cad_flat_unlimited_svg_attempt_failed",
                        attempt=attempt.label,
                        error=str(exc)[:240],
                    )
            raise RuntimeError(
                f"Unlimited-SVG failed after {len(attempts)} attempt(s): {last_error}"
            )
    finally:
        if manage_gpu_lock:
            from app.ai import gpu_lock

            try:
                gpu_lock.unload_comfyui()
            except Exception as exc:  # noqa: BLE001
                logger.warning("cad_flat_unload_comfyui_failed", error=str(exc)[:200])
