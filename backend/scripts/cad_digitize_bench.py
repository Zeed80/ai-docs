#!/usr/bin/env python3
"""Unified CAD digitization benchmark harness (P0.2).

Evaluates 3D (cad_api, cad_native, cad_agent) and 2D (flat_svg, cad_agent_2d)
methods against the repository corpus manifest
(``cad-dataset-out/digitization-bench/manifest.json``), replicating the
production ``cad_trace`` sheet preparation, Stage 1 reading cache, GPU-clean
batching (ComfyUI passes before Strata VLM passes), and Section 5 metrics.

Writes persistent outputs under ``data/cad-bench/<tag>/``:
- ``<id>.json`` (per-sheet record, written immediately after each sheet)
- ``summary.json`` and ``summary.md``
- ``diff_vs_<baseline>.md`` (when ``--baseline`` is provided)
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import inspect
import io
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_bench import (  # noqa: E402
    BenchEntry,
    BenchManifest,
    BenchMode,
    aggregate_bench_records,
    render_diff_markdown,
    render_summary_markdown,
    score_2d_ir_against_truth,
    score_bbox_match,
    score_honest_outcome,
    score_labels_value_found,
)

SUPPORTED_METHODS: tuple[str, ...] = (
    "cad_api",
    "cad_native",
    "cad_agent",
    "views",
    "flat_svg",
    "cad_agent_2d",
)
METHOD_TO_MODE: dict[str, BenchMode] = {
    "cad_api": "3d",
    "cad_native": "3d",
    "cad_agent": "3d",
    "views": "3d",
    "flat_svg": "2d",
    "cad_agent_2d": "2d",
}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified CAD digitization benchmark harness (3D and 2D)."
    )
    parser.add_argument(
        "--method",
        required=True,
        choices=SUPPORTED_METHODS,
        help="Digitization method to evaluate",
    )
    parser.add_argument(
        "--split",
        default="dev",
        choices=("dev", "holdout", "all"),
        help="Dataset split to evaluate",
    )
    parser.add_argument("--tag", required=True, help="Output run tag (data/cad-bench/<tag>)")
    parser.add_argument(
        "--manifest",
        default="cad-dataset-out/digitization-bench/manifest.json",
        help="Path to benchmark manifest.json",
    )
    parser.add_argument(
        "--out-root",
        default="data/cad-bench",
        help="Root output directory for benchmark artifacts",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional baseline tag under --out-root to generate diff_vs_<baseline>.md",
    )
    parser.add_argument(
        "--budget-s",
        type=float,
        default=None,
        help="Per-sheet budget in seconds (defaults to 7200 for cad_agent*, 1800 otherwise)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse already-finished per-sheet JSON records in data/cad-bench/<tag>/",
    )
    parser.add_argument(
        "--no-reading-cache",
        action="store_true",
        help="Disable Stage 1 SheetReading cache reuse across methods",
    )
    parser.add_argument(
        "--no-upscale",
        action="store_true",
        help="Skip ComfyUI SeedVR2 upscaling during 3D sheet preparation",
    )
    parser.add_argument(
        "--ids",
        default=None,
        help="Optional comma-separated list of entry ids to run",
    )
    return parser


def _resolve_repo_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (REPO_ROOT / p)


def _reading_code_fingerprint() -> str:
    """Compute a fingerprint of Stage 1 reading code & prompts for safe cache invalidation."""
    import app.ai.cad_api_constructor.pipeline as pmod

    h = hashlib.sha256()
    h.update(inspect.getsource(pmod.read_drawing_sheet).encode("utf-8"))
    if hasattr(pmod, "_parse_zone_readout"):
        h.update(inspect.getsource(pmod._parse_zone_readout).encode("utf-8"))
    h.update(str(getattr(pmod, "_ROTATED_READ_PROMPT", "")).encode("utf-8"))
    h.update(str(getattr(pmod, "_ZONE_READ_PROMPT", "")).encode("utf-8"))
    h.update(
        json.dumps(getattr(pmod, "ZONE_READING_JSON_SCHEMA", {}), sort_keys=True).encode("utf-8")
    )
    h.update(str(getattr(pmod, "_STAGE1_THINKING_ZONES_ONLY", False)).encode("utf-8"))
    h.update(str(pmod._cad_thinking_enabled()).encode("utf-8"))
    h.update(str(pmod._resolve_cad_vlm_model()).encode("utf-8"))
    return h.hexdigest()[:16]


def _serialize_sheet_reading(reading: Any, *, stage1_elapsed_s: float) -> dict[str, Any]:
    raw_reg = getattr(reading, "label_registry", None)
    reg_dicts = raw_reg.to_dict() if hasattr(raw_reg, "to_dict") else list(raw_reg or [])
    return {
        "overview_b64": reading.overview_b64,
        "merged_notes": reading.merged_notes,
        "extracted_labels": list(reading.extracted_labels or []),
        "label_registry": reg_dicts,
        "detected_regions": list(reading.detected_regions or []),
        "notes": list(reading.notes or []),
        "is_scheme": bool(reading.is_scheme),
        "vlm_model_name": str(reading.vlm_model_name or ""),
        "incomplete_reading": bool(getattr(reading, "incomplete_reading", False)),
        "zone_b64s": list(getattr(reading, "zone_b64s", []) or []),
        "stage1_elapsed_s": round(float(stage1_elapsed_s), 2),
    }


def _deserialize_sheet_reading(payload: dict[str, Any], prepared_png: bytes) -> tuple[Any, float]:
    from app.ai.cad_api_constructor.pipeline import LabelRegistry, SheetReading

    pil_full = Image.open(io.BytesIO(prepared_png)).convert("RGB")
    arr = np.asarray(pil_full.convert("L"))
    reading = SheetReading(
        arr=arr,
        pil_full=pil_full,
        overview_b64=str(payload.get("overview_b64") or ""),
        merged_notes=str(payload.get("merged_notes") or ""),
        extracted_labels=list(payload.get("extracted_labels") or []),
        label_registry=LabelRegistry.from_dict(payload.get("label_registry") or []),
        detected_regions=list(payload.get("detected_regions") or []),
        notes=list(payload.get("notes") or []),
        is_scheme=bool(payload.get("is_scheme", False)),
        vlm_model_name=str(payload.get("vlm_model_name") or ""),
        incomplete_reading=bool(payload.get("incomplete_reading", False)),
        zone_b64s=list(payload.get("zone_b64s") or []),
    )
    return reading, float(payload.get("stage1_elapsed_s") or 0.0)


def _free_comfyui_vram() -> None:
    """Release ComfyUI VRAM once after a batch pass so Strata gets full GPU memory."""
    import httpx

    from app.config import settings

    try:
        httpx.post(
            f"{settings.comfyui_url.rstrip('/')}/free",
            json={"unload_models": True, "free_memory": True},
            timeout=10.0,
        )
    except Exception:  # noqa: BLE001 — best-effort GPU release
        pass


def _prepare_3d_sheets(
    entries: list[BenchEntry],
    cache_dir: Path,
    *,
    allow_upscale: bool,
) -> dict[str, tuple[bytes, str]]:
    """Run cad_trace-equivalent dewarp + optional SeedVR2 upscale in one GPU-clean pass."""
    from app.ai.cad_recognize.sheet_upscale import upscale_options, upscale_sheet
    from app.api.ai_settings import get_ai_config
    from app.config import settings
    from app.tasks.cad_trace import _dewarp_photo

    prep_dir = cache_dir / "prepared"
    prep_dir.mkdir(parents=True, exist_ok=True)
    options = upscale_options(
        {},
        get_ai_config(),
        env_enabled=settings.cad_auto_upscale,
        env_timeout_s=settings.cad_upscale_timeout_s,
    )
    use_upscale = bool(allow_upscale and options.enabled)
    upscaled_any = False
    prepared: dict[str, tuple[bytes, str]] = {}

    for entry in entries:
        src_path = _resolve_repo_path(entry.path)
        raw = src_path.read_bytes()
        raw_sha = hashlib.sha256(raw).hexdigest()[:24]
        key = f"{raw_sha}_{'up' if use_upscale else 'raw'}.png"
        cached_file = prep_dir / key
        if cached_file.is_file():
            content = cached_file.read_bytes()
        else:
            content = _dewarp_photo(raw)
            if use_upscale:
                try:
                    with Image.open(io.BytesIO(content)) as im:
                        src_w, src_h = im.size
                    if max(src_w, src_h) < 1400:
                        print(
                            f"[PREP] upscale {entry.id} ({src_w}x{src_h}) via ComfyUI ...",
                            flush=True,
                        )
                        up = upscale_sheet(
                            content,
                            comfy_url=settings.comfyui_url,
                            timeout_s=options.timeout_s,
                            min_line_px=options.min_line_px,
                            max_factor=options.max_factor,
                            min_agreement=options.min_agreement,
                        )
                        upscaled_any = True
                        if up.applied and up.content:
                            content = up.content
                except Exception as exc:  # noqa: BLE001 — same fail-open as cad_trace
                    print(f"[PREP] upscale skipped for {entry.id}: {exc}", flush=True)
            cached_file.write_bytes(content)

        prep_sha = hashlib.sha256(content).hexdigest()[:24]
        prepared[entry.id] = (content, prep_sha)

    if upscaled_any:
        _free_comfyui_vram()
    return prepared


def _render_projected_view_mask(
    view_payload: dict[str, Any],
    target_w: int,
    target_h: int,
    *,
    pad_px: int = 8,
    thickness: int = 2,
) -> np.ndarray | None:
    """Rasterize a cad-kernel /project view payload into a binary edge mask."""
    polylines: list[list[tuple[float, float]]] = []
    circles: list[tuple[float, float, float]] = []

    # Current cad-kernel /project format: {"visible": [...], "hidden": [...]}
    for group_key in ("visible", "hidden"):
        for item in view_payload.get(group_key) or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "circle" and item.get("radius") is not None:
                ctr = item.get("center") or [item.get("cx"), item.get("cy")]
                if len(ctr) == 2 and None not in ctr:
                    circles.append((float(ctr[0]), float(ctr[1]), float(item["radius"])))
            elif item.get("points"):
                pts = [
                    (float(p[0]), float(p[1]))
                    for p in item["points"]
                    if isinstance(p, (list, tuple)) and len(p) >= 2
                ]
                if len(pts) >= 2:
                    polylines.append(pts)

    # Legacy fallback format: {"segments": [...], "circles": [...], "arcs": [...]}
    for s in view_payload.get("segments") or []:
        if isinstance(s, dict):
            p1 = s.get("p1") or [s.get("x1"), s.get("y1")]
            p2 = s.get("p2") or [s.get("x2"), s.get("y2")]
            if len(p1) == 2 and len(p2) == 2 and None not in (*p1, *p2):
                polylines.append([(float(p1[0]), float(p1[1])), (float(p2[0]), float(p2[1]))])
    for c in view_payload.get("circles") or []:
        if isinstance(c, dict) and c.get("radius") is not None:
            ctr = c.get("center") or [c.get("cx"), c.get("cy")]
            if len(ctr) == 2 and None not in ctr:
                circles.append((float(ctr[0]), float(ctr[1]), float(c["radius"])))

    xs: list[float] = []
    ys: list[float] = []
    for pts in polylines:
        for x, y in pts:
            xs.append(x)
            ys.append(y)
    for cx, cy, r in circles:
        xs.extend([cx - r, cx + r])
        ys.extend([cy - r, cy + r])

    if not xs or not ys:
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1e-3)
    span_y = max(max_y - min_y, 1e-3)
    avail_w = max(1, target_w - 2 * pad_px)
    avail_h = max(1, target_h - 2 * pad_px)
    scale = min(avail_w / span_x, avail_h / span_y)
    ox = (target_w - span_x * scale) * 0.5
    oy = (target_h - span_y * scale) * 0.5

    def to_px(x: float, y: float) -> tuple[int, int]:
        return (
            int(round(ox + (x - min_x) * scale)),
            int(round(target_h - 1 - (oy + (y - min_y) * scale))),
        )

    mask = np.zeros((target_h, target_w), dtype=np.uint8)
    for pts in polylines:
        px_pts = [to_px(x, y) for x, y in pts]
        for p_a, p_b in zip(px_pts, px_pts[1:]):
            cv2.line(mask, p_a, p_b, 1, thickness)
    for cx, cy, r in circles:
        r_px = max(1, int(round(r * scale)))
        cv2.circle(mask, to_px(cx, cy), r_px, 1, thickness)
    return mask


async def _evaluate_r1_3d_metrics(
    prepared_png: bytes,
    gray: np.ndarray,
    candidate: Any,
    kr: dict[str, Any],
    *,
    precomputed_reading: Any | None,
    fallback_labels: list[str],
    labels_value_found: dict[str, Any],
    generation_id: str = "bench_r1_eval",
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Run independent R1.1 multi-view SO(3) reprojection and R1.2 location-bound label check."""
    from app.ai.cad_agent.arbiter import evaluate_agent_outcome
    from app.ai.cad_agent.pipeline import seed_workspace_from_reading
    from app.ai.cad_agent.verify_tools import run_verify_labels, run_verify_reproject_sheet
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace
    from app.ai.cad_views.labels import parse_label

    h, w = int(gray.shape[0]), int(gray.shape[1])
    eval_ws = CadAgentWorkspace(
        generation_id=generation_id,
        mode="3d",
        sheet_width_px=w,
        sheet_height_px=h,
        prepared_png=prepared_png,
    )
    if precomputed_reading is not None:
        seed_workspace_from_reading(eval_ws, precomputed_reading)
    if not eval_ws.label_registry and fallback_labels:
        for idx, raw_t in enumerate(fallback_labels, start=1):
            t = str(raw_t or "").strip()
            if not t:
                continue
            p = parse_label(t)
            eval_ws.label_registry.append(
                {
                    "id": f"L{idx}",
                    "text": t,
                    "kind": p.kind,
                    "value": p.value,
                    "origin": "label",
                    "view_id": None,
                    "bbox_px": None,
                }
            )

    bm = kr.get("bounds_mm")
    if isinstance(bm, dict):
        b_list = [float(bm.get("x") or 0.0), float(bm.get("y") or 0.0), float(bm.get("z") or 0.0)]
    elif isinstance(bm, (list, tuple)) and len(bm) >= 3:
        b_list = [float(bm[0]), float(bm[1]), float(bm[2])]
    else:
        b_list = []

    rec = BuildRecord(
        build_id="b_eval",
        step_index=1,
        engine="cad_api",
        ok=True,
        kernel_summary={
            "solid_count": int(kr.get("solid_count") or 1),
            "volume_mm3": float(kr.get("volume_mm3") or 0.0),
            "bounds_mm": b_list,
        },
    )
    eval_ws.register_build(rec)
    eval_ws.runtime_builds["b_eval"] = {
        "candidate": candidate,
        "kernel_report": kr,
        "brep_summary": rec.kernel_summary,
        "measurements": {},
    }

    reproj_error: str | None = None
    try:
        await run_verify_reproject_sheet(eval_ws, build_id="b_eval")
    except Exception as exc:  # noqa: BLE001 — record explicitly, never swallow
        reproj_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        rec.kernel_summary["reprojection_error"] = reproj_error

    if eval_ws.label_registry:
        try:
            await run_verify_labels(eval_ws, build_id="b_eval")
        except Exception as exc:  # noqa: BLE001
            rec.kernel_summary["label_verification_error"] = (
                f"{type(exc).__name__}: {str(exc)[:180]}"
            )

    by_view = dict(rec.kernel_summary.get("reprojection_by_view") or {})
    checked = [v for v in by_view.values() if isinstance(v, dict)]
    if checked:
        sup = float(np.mean([float(v.get("body_supported") or 0.0) for v in checked]))
        exp = float(np.mean([float(v.get("sheet_explained") or 0.0) for v in checked]))
        f1 = (2.0 * sup * exp / (sup + exp)) if (sup + exp) > 1e-6 else 0.0
        reprojection: dict[str, Any] = {
            "ok": all(bool(v.get("ok")) for v in checked),
            "views_checked": len(checked),
            "body_supported": round(sup, 4),
            "sheet_explained": round(exp, 4),
            "f1": round(f1, 4),
            "sheet_px_per_mm": eval_ws.sheet_px_per_mm,
            "by_view": by_view,
        }
    else:
        reprojection = {
            "ok": False,
            "views_checked": 0,
            "body_supported": 0.0,
            "sheet_explained": 0.0,
            "f1": 0.0,
            "sheet_px_per_mm": eval_ws.sheet_px_per_mm,
            "error": reproj_error or "no_views_reprojected",
            "by_view": by_view,
        }

    lv = dict(rec.kernel_summary.get("label_verification") or {})
    measurable = int(lv.get("measurable_total") or lv.get("measurable") or 0)
    lv["share"] = lv.get("label_share") if measurable > 0 else None
    lv["kcov_share"] = labels_value_found.get("kcov_share")
    lv["value_found_share"] = labels_value_found.get("share")

    r1_verdict = evaluate_agent_outcome(eval_ws, requested_build_id="b_eval")
    return lv, reprojection, r1_verdict.build_status


