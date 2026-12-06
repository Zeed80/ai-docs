"""End-to-end flat 2D digitization pipeline (Unlimited-SVG -> CadIR -> Raster Guard)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
import structlog

from app.ai.cad_flat.comfy_unlimited_svg import (
    DEFAULT_CHECKPOINT,
    UnlimitedSvgOutput,
    vectorize_image_via_unlimited_svg,
)
from app.ai.cad_flat.raster_guard import RasterGuardReport, apply_raster_guard
from app.ai.cad_flat.svg_to_ir import svg_to_cad_ir
from app.ai.cad_flat.tiling import (
    TileBox,
    compute_tile_grid,
    merge_tile_irs,
    should_use_tiling,
)
from app.ai.cad_ir.schema import CadIR
from app.ai.cad_ir.svg_render import render_ir_to_svg

logger = structlog.get_logger()


@dataclass
class FlatSvgResult:
    ir: CadIR
    raw_svg_bytes: bytes
    svg_output: UnlimitedSvgOutput
    guard: RasterGuardReport
    tiled: bool = False
    tiles_processed: int = 1

    def summary_dict(self) -> dict[str, Any]:
        return {
            "attempt_label": self.svg_output.attempt_label,
            "temperature": self.svg_output.temperature,
            "attempts_tried": self.svg_output.attempts_tried,
            "elapsed_s": self.svg_output.elapsed_s,
            "raw_svg_bytes": len(self.raw_svg_bytes),
            "tiled": self.tiled,
            "tiles_processed": self.tiles_processed,
            "entities_total": len(self.ir.entities),
            "counts": self.ir.counts(),
            "recall_2px": self.guard.recall_2px,
            "recall_4px": self.guard.recall_4px,
            "precision_2px": self.guard.precision_2px,
            "precision_4px": self.guard.precision_4px,
            "drift_med_px": self.guard.drift_med_px,
            "drift_p95_px": self.guard.drift_p95_px,
            "validated_entities": self.guard.validated_entities,
            "flagged_entities": self.guard.flagged_entities,
            "missed_regions": self.guard.missed_regions,
        }


def _strip_checkerboard_background(decoded_bgr: np.ndarray) -> np.ndarray:
    """Remove PNG transparency checkerboard grids (alternating ~180-240 gray & 255 white squares,
    including JPEG-compressed tile corners ringing down to ~140).

    Preserves anti-aliased edges adjacent to true dark ink (<122) while whitening
    neutral-gray background tiles that otherwise pollute ink masks and Unlimited-SVG tokens.
    """
    gray = cv2.cvtColor(decoded_bgr, cv2.COLOR_BGR2GRAY)
    p95 = float(np.percentile(gray, 95))
    if p95 < 245.0:
        return decoded_bgr

    dark_ink = gray < 122
    dark_frac = float(dark_ink.mean())
    if dark_frac > 0.25:
        return decoded_bgr

    mid_band = (gray >= 175) & (gray <= 242)
    mid_frac = float(mid_band.mean())
    if mid_frac < 0.12:
        return decoded_bgr

    local_mean = cv2.blur(gray, (15, 15))
    high_freq_frac = float((np.abs(gray.astype(np.int16) - local_mean.astype(np.int16)) > 8).mean())
    if high_freq_frac < 0.25:
        return decoded_bgr

    hsv = cv2.cvtColor(decoded_bgr, cv2.COLOR_BGR2HSV)
    low_sat = hsv[:, :, 1] < 28
    near_ink = cv2.dilate(dark_ink.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    bg_grid = low_sat & (gray >= 134) & (~near_ink)
    if not bg_grid.any():
        return decoded_bgr

    out = decoded_bgr.copy()
    out[bg_grid] = (255, 255, 255)
    # Remove isolated 1-6 px gray JPEG-ringing specks left at checkerboard corners.
    out_gray = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)
    rem = (out_gray < 210).astype(np.uint8)
    n_cc, cc_labels, cc_stats, _ = cv2.connectedComponentsWithStats(rem, 8)
    for cid in range(1, n_cc):
        area = int(cc_stats[cid, cv2.CC_STAT_AREA])
        if area <= 6:
            bx, by, bw, bh = (
                int(cc_stats[cid, cv2.CC_STAT_LEFT]),
                int(cc_stats[cid, cv2.CC_STAT_TOP]),
                int(cc_stats[cid, cv2.CC_STAT_WIDTH]),
                int(cc_stats[cid, cv2.CC_STAT_HEIGHT]),
            )
            patch = out_gray[by : by + bh, bx : bx + bw]
            mask_c = cc_labels[by : by + bh, bx : bx + bw] == cid
            if float(patch[mask_c].min()) >= 115.0:
                out[by : by + bh, bx : bx + bw][mask_c] = (255, 255, 255)
    return out


def _clean_sheet_for_svg(decoded_bgr: np.ndarray) -> bytes:
    """Flatten uneven photo illumination (shadows/glare) and strip checkerboard grids.

    Prevents Unlimited-SVG from wasting tokens on background gradients, transparency
    checkerboards, or light-glare ellipses. Clean digital renders pass through untouched.
    """
    degridded = _strip_checkerboard_background(decoded_bgr)
    gray = cv2.cvtColor(degridded, cv2.COLOR_BGR2GRAY)
    # Check if background has uneven lighting / gray cast (90th percentile < 245 or spread > 20)
    p50 = float(np.percentile(gray, 50))
    p95 = float(np.percentile(gray, 95))
    if p50 >= 245.0 and (p95 - p50) <= 8.0:
        ok, buf = cv2.imencode(".png", degridded)
        return buf.tobytes() if ok else b""

    # Estimate smooth background illumination with a large Gaussian blur
    k = max(51, (min(gray.shape[:2]) // 18) | 1)
    bg = cv2.GaussianBlur(gray, (k, k), 0)
    bg = np.maximum(bg, 1)
    norm = cv2.divide(gray, bg, scale=255)
    # Mild contrast stretch: push paper background (>235) to pure white (255), deepen faint ink
    cleaned = np.clip((norm.astype(np.float32) - 40.0) * (255.0 / (238.0 - 40.0)), 0, 255).astype(
        np.uint8
    )
    ok, buf = cv2.imencode(".png", cleaned)
    return buf.tobytes() if ok else b""


def _run_tiled_pass(
    cleaned_img: np.ndarray,
    *,
    generation_id: str | None,
    source_kind: str,
    comfy_url: str | None,
    checkpoint: str,
    timeout_s: float,
) -> tuple[CadIR, UnlimitedSvgOutput, int]:
    import time

    from app.ai import gpu_lock

    h, w = cleaned_img.shape[:2]
    gray = cv2.cvtColor(cleaned_img, cv2.COLOR_BGR2GRAY) if cleaned_img.ndim == 3 else cleaned_img
    tiles = compute_tile_grid(w, h)
    t0 = time.monotonic()

    try:
        gpu_lock.unload_llm_servers()
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_flat_tiled_unload_llm_failed", error=str(exc)[:200])

    tile_irs: list[tuple[TileBox, CadIR]] = []
    processed = 0
    total_attempts = 0
    last_label = "tiled"
    last_temp = 0.0

    try:
        for tile in tiles:
            crop_gray = gray[tile.y0 : tile.y1, tile.x0 : tile.x1]
            if float((crop_gray < 210).mean()) < 0.0015:
                continue
            crop = cleaned_img[tile.y0 : tile.y1, tile.x0 : tile.x1]
            ok, buf = cv2.imencode(".png", crop)
            if not ok:
                continue
            processed += 1
            try:
                out = vectorize_image_via_unlimited_svg(
                    buf.tobytes(),
                    comfy_url=comfy_url,
                    checkpoint=checkpoint,
                    timeout_s=min(timeout_s, 95.0),
                    max_tokens=12000,
                    manage_gpu_lock=False,
                )
                total_attempts += out.attempts_tried
                last_label = f"tiled_{out.attempt_label}"
                last_temp = out.temperature
                tile_ir = svg_to_cad_ir(
                    out.svg_bytes.decode("utf-8", errors="replace"),
                    image_width=tile.width,
                    image_height=tile.height,
                    generation_id=generation_id,
                    source_kind=source_kind,
                )
                tile_irs.append((tile, tile_ir))
            except Exception as exc:  # noqa: BLE001 — keep other tiles
                logger.warning(
                    "cad_flat_tile_failed",
                    row=tile.row,
                    col=tile.col,
                    error=str(exc)[:200],
                )
    finally:
        try:
            gpu_lock.unload_comfyui()
        except Exception as exc:  # noqa: BLE001
            logger.warning("cad_flat_tiled_unload_comfyui_failed", error=str(exc)[:200])

    if not tile_irs:
        raise RuntimeError("All tiles failed in tiled Unlimited-SVG pass")

    merged_ir = merge_tile_irs(
        tile_irs,
        image_width=w,
        image_height=h,
        generation_id=generation_id,
        source_kind=source_kind,
    )
    elapsed = round(time.monotonic() - t0, 2)
    merged_svg = render_ir_to_svg(merged_ir)
    summary_out = UnlimitedSvgOutput(
        svg_bytes=merged_svg,
        elapsed_s=elapsed,
        attempt_label=last_label,
        temperature=last_temp,
        attempts_tried=max(1, total_attempts),
    )
    return merged_ir, summary_out, processed


def run_flat_svg_pipeline(
    image_bytes: bytes,
    *,
    generation_id: str | None = None,
    source_kind: str = "scan",
    comfy_url: str | None = None,
    checkpoint: str = DEFAULT_CHECKPOINT,
    timeout_s: float = 360.0,
    allow_tiling: bool = True,
) -> FlatSvgResult:
    """Vectorize a flat 2D sheet or scheme via Unlimited-SVG and guard against source ink."""
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if decoded is None:
        raise ValueError("Cannot decode input image bytes")
    h, w = decoded.shape[:2]

    cleaned_bytes = _clean_sheet_for_svg(decoded) or image_bytes
    cleaned_img = cv2.imdecode(np.frombuffer(cleaned_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    cleaned_gray = (
        cv2.cvtColor(cleaned_img, cv2.COLOR_BGR2GRAY)
        if cleaned_img is not None
        else cv2.cvtColor(decoded, cv2.COLOR_BGR2GRAY)
    )

    if allow_tiling and cleaned_img is not None and should_use_tiling(cleaned_gray):
        logger.info("cad_flat_auto_tiling_selected", width=w, height=h)
        ir, svg_out, tiles_processed = _run_tiled_pass(
            cleaned_img,
            generation_id=generation_id,
            source_kind=source_kind,
            comfy_url=comfy_url,
            checkpoint=checkpoint,
            timeout_s=timeout_s,
        )
        guard = apply_raster_guard(ir, cleaned_bytes, svg_out.svg_bytes)
        return FlatSvgResult(
            ir=ir,
            raw_svg_bytes=svg_out.svg_bytes,
            svg_output=svg_out,
            guard=guard,
            tiled=True,
            tiles_processed=tiles_processed,
        )

    svg_out = vectorize_image_via_unlimited_svg(
        cleaned_bytes,
        comfy_url=comfy_url,
        checkpoint=checkpoint,
        timeout_s=timeout_s,
    )
    svg_text = svg_out.svg_bytes.decode("utf-8", errors="replace")
    ir = svg_to_cad_ir(
        svg_text,
        image_width=w,
        image_height=h,
        generation_id=generation_id,
        source_kind=source_kind,
    )
    guard = apply_raster_guard(ir, cleaned_bytes, svg_out.svg_bytes)
    return FlatSvgResult(
        ir=ir,
        raw_svg_bytes=svg_out.svg_bytes,
        svg_output=svg_out,
        guard=guard,
        tiled=False,
        tiles_processed=1,
    )