async def _evaluate_reprojection_metric(
    gray: np.ndarray,
    candidate: Any,
    detected_regions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project candidate onto front/top/side and score best view alignment against sheet ink."""
    from app.ai.cad_views.reprojection import _score_and_overlay
    from app.services.cad_kernel import project_candidate

    try:
        views = await project_candidate(candidate, views=("front", "top", "side"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if not isinstance(views, dict) or not views:
        return {"ok": False, "error": "empty_projection"}

    h, w = gray.shape[:2]
    # Pick largest detected view region, or fall back to main sheet area excluding title block
    crop_box = [int(w * 0.04), int(h * 0.04), int(w * 0.96), int(h * 0.85)]
    best_area = 0
    for reg in detected_regions or []:
        bbox = reg.get("bbox") if isinstance(reg, dict) else None
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            x0, y0, x1, y1 = (int(v) for v in bbox)
            area = max(0, x1 - x0) * max(0, y1 - y0)
            if area > best_area and area < 0.85 * w * h:
                best_area = area
                crop_box = [max(0, x0), max(0, y0), min(w, x1), min(h, y1)]

    x0, y0, x1, y1 = crop_box
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0:
        return {"ok": False, "error": "empty_crop"}

    # Downscale crop if large for fast deterministic distance transform
    scale = min(1.0, 512.0 / max(crop.shape[0], crop.shape[1]))
    cw = max(32, int(round(crop.shape[1] * scale)))
    ch = max(32, int(round(crop.shape[0] * scale)))
    crop_s = cv2.resize(crop, (cw, ch), interpolation=cv2.INTER_AREA)
    sheet_ink = (crop_s < 195).astype(np.uint8)
    # Tighten to ink bbox inside crop so projection aligns to the view geometry
    ys, xs = np.nonzero(sheet_ink)
    if ys.size < 20:
        return {"ok": False, "error": "no_ink_in_crop"}
    ix0, ix1 = int(xs.min()), int(xs.max()) + 1
    iy0, iy1 = int(ys.min()), int(ys.max()) + 1
    tight_crop = crop_s[iy0:iy1, ix0:ix1]
    tight_ink = sheet_ink[iy0:iy1, ix0:ix1]

    best_f1 = -1.0
    best_res: dict[str, Any] = {"ok": False, "error": "no_view_rendered"}
    tol_px = max(3.0, 0.02 * max(tight_crop.shape))
    for v_name, v_data in views.items():
        if not isinstance(v_data, dict):
            continue
        for rotate_90 in (False, True):
            tw, th = tight_crop.shape[1], tight_crop.shape[0]
            mask = _render_projected_view_mask(
                v_data, th if rotate_90 else tw, tw if rotate_90 else th
            )
            if mask is None:
                continue
            if rotate_90:
                mask = np.rot90(mask)
            if mask.shape != tight_ink.shape:
                mask = cv2.resize(
                    mask, (tight_ink.shape[1], tight_ink.shape[0]), interpolation=cv2.INTER_NEAREST
                )
            body_sup, sheet_exp, _ov, _rb, _ob = _score_and_overlay(
                tight_crop, tight_ink, mask, tol_px, render_overlay=False
            )
            f1 = (
                (2.0 * body_sup * sheet_exp / (body_sup + sheet_exp))
                if (body_sup + sheet_exp) > 1e-6
                else 0.0
            )
            if f1 > best_f1:
                best_f1 = f1
                best_res = {
                    "ok": True,
                    "best_view": f"{v_name}{'_rot90' if rotate_90 else ''}",
                    "body_supported": round(body_sup, 4),
                    "sheet_explained": round(sheet_exp, 4),
                    "f1": round(f1, 4),
                }
    return best_res


async def _eval_3d_entry(
    entry: BenchEntry,
    prepared_png: bytes,
    prepared_sha: str,
    *,
    method: str,
    out_dir: Path,
    cache_dir: Path,
    reading_fp: str,
    use_reading_cache: bool,
    budget_s: float,
) -> dict[str, Any]:
    import app.ai.cad_api_constructor.pipeline as pmod
    from app.ai.cad_native.pipeline import run_cad_native_pipeline
    from app.ai.router import ai_router
    from app.services.cad_kernel import compare_step_iou

    gray = np.asarray(Image.open(io.BytesIO(prepared_png)).convert("L"))

    # Spy AIRouter.run to capture exact token counts & call counts
    orig_router_run = ai_router.run
    llm_calls = 0
    prompt_tokens = 0
    completion_tokens = 0

    async def _spy_router_run(req: Any, *a: Any, **kw: Any) -> Any:
        nonlocal llm_calls, prompt_tokens, completion_tokens
        llm_calls += 1
        resp = await orig_router_run(req, *a, **kw)
        usage = getattr(resp, "usage", None)
        if isinstance(usage, dict):
            prompt_tokens += int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            completion_tokens += int(
                usage.get("output_tokens") or usage.get("completion_tokens") or 0
            )
        elif usage is not None:
            prompt_tokens += int(
                getattr(usage, "input_tokens", None) or getattr(usage, "prompt_tokens", None) or 0
            )
            completion_tokens += int(
                getattr(usage, "output_tokens", None)
                or getattr(usage, "completion_tokens", None)
                or 0
            )
        return resp

    ai_router.run = _spy_router_run  # type: ignore[method-assign]
    started = time.monotonic()
    stage1_cached_s = 0.0
    reading_cache_hit = False
    try:
        readings_dir = cache_dir / "readings"
        readings_dir.mkdir(parents=True, exist_ok=True)
        reading_file = readings_dir / f"{reading_fp}_{prepared_sha}.json"

        precomputed_reading = None
        if method != "views":
            if use_reading_cache and reading_file.is_file():
                try:
                    payload = json.loads(reading_file.read_text(encoding="utf-8"))
                    precomputed_reading, stage1_cached_s = _deserialize_sheet_reading(
                        payload, prepared_png
                    )
                    reading_cache_hit = True
                except Exception:  # noqa: BLE001
                    precomputed_reading = None

            if precomputed_reading is None:
                t_s1 = time.monotonic()
                precomputed_reading = await pmod.read_drawing_sheet(
                    gray,
                    router=ai_router,
                    confidential=True,
                    stage_prefix=method,
                    vlm_model_name=pmod._resolve_cad_vlm_model(),
                )
                stage1_s = time.monotonic() - t_s1
                if use_reading_cache:
                    reading_file.write_text(
                        json.dumps(
                            _serialize_sheet_reading(
                                precomputed_reading, stage1_elapsed_s=stage1_s
                            ),
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )

        if method == "cad_agent":
            from app.ai.cad_agent.pipeline import run_cad_agent_pipeline

            res = await run_cad_agent_pipeline(
                gray,
                router=ai_router,
                enable_visual_audit=True,
                budget_s=budget_s,
                precomputed_reading=precomputed_reading,
                generation_id=f"bench_{entry.id}",
            )
        elif method == "views":
            from types import SimpleNamespace

            from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
            from app.ai.cad_views.pipeline import digitize
            from app.services.cad_kernel import CadKernelError, compile_candidate

            v_res, v_reading, v_labels = await digitize(gray, router=ai_router)
            v_regions = [
                {
                    "id": f"v{r.n}",
                    "role": r.role,
                    "bbox_px": list(r.box),
                    "label": str(r.name or ""),
                }
                for r in (getattr(v_reading, "regions", None) or [])
            ]
            v_sheet_kind = str(getattr(v_reading, "sheet_kind", "detail") or "detail")
            v_candidate = None
            v_artifacts = None
            v_kr: dict[str, Any] = {}
            v_ok = False
            v_reason = str(v_res.reason or "")
            if v_res.ok and isinstance(v_res.candidate, dict) and v_res.candidate.get("candidate"):
                v_candidate = FeatureTreeCandidate.model_validate(v_res.candidate["candidate"])
                try:
                    try:
                        v_artifacts = await compile_candidate(
                            v_candidate,
                            confirm_assumptions=True,
                            metadata={"source": "cad_views"},
                        )
                    except CadKernelError as first_err:
                        if len(v_candidate.features) <= 1:
                            raise
                        base_end = 1
                        while base_end < len(v_candidate.features) and v_candidate.features[
                            base_end
                        ].kind in ("intersect", "cut_prism"):
                            base_end += 1
                        kept = list(v_candidate.features[:base_end])
                        kept_art = await compile_candidate(
                            v_candidate.model_copy(update={"features": kept}),
                            confirm_assumptions=True,
                            metadata={"source": "cad_views"},
                        )
                        for feat in v_candidate.features[base_end:]:
                            trial = v_candidate.model_copy(update={"features": [*kept, feat]})
                            try:
                                kept_art = await compile_candidate(
                                    trial,
                                    confirm_assumptions=True,
                                    metadata={"source": "cad_views"},
                                )
                                kept.append(feat)
                            except CadKernelError:
                                continue
                        v_artifacts = kept_art
                        v_candidate = v_candidate.model_copy(update={"features": kept})
                        v_reason = f"partial_compile: {str(first_err)[:140]}"
                    v_kr = dict(v_artifacts.report or {})
                    v_ok = True
                except CadKernelError as k_exc:
                    v_reason = f"kernel_compile_failed: {str(k_exc)[:240]}"
                    v_ok = False
            v_refused = (not v_ok) and (v_sheet_kind in ("assembly", "scheme"))
            v_status = "built_unverified" if v_ok else ("refused" if v_refused else "failed")
            res = SimpleNamespace(
                ok=v_ok,
                refused=v_refused,
                degraded=not v_ok,
                build_status=v_status,
                reason=v_reason,
                review_reasons=[],
                sheet_kind=v_sheet_kind,
                candidate=v_candidate,
                artifacts=v_artifacts,
                kernel_report=v_kr,
                labels=list(v_labels or []),
                label_registry=[],
                regions=v_regions,
                code="",
                turns=1,
                methods_read=[],
                engine="views",
                agent_trace=[],
            )
        else:
            runner_fn = (
                run_cad_native_pipeline if method == "cad_native" else pmod.run_cad_api_pipeline
            )
            res = await runner_fn(
                gray,
                router=ai_router,
                enable_visual_audit=True,
                budget_s=budget_s,
                precomputed_reading=precomputed_reading,
            )
        wall_elapsed_s = round(time.monotonic() - started, 2)
        total_elapsed_s = round(wall_elapsed_s + (stage1_cached_s if reading_cache_hit else 0.0), 2)

        kr = res.kernel_report or {}
        bounds_mm = kr.get("bounds_mm")
        vol = kr.get("volume_mm3")
        solid_count = kr.get("solid_count")
        built = bool(
            res.ok
            and (solid_count is None or int(solid_count) == 1)
            and (vol is None or float(vol) > 0.0)
        )

        # STEP Volumetric IoU
        step_iou: float | None = None
        step_iou_detail: dict[str, Any] = {}
        step_bytes = getattr(res.artifacts, "step", None) if res.artifacts is not None else None
        if step_bytes:
            (out_dir / f"{entry.id}.step").write_bytes(step_bytes)
        if entry.truth.step and built and step_bytes:
            try:
                truth_step = _resolve_repo_path(entry.truth.step).read_bytes()
                step_iou_detail = await compare_step_iou(truth_step, step_bytes)
                if isinstance(step_iou_detail.get("iou"), (int, float)):
                    step_iou = round(float(step_iou_detail["iou"]), 4)
            except Exception as exc:  # noqa: BLE001
                step_iou_detail = {"error": f"{type(exc).__name__}: {str(exc)[:180]}"}

        bbox_match = score_bbox_match(bounds_mm if built else None, entry.truth.bbox_mm)
        labels_value_found = score_labels_value_found(
            entry.truth.labels,
            list(res.labels or []),
            kr if built else {},
        )
        labels_at_place: dict[str, Any] = {
            "share": None,
            "kcov_share": labels_value_found.get("kcov_share"),
            "value_found_share": labels_value_found.get("share"),
        }
        reprojection: dict[str, Any] = {}
        r1_independent_status = str(getattr(res, "build_status", "") or "")

        if built and res.candidate is not None:
            eval_reading = precomputed_reading
            if eval_reading is None and reading_file.is_file():
                try:
                    payload = json.loads(reading_file.read_text(encoding="utf-8"))
                    eval_reading, _ = _deserialize_sheet_reading(payload, prepared_png)
                except Exception:  # noqa: BLE001
                    eval_reading = None
            labels_at_place, reprojection, r1_independent_status = await _evaluate_r1_3d_metrics(
                prepared_png,
                gray,
                res.candidate,
                kr,
                precomputed_reading=eval_reading,
                fallback_labels=list(res.labels or []),
                labels_value_found=labels_value_found,
                generation_id=f"r1_eval_{entry.id}",
            )

        eff_build_status = str(
            getattr(res, "build_status", "")
            or (
                "preview_review_required"
                if getattr(res, "degraded", False)
                else ("built_unverified" if built else "blocked")
            )
        )
        agent_trace_list = list(getattr(res, "agent_trace", []) or [])
        builds_count = sum(
            1
            for t in agent_trace_list
            if isinstance(t, dict)
            and t.get("tool") in ("build.exec", "build.run", "build.boolean", "build.patch")
            and t.get("ok") is True
        )
        zooms_count = sum(
            1 for t in agent_trace_list if isinstance(t, dict) and t.get("tool") == "sheet.zoom"
        )
        honest_outcome = score_honest_outcome(
            entry=entry,
            built=built,
            refused=bool(res.refused),
            degraded=bool(getattr(res, "degraded", False)),
            reason=str(res.reason or ""),
            sheet_kind=str(res.sheet_kind or ""),
            review_reasons=list(getattr(res, "review_reasons", []) or []),
        )

        return {
            "id": entry.id,
            "path": entry.path,
            "method": method,
            "mode": "3d",
            "split": entry.split,
            "source": entry.source,
            "kind": entry.kind,
            "class_hint": entry.class_hint,
            "degradation": entry.degradation,
            "expect_refusal": entry.expect_refusal,
            "expect_review": entry.expect_review,
            "has_step_truth": bool(entry.truth.step),
            "step_truth_confirmed": entry.truth.step_confirmed,
            "ok": bool(res.ok),
            "built": built,
            "refused": bool(res.refused),
            "degraded": bool(getattr(res, "degraded", False)),
            "build_status": eff_build_status,
            "r1_independent_status": r1_independent_status,
            "label_registry_count": len(getattr(res, "label_registry", []) or []),
            "reason": str(res.reason or ""),
            "review_reasons": list(getattr(res, "review_reasons", []) or []),
            "sheet_kind": str(res.sheet_kind or ""),
            "bounds_mm": bounds_mm,
            "volume_mm3": round(float(vol), 1) if isinstance(vol, (int, float)) else None,
            "step_iou": step_iou,
            "step_iou_detail": step_iou_detail,
            "bbox_match": bbox_match,
            "labels_value_found": labels_value_found,
            "labels_at_place": labels_at_place,
            "reprojection": reprojection,
            "honest_outcome": honest_outcome,
            "code": str(res.code or ""),
            "turns": int(res.turns or 0),
            "builds_count": builds_count,
            "zooms_count": zooms_count,
            "methods_read": list(getattr(res, "methods_read", []) or []),
            "agent_engine": str(getattr(res, "engine", "") or ""),
            "agent_trace": agent_trace_list,
            "llm_calls_count": llm_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "reading_cache_hit": reading_cache_hit,
            "wall_elapsed_s": wall_elapsed_s,
            "elapsed_s": total_elapsed_s,
            "infra_exception": False,
        }
    except Exception as exc:  # noqa: BLE001
        wall_elapsed_s = round(time.monotonic() - started, 2)
        return {
            "id": entry.id,
            "path": entry.path,
            "method": method,
            "mode": "3d",
            "split": entry.split,
            "source": entry.source,
            "kind": entry.kind,
            "class_hint": entry.class_hint,
            "degradation": entry.degradation,
            "expect_refusal": entry.expect_refusal,
            "expect_review": entry.expect_review,
            "has_step_truth": bool(entry.truth.step),
            "step_truth_confirmed": entry.truth.step_confirmed,
            "ok": False,
            "built": False,
            "refused": False,
            "degraded": True,
            "reason": f"EXCEPTION {type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-1500:],
            "bbox_match": score_bbox_match(None, entry.truth.bbox_mm),
            "labels_at_place": {"share": None, "kcov_share": None},
            "reprojection": {},
            "honest_outcome": score_honest_outcome(
                entry=entry,
                built=False,
                refused=False,
                degraded=True,
                reason=f"EXCEPTION {type(exc).__name__}",
            ),
            "turns": 0,
            "llm_calls_count": llm_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "reading_cache_hit": reading_cache_hit,
            "wall_elapsed_s": wall_elapsed_s,
            "elapsed_s": wall_elapsed_s,
            "infra_exception": True,
        }
    finally:
        ai_router.run = orig_router_run  # type: ignore[method-assign]


async def _run_flat_svg_batch(
    entries: list[BenchEntry],
    *,
    out_dir: Path,
    cache_dir: Path,
    resume: bool,
) -> list[dict[str, Any]]:
    """Run full cad_trace flat_svg pipeline in 2 GPU-clean passes (ComfyUI -> Strata VLM)."""
    from app.ai.cad_flat import run_flat_svg_pipeline
    from app.ai.cad_flat.engineer_constructor import (
        SheetBlueprint,
        audit_redrawn_sheet,
        cleanse_and_populate_title_block,
        read_sheet_blueprint,
        recover_missed_zones_and_labels,
        run_audit_driven_recovery_if_needed,
    )
    from app.ai.cad_flat.geometric_coordinator import coordinate_engineering_geometry
    from app.ai.cad_flat.geometry_refine import refine_geometry_against_raster
    from app.ai.cad_flat.layer_separation import detect_raster_text_regions
    from app.ai.cad_flat.pipeline import _clean_sheet_for_svg
    from app.ai.cad_flat.raster_guard import apply_raster_guard
    from app.ai.cad_flat.svg_to_ir import svg_to_cad_ir
    from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
    from app.ai.cad_ir.dxf_render import verify_dxf_roundtrip
    from app.ai.cad_ir.png_render import render_ir_to_png
    from app.ai.cad_ir.schema import CadIR, TextEntity
    from app.ai.cad_ir.svg_render import render_ir_to_svg
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.router import ai_router
    from app.ai.schemas import AITask
    from app.config import settings

    raw_svg_cache = cache_dir / "flat_raw"
    raw_svg_cache.mkdir(parents=True, exist_ok=True)

    records_by_id: dict[str, dict[str, Any]] = {}
    pending: list[BenchEntry] = []
    for entry in entries:
        rec_path = out_dir / f"{entry.id}.json"
        if resume and rec_path.is_file():
            existing = json.loads(rec_path.read_text(encoding="utf-8"))
            if not existing.get("infra_exception"):
                records_by_id[entry.id] = existing
                print(f"[RESUME] flat_svg {entry.id}", flush=True)
                continue
        pending.append(entry)

    if not pending:
        return [records_by_id[e.id] for e in entries if e.id in records_by_id]

    # Pass 1: ComfyUI Unlimited-SVG for all uncached sheets
    comfy_outputs: dict[str, dict[str, Any]] = {}
    ran_comfy = False
    for entry in pending:
        src_bytes = _resolve_repo_path(entry.path).read_bytes()
        src_sha = hashlib.sha256(src_bytes).hexdigest()[:24]
        svg_cache_file = raw_svg_cache / f"{src_sha}.svg"
        meta_cache_file = raw_svg_cache / f"{src_sha}.meta.json"

        if svg_cache_file.is_file() and meta_cache_file.is_file():
            raw_svg = svg_cache_file.read_bytes()
            meta = json.loads(meta_cache_file.read_text(encoding="utf-8"))
            comfy_outputs[entry.id] = {
                "src_bytes": src_bytes,
                "raw_svg": raw_svg,
                "comfy_elapsed_s": float(meta.get("comfy_elapsed_s") or 0.0),
                "error": None,
            }
            print(f"[CACHE-SVG] {entry.id}", flush=True)
        else:
            print(f"[COMFY-SVG] {entry.id} ...", flush=True)
            t0 = time.monotonic()
            try:
                flat_res = await asyncio.to_thread(
                    run_flat_svg_pipeline,
                    src_bytes,
                    comfy_url=settings.comfyui_url,
                    checkpoint=settings.unlimited_svg_checkpoint,
                    timeout_s=settings.unlimited_svg_timeout_s,
                )
                ran_comfy = True
                dt_s = round(time.monotonic() - t0, 2)
                svg_cache_file.write_bytes(flat_res.raw_svg_bytes)
                meta_cache_file.write_text(
                    json.dumps({"comfy_elapsed_s": dt_s}, indent=2), encoding="utf-8"
                )
                comfy_outputs[entry.id] = {
                    "src_bytes": src_bytes,
                    "raw_svg": flat_res.raw_svg_bytes,
                    "comfy_elapsed_s": dt_s,
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001
                ran_comfy = True
                comfy_outputs[entry.id] = {
                    "src_bytes": src_bytes,
                    "raw_svg": None,
                    "comfy_elapsed_s": round(time.monotonic() - t0, 2),
                    "error": f"{type(exc).__name__}: {exc}",
                }

    if ran_comfy:
        _free_comfyui_vram()

    # Pass 2: Single precision Strata VLM session across all pending 2D sheets
    async with precision_task_session(
        AITask.DRAWING_ANALYSIS_VLM, reason="bench.flat_svg.engineer"
    ):
        for entry in pending:
            item = comfy_outputs[entry.id]
            src_bytes = item["src_bytes"]
            comfy_s = float(item["comfy_elapsed_s"])
            if item["error"] or not item["raw_svg"]:
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "flat_svg",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": False,
                    "reason": item["error"] or "empty_svg",
                    "metrics_2d": {},
                    "recall_4px": None,
                    "precision_4px": None,
                    "dxf_roundtrip_ok": False,
                    "elapsed_s": comfy_s,
                    "infra_exception": True,
                }
                records_by_id[entry.id] = rec
                (out_dir / f"{entry.id}.json").write_text(
                    json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                continue

            print(f"[VLM-2D] {entry.id} ...", flush=True)
            t_vlm = time.monotonic()
            orig_run = ai_router.run
            vlm_calls = 0
            total_tokens = 0

            async def _spy_run(req: Any, *a: Any, **kw: Any) -> Any:
                nonlocal vlm_calls, total_tokens
                vlm_calls += 1
                resp = await orig_run(req, *a, **kw)
                usage = getattr(resp, "usage", None)
                if isinstance(usage, dict):
                    total_tokens += int(
                        usage.get("total_tokens")
                        or (usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                        + (usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                    )
                elif usage is not None:
                    total_tokens += int(
                        getattr(usage, "total_tokens", None)
                        or (getattr(usage, "input_tokens", None) or 0)
                        + (getattr(usage, "output_tokens", None) or 0)
                    )
                return resp

            ai_router.run = _spy_run  # type: ignore[method-assign]
            try:
                dec = cv2.imdecode(np.frombuffer(src_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
                img_h, img_w = (dec.shape[0], dec.shape[1]) if dec is not None else (1000, 1400)
                cleaned = (_clean_sheet_for_svg(dec) if dec is not None else src_bytes) or src_bytes
                ir = svg_to_cad_ir(item["raw_svg"], image_width=img_w, image_height=img_h)

                existing_texts = [e for e in ir.entities if isinstance(e, TextEntity)]
                raster_candidates = detect_raster_text_regions(cleaned, existing_texts)
                if raster_candidates:
                    ir.entities.extend(raster_candidates)

                blueprint = SheetBlueprint()
                vlm_text_count = 0
                audit_dict: dict[str, Any] = {}
                zone_stats: dict[str, int] = {}
                vlm_err: str | None = None
                try:
                    blueprint = await read_sheet_blueprint(cleaned)
                    vlm_text_count = await refine_flat_texts_with_vlm(ir, cleaned)
                    refine_geometry_against_raster(ir, cleaned, sheet_class=blueprint.sheet_class)
                    cleanse_and_populate_title_block(ir, blueprint)
                    zone_stats = await recover_missed_zones_and_labels(ir, cleaned, blueprint)
                    if zone_stats.get("zone_entities_added", 0) > 0:
                        coordinate_engineering_geometry(
                            ir, cleaned, sheet_class=blueprint.sheet_class
                        )
                    thin_px = 1 if max(img_w, img_h) < 2000 else 2
                    thick_px = 2 if max(img_w, img_h) < 2000 else 3
                    preview_png = render_ir_to_png(
                        ir, keep_raster=None, thin_px=thin_px, thick_px=thick_px, draw_text=True
                    )
                    audit_dict = await audit_redrawn_sheet(cleaned, preview_png, blueprint)
                    audit_recovery = await run_audit_driven_recovery_if_needed(
                        ir, cleaned, blueprint, audit_dict
                    )
                    if audit_recovery.get("triggered"):
                        zone_stats["zones_recovered"] = int(
                            zone_stats.get("zones_recovered", 0)
                        ) + int(audit_recovery.get("zones_recovered", 0))
                        zone_stats["zone_entities_added"] = int(
                            zone_stats.get("zone_entities_added", 0)
                        ) + int(audit_recovery.get("zone_entities_added", 0))
                        zone_stats["zone_texts_added"] = int(
                            zone_stats.get("zone_texts_added", 0)
                        ) + int(audit_recovery.get("zone_texts_added", 0))
                        zone_stats["audit_recovery_triggered"] = 1
                except Exception as exc:  # noqa: BLE001 — same fallback as cad_trace
                    vlm_err = f"{type(exc).__name__}: {str(exc)[:200]}"
                    refine_geometry_against_raster(ir, cleaned)

                refined_svg = render_ir_to_svg(ir)
                guard = apply_raster_guard(ir, cleaned, refined_svg)
                dxf_check = verify_dxf_roundtrip(ir)

                metrics_2d: dict[str, Any] = {}
                if entry.truth.ir_json:
                    truth_ir = CadIR.model_validate_json(
                        _resolve_repo_path(entry.truth.ir_json).read_text(encoding="utf-8")
                    )
                    metrics_2d = score_2d_ir_against_truth(ir, truth_ir)

                vlm_s = round(time.monotonic() - t_vlm, 2)
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "flat_svg",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": True,
                    "entities_total": len(ir.entities),
                    "vlm_texts": vlm_text_count,
                    "vlm_error": vlm_err,
                    "zone_stats": zone_stats,
                    "audit": audit_dict,
                    "metrics_2d": metrics_2d,
                    "recall_2px": guard.recall_2px,
                    "recall_4px": guard.recall_4px,
                    "precision_2px": guard.precision_2px,
                    "precision_4px": guard.precision_4px,
                    "drift_med_px": guard.drift_med_px,
                    "dxf_roundtrip_ok": bool(dxf_check.get("ok")),
                    "llm_calls_count": vlm_calls,
                    "total_tokens": total_tokens,
                    "comfy_elapsed_s": comfy_s,
                    "vlm_elapsed_s": vlm_s,
                    "elapsed_s": round(comfy_s + vlm_s, 2),
                    "infra_exception": False,
                }
            except Exception as exc:  # noqa: BLE001
                vlm_s = round(time.monotonic() - t_vlm, 2)
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "flat_svg",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": False,
                    "reason": f"EXCEPTION {type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc()[-1500:],
                    "metrics_2d": {},
                    "recall_4px": None,
                    "precision_4px": None,
                    "dxf_roundtrip_ok": False,
                    "elapsed_s": round(comfy_s + vlm_s, 2),
                    "infra_exception": True,
                }
            finally:
                ai_router.run = orig_run  # type: ignore[method-assign]

            records_by_id[entry.id] = rec
            (out_dir / f"{entry.id}.json").write_text(
                json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            m2 = rec.get("metrics_2d") or {}
            print(
                f"[DONE] flat_svg {entry.id}: ok={rec['ok']} lbl={m2.get('label_recall_exact')} "
                f"dim={m2.get('dimension_agreement_share')} lc={m2.get('line_class_accuracy')} "
                f"r4={rec.get('recall_4px')} elapsed={rec.get('elapsed_s')}s",
                flush=True,
            )

    return [records_by_id[e.id] for e in entries if e.id in records_by_id]


async def _run_cad_agent_2d_batch(
    entries: list[BenchEntry],
    *,
    out_dir: Path,
    cache_dir: Path,
    resume: bool,
    budget_s: float = 7200.0,
) -> list[dict[str, Any]]:
    """Run P8 `cad_agent_2d` in 2 GPU-clean passes (cached ComfyUI SVG or DXF seed -> 2D agent)."""
    from app.ai.cad_agent.pipeline import run_cad_agent_2d_pipeline
    from app.ai.cad_flat import run_flat_svg_pipeline
    from app.ai.cad_ir.adapters.from_dxf import dxf_to_ir
    from app.ai.cad_ir.dxf_render import verify_dxf_roundtrip
    from app.ai.cad_ir.png_render import render_ir_to_png
    from app.ai.cad_ir.resize import ensure_min_long_side, fit_ir_to_long_side
    from app.ai.cad_ir.schema import CadIR
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.router import ai_router
    from app.ai.schemas import AITask
    from app.config import settings

    raw_svg_cache = cache_dir / "flat_raw"
    raw_svg_cache.mkdir(parents=True, exist_ok=True)

    records_by_id: dict[str, dict[str, Any]] = {}
    pending: list[BenchEntry] = []
    for entry in entries:
        rec_path = out_dir / f"{entry.id}.json"
        if resume and rec_path.is_file():
            existing = json.loads(rec_path.read_text(encoding="utf-8"))
            if not existing.get("infra_exception"):
                records_by_id[entry.id] = existing
                print(f"[RESUME] cad_agent_2d {entry.id}", flush=True)
                continue
        pending.append(entry)

    if not pending:
        return [records_by_id[e.id] for e in entries if e.id in records_by_id]

    comfy_outputs: dict[str, dict[str, Any]] = {}
    for entry in pending:
        is_dxf_entry = (
            entry.source == "dxf-truth" and bool(entry.truth.ir_dxf)
        ) or entry.path.lower().endswith(".dxf")
        if is_dxf_entry:
            try:
                dxf_rel = (
                    entry.path if entry.path.lower().endswith(".dxf") else str(entry.truth.ir_dxf)
                )
                dxf_bytes = _resolve_repo_path(dxf_rel).read_bytes()
                seed_ir = fit_ir_to_long_side(
                    ensure_min_long_side(dxf_to_ir(dxf_bytes), 1400), 2048
                )
                src_bytes = (
                    render_ir_to_png(seed_ir, keep_raster=None, draw_text=True)
                    if entry.path.lower().endswith(".dxf")
                    else _resolve_repo_path(entry.path).read_bytes()
                )
                comfy_outputs[entry.id] = {
                    "src_bytes": src_bytes,
                    "raw_svg": None,
                    "seed_ir": seed_ir,
                    "comfy_elapsed_s": 0.0,
                    "error": None,
                }
                print(f"[DXF-SEED] {entry.id}", flush=True)
            except Exception as exc:  # noqa: BLE001
                comfy_outputs[entry.id] = {
                    "src_bytes": b"",
                    "raw_svg": None,
                    "seed_ir": None,
                    "comfy_elapsed_s": 0.0,
                    "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                }
            continue

        src_bytes = _resolve_repo_path(entry.path).read_bytes()
        src_sha = hashlib.sha256(src_bytes).hexdigest()[:24]
        svg_cache_file = raw_svg_cache / f"{src_sha}.svg"
        meta_cache_file = raw_svg_cache / f"{src_sha}.meta.json"
        if svg_cache_file.is_file() and meta_cache_file.is_file():
            raw_svg = svg_cache_file.read_bytes()
            meta = json.loads(meta_cache_file.read_text(encoding="utf-8"))
            comfy_outputs[entry.id] = {
                "src_bytes": src_bytes,
                "raw_svg": raw_svg,
                "seed_ir": None,
                "comfy_elapsed_s": float(meta.get("comfy_elapsed_s") or 0.0),
                "error": None,
            }
            print(f"[CACHE-SVG] {entry.id}", flush=True)
        else:
            print(f"[COMFY-SVG] {entry.id} ...", flush=True)
            t0 = time.monotonic()
            try:
                flat_res = await asyncio.to_thread(
                    run_flat_svg_pipeline,
                    src_bytes,
                    comfy_url=settings.comfyui_url,
                    checkpoint=settings.unlimited_svg_checkpoint,
                    timeout_s=settings.unlimited_svg_timeout_s,
                )
                dt_s = round(time.monotonic() - t0, 2)
                svg_cache_file.write_bytes(flat_res.raw_svg_bytes)
                meta_cache_file.write_text(
                    json.dumps({"comfy_elapsed_s": dt_s}, indent=2), encoding="utf-8"
                )
                comfy_outputs[entry.id] = {
                    "src_bytes": src_bytes,
                    "raw_svg": flat_res.raw_svg_bytes,
                    "seed_ir": None,
                    "comfy_elapsed_s": dt_s,
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001
                comfy_outputs[entry.id] = {
                    "src_bytes": src_bytes,
                    "raw_svg": None,
                    "seed_ir": None,
                    "comfy_elapsed_s": round(time.monotonic() - t0, 2),
                    "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                }

    async with precision_task_session(AITask.DRAWING_ANALYSIS_VLM, reason="bench.cad_agent_2d"):
        for idx, entry in enumerate(pending, start=1):
            item = comfy_outputs[entry.id]
            comfy_s = float(item["comfy_elapsed_s"])
            if item["error"] or (not item["raw_svg"] and item.get("seed_ir") is None):
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "cad_agent_2d",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": False,
                    "error": item["error"] or "empty raw svg",
                    "comfy_elapsed_s": comfy_s,
                    "elapsed_s": comfy_s,
                    "infra_exception": True,
                }
                records_by_id[entry.id] = rec
                (out_dir / f"{entry.id}.json").write_text(
                    json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                continue

            print(f"[AGENT-2D {idx}/{len(pending)}] {entry.id} ...", flush=True)
            t_vlm = time.monotonic()
            try:
                seed_ir = item.get("seed_ir")
                res_2d = await run_cad_agent_2d_pipeline(
                    item["src_bytes"],
                    raw_svg_bytes=item["raw_svg"],
                    seed_ir=seed_ir,
                    is_vector_source=bool(seed_ir is not None),
                    router=ai_router,
                    budget_s=budget_s,
                    generation_id=f"bench_2d_{entry.id}",
                )
                ir = res_2d.ir
                guard = res_2d.guard
                dxf_check = verify_dxf_roundtrip(ir)
                metrics_2d: dict[str, Any] = {}
                if entry.truth.ir_json:
                    truth_ir = CadIR.model_validate_json(
                        _resolve_repo_path(entry.truth.ir_json).read_text(encoding="utf-8")
                    )
                    metrics_2d = score_2d_ir_against_truth(ir, truth_ir)
                vlm_s = round(time.monotonic() - t_vlm, 2)
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "cad_agent_2d",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": bool(res_2d.ok),
                    "build_status": res_2d.build_status,
                    "turns": res_2d.turns,
                    "methods_read": list(res_2d.methods_read),
                    "entities_total": len(ir.entities),
                    "vlm_texts": res_2d.vlm_texts,
                    "metrics_2d": metrics_2d,
                    "recall_2px": getattr(guard, "recall_2px", 0.0) if guard else 0.0,
                    "recall_4px": getattr(guard, "recall_4px", 0.0) if guard else 0.0,
                    "precision_2px": getattr(guard, "precision_2px", 0.0) if guard else 0.0,
                    "precision_4px": getattr(guard, "precision_4px", 0.0) if guard else 0.0,
                    "drift_med_px": getattr(guard, "drift_med_px", 0.0) if guard else 0.0,
                    "dxf_roundtrip_ok": bool(dxf_check.get("ok")),
                    "warnings": list(res_2d.warnings),
                    "comfy_elapsed_s": comfy_s,
                    "vlm_elapsed_s": vlm_s,
                    "elapsed_s": round(comfy_s + vlm_s, 2),
                    "infra_exception": False,
                }
            except Exception as exc:  # noqa: BLE001
                vlm_s = round(time.monotonic() - t_vlm, 2)
                rec = {
                    "id": entry.id,
                    "path": entry.path,
                    "method": "cad_agent_2d",
                    "mode": "2d",
                    "split": entry.split,
                    "source": entry.source,
                    "line_class_auto_truth": entry.truth.line_class_auto,
                    "kind": entry.kind,
                    "class_hint": entry.class_hint,
                    "degradation": entry.degradation,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                    "comfy_elapsed_s": comfy_s,
                    "vlm_elapsed_s": vlm_s,
                    "elapsed_s": round(comfy_s + vlm_s, 2),
                    "infra_exception": True,
                }
            records_by_id[entry.id] = rec
            (out_dir / f"{entry.id}.json").write_text(
                json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(
                f"[DONE 2D {idx}/{len(pending)}] {entry.id}: ok={rec.get('ok')} "
                f"turns={rec.get('turns')} labels={(rec.get('metrics_2d') or {}).get('label_recall_exact')} "
                f"dim_agree={(rec.get('metrics_2d') or {}).get('dimension_agreement_share')} "
                f"line_cls={(rec.get('metrics_2d') or {}).get('line_class_accuracy')} "
                f"r4={rec.get('recall_4px')} dxf={rec.get('dxf_roundtrip_ok')} ({rec.get('elapsed_s')}s)",
                flush=True,
            )

    return [records_by_id[e.id] for e in entries if e.id in records_by_id]


def _write_run_outputs(
    out_dir: Path,
    records: list[dict[str, Any]],
    *,
    tag: str,
    method: str,
    split: str,
    mode: BenchMode,
    out_root: Path,
    baseline: str | None,
) -> dict[str, Any]:
    summary = aggregate_bench_records(records, mode=mode)
    payload = {
        "tag": tag,
        "method": method,
        "mode": mode,
        "split": split,
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "summary": summary,
        "records": records,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(
        render_summary_markdown(records, summary, tag=tag, method=method, split=split, mode=mode),
        encoding="utf-8",
    )
    if baseline:
        base_dir = out_root / baseline
        base_summary_path = base_dir / "summary.json"
        if base_dir.is_dir():
            base_records: list[dict[str, Any]] = []
            if base_summary_path.is_file():
                base_data = json.loads(base_summary_path.read_text(encoding="utf-8"))
                base_records = list(base_data.get("records") or [])
            if not base_records:
                for p in sorted(base_dir.glob("*.json")):
                    if p.name == "summary.json" or not p.is_file():
                        continue
                    try:
                        rec = json.loads(p.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001
                        continue
                    if isinstance(rec, dict) and rec.get("id"):
                        base_records.append(rec)
            curr_ids = {str(r.get("id")) for r in records}
            if curr_ids and len(curr_ids) < len(base_records):
                base_records = [r for r in base_records if str(r.get("id")) in curr_ids]
            diff_md = render_diff_markdown(
                records, base_records, curr_tag=tag, base_tag=baseline, mode=mode
            )
            (out_dir / f"diff_vs_{baseline}.md").write_text(diff_md, encoding="utf-8")
    return summary


async def _main_async(args: argparse.Namespace) -> int:
    method = str(args.method)
    mode = METHOD_TO_MODE[method]
    manifest_path = _resolve_repo_path(args.manifest)
    manifest = BenchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))

    id_filter = (
        {item.strip() for item in str(args.ids).split(",") if item.strip()} if args.ids else None
    )
    entries = [
        e
        for e in manifest.entries
        if mode in e.modes
        and (args.split == "all" or e.split == args.split)
        and (id_filter is None or e.id in id_filter)
    ]
    if not entries:
        print(
            f"[ERROR] No manifest entries matched mode={mode}, split={args.split}, ids={args.ids}",
            file=sys.stderr,
        )
        return 2

    out_root = _resolve_repo_path(args.out_root)
    out_dir = out_root / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = out_root / "_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"[START] tag={args.tag} method={method} mode={mode} split={args.split} count={len(entries)}",
        flush=True,
    )

    if mode == "2d":
        if method == "cad_agent_2d":
            records = await _run_cad_agent_2d_batch(
                entries,
                out_dir=out_dir,
                cache_dir=cache_dir,
                resume=bool(args.resume),
                budget_s=float(args.budget_s) if args.budget_s is not None else 7200.0,
            )
        else:
            records = await _run_flat_svg_batch(
                entries, out_dir=out_dir, cache_dir=cache_dir, resume=bool(args.resume)
            )
        summary = _write_run_outputs(
            out_dir,
            records,
            tag=args.tag,
            method=method,
            split=args.split,
            mode="2d",
            out_root=out_root,
            baseline=args.baseline,
        )
        print(f"[SUMMARY] {json.dumps(summary, ensure_ascii=False)}", flush=True)
        return 0

    # 3D batch: Pass 1 (prepare/upscale) -> Pass 2 (warm Strata VLM session)
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.schemas import AITask

    prepared = _prepare_3d_sheets(entries, cache_dir, allow_upscale=not bool(args.no_upscale))
    reading_fp = _reading_code_fingerprint()
    records: list[dict[str, Any]] = []

    async with precision_task_session(AITask.CAD_SPEC_READ, reason=f"bench.{method}.{args.tag}"):
        for idx, entry in enumerate(entries, start=1):
            rec_path = out_dir / f"{entry.id}.json"
            if args.resume and rec_path.is_file():
                existing = json.loads(rec_path.read_text(encoding="utf-8"))
                if not existing.get("infra_exception"):
                    records.append(existing)
                    print(f"[RESUME {idx}/{len(entries)}] {entry.id}", flush=True)
                    continue

            print(
                f"[RUN {idx}/{len(entries)}] {method} {entry.id} ({entry.class_hint}) ...",
                flush=True,
            )
            prep_png, prep_sha = prepared[entry.id]
            eff_budget_s = (
                float(args.budget_s)
                if args.budget_s is not None
                else (7200.0 if method in ("cad_agent", "cad_agent_2d") else 1800.0)
            )
            rec = await _eval_3d_entry(
                entry,
                prep_png,
                prep_sha,
                method=method,
                out_dir=out_dir,
                cache_dir=cache_dir,
                reading_fp=reading_fp,
                use_reading_cache=not bool(args.no_reading_cache),
                budget_s=eff_budget_s,
            )
            records.append(rec)
            rec_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            _write_run_outputs(
                out_dir,
                records,
                tag=args.tag,
                method=method,
                split=args.split,
                mode="3d",
                out_root=out_root,
                baseline=args.baseline,
            )
            print(
                f"[DONE {idx}/{len(entries)}] {entry.id}: built={rec.get('built')} "
                f"refused={rec.get('refused')} iou={rec.get('step_iou')} "
                f"bbox1%={(rec.get('bbox_match') or {}).get('match_1pct')} "
                f"lap={(rec.get('labels_at_place') or {}).get('share')} "
                f"reproj={(rec.get('reprojection') or {}).get('f1')} "
                f"elapsed={rec.get('elapsed_s')}s (wall={rec.get('wall_elapsed_s')}s)",
                flush=True,
            )

    summary = _write_run_outputs(
        out_dir,
        records,
        tag=args.tag,
        method=method,
        split=args.split,
        mode="3d",
        out_root=out_root,
        baseline=args.baseline,
    )
    print(f"[SUMMARY] {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return 0


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
