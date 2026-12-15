#!/usr/bin/env python3
"""Corpus evaluation harness for the Hermes-style FreeCAD CAD API pipeline.

Runs ``run_cad_api_pipeline`` over a list of drawing images, captures every
VLM call, saves per-file JSON + orthographic audit overlay PNG + summary.md.

Usage:
    python backend/scripts/cad_api_corpus_eval.py --tag baseline --out /tmp/cad_api_eval \
        [--type path_or_name=arbitrary_mechanical_part ...] img1.png img2.jpg ...
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image


def _fmt_bounds(bounds: Any) -> str:
    if isinstance(bounds, dict):
        vals = [bounds.get("x"), bounds.get("y"), bounds.get("z")]
        if all(isinstance(v, (int, float)) for v in vals):
            return " x ".join(f"{float(v):.1f}" for v in vals)
    if isinstance(bounds, (list, tuple)) and len(bounds) == 3:
        if all(isinstance(v, (int, float)) for v in bounds):
            return " x ".join(f"{float(v):.1f}" for v in bounds)
    return "-"


async def _eval_one(
    img_path: Path,
    out_dir: Path,
    *,
    method: str = "cad_api",
    digitization_type: str | None = None,
    budget_s: float = 600.0,
) -> dict[str, Any]:
    import app.ai.cad_api_constructor.pipeline as pipeline_mod
    from app.ai.cad_api_constructor.inspection import evaluate_unified_kernel_coverage
    from app.ai.cad_native.pipeline import run_cad_native_pipeline

    gray = np.asarray(Image.open(img_path).convert("L"))
    llm_calls: list[dict[str, Any]] = []
    orig_ask = pipeline_mod._ask_vlm_free

    async def _spy_ask(prompt: str, image_b64: str, **kw: Any) -> Any:
        t0 = time.monotonic()
        err_msg: str | None = None
        out: Any = ""
        try:
            out = await orig_ask(prompt, image_b64, **kw)
            return out
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            safe_kw = {k: v for k, v in kw.items() if k != "router"}
            out_text = out[0] if isinstance(out, tuple) else out
            llm_calls.append(
                {
                    "prompt_head": prompt[:160],
                    "prompt_len": len(prompt),
                    "kw": safe_kw,
                    "secs": round(time.monotonic() - t0, 2),
                    "out": str(out_text or ""),
                    **({"error": err_msg} if err_msg else {}),
                }
            )

    pipeline_mod._ask_vlm_free = _spy_ask
    started = time.monotonic()
    try:
        runner_fn = (
            run_cad_native_pipeline if method == "cad_native" else pipeline_mod.run_cad_api_pipeline
        )
        sig = inspect.signature(runner_fn)
        call_kwargs: dict[str, Any] = {
            "enable_visual_audit": True,
            "budget_s": budget_s,
        }
        if digitization_type is not None and "digitization_type" in sig.parameters:
            call_kwargs["digitization_type"] = digitization_type
        filtered_kwargs = {k: v for k, v in call_kwargs.items() if k in sig.parameters}
        res = await runner_fn(gray, **filtered_kwargs)
        elapsed_s = round(time.monotonic() - started, 2)

        kr = res.kernel_report or {}
        bounds = kr.get("bounds_mm")
        volume_mm3 = kr.get("volume_mm3")
        bodies = kr.get("bodies") or []
        body_count = len(bodies) if isinstance(bodies, list) and bodies else (1 if res.ok else 0)
        cov = res.coverage or {}
        kcov = (
            cov.get("kernel_only")
            if isinstance(cov.get("kernel_only"), dict)
            else evaluate_unified_kernel_coverage(list(res.labels or []), kr)
        )
        degraded = bool(getattr(res, "degraded", False))
        review_reasons = list(getattr(res, "review_reasons", []) or [])

        record: dict[str, Any] = {
            "file": str(img_path),
            "stem": img_path.stem,
            "method": method,
            "digitization_type": digitization_type,
            "ok": bool(res.ok),
            "refused": bool(res.refused),
            "reason": str(res.reason or ""),
            "sheet_kind": str(res.sheet_kind or ""),
            "bounds_mm": bounds,
            "volume_mm3": round(float(volume_mm3), 1)
            if isinstance(volume_mm3, (int, float))
            else None,
            "body_count": body_count,
            "coverage": {
                "share": cov.get("share"),
                "explained_count": len(cov.get("explained") or []),
                "missing_count": len(cov.get("missing") or []),
                "missing": list(cov.get("missing") or []),
            },
            "kernel_coverage": {
                "share": kcov.get("share"),
                "explained_count": len(kcov.get("explained") or []),
                "missing_count": len(kcov.get("missing") or []),
                "missing": list(kcov.get("missing") or []),
            },
            "cosmetic_threads": list(kr.get("cosmetic_threads") or []),
            "missing_data": list(res.candidate.missing_data or []) if res.candidate else [],
            "labels_count": len(res.labels or []),
            "labels": list(res.labels or []),
            "notes": list(res.notes or []),
            "degraded": degraded,
            "review_reasons": review_reasons,
            "code": str(res.code or ""),
            "turns": int(res.turns or 0),
            "elapsed_s": elapsed_s,
            "llm_calls": llm_calls,
        }
        if res.overlay_png:
            (out_dir / f"{img_path.stem}_overlay.png").write_bytes(res.overlay_png)
        if getattr(res, "brep_bytes", None):
            (out_dir / f"{img_path.stem}.brep").write_bytes(res.brep_bytes)
        step_bytes = getattr(res.artifacts, "step", None) if res.artifacts is not None else None
        if step_bytes:
            (out_dir / f"{img_path.stem}.step").write_bytes(step_bytes)
        return record
    except Exception as exc:  # noqa: BLE001
        elapsed_s = round(time.monotonic() - started, 2)
        return {
            "file": str(img_path),
            "stem": img_path.stem,
            "digitization_type": digitization_type,
            "ok": False,
            "refused": False,
            "reason": f"EXCEPTION {type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-2000:],
            "bounds_mm": None,
            "volume_mm3": None,
            "body_count": 0,
            "coverage": {"share": None, "explained_count": 0, "missing_count": 0, "missing": []},
            "kernel_coverage": {
                "share": None,
                "explained_count": 0,
                "missing_count": 0,
                "missing": [],
            },
            "cosmetic_threads": [],
            "missing_data": [],
            "labels_count": 0,
            "labels": [],
            "notes": [],
            "degraded": True,
            "review_reasons": [f"EXCEPTION {type(exc).__name__}: {exc}"],
            "code": "",
            "turns": 0,
            "elapsed_s": elapsed_s,
            "llm_calls": llm_calls,
        }
    finally:
        pipeline_mod._ask_vlm_free = orig_ask


def _write_summary(out_dir: Path, tag: str, records: list[dict[str, Any]]) -> None:
    ok_count = sum(1 for r in records if r.get("ok"))
    deg_count = sum(1 for r in records if r.get("degraded"))
    lines = [
        f"# CAD API Corpus Eval — `{tag}`",
        "",
        f"Total: **{len(records)}**, OK: **{ok_count}/{len(records)}**, Degraded: **{deg_count}**",
        "",
        "| stem | ok | bounds (mm) | volume (mm³) | coverage | kernel_cov | turns | elapsed (s) | degraded |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in records:
        cov_share = (r.get("coverage") or {}).get("share")
        cov_str = f"{cov_share:.1%}" if isinstance(cov_share, (int, float)) else "-"
        kcov_share = (r.get("kernel_coverage") or {}).get("share")
        kcov_str = f"{kcov_share:.1%}" if isinstance(kcov_share, (int, float)) else "-"
        vol = r.get("volume_mm3")
        vol_str = f"{vol:,.0f}" if isinstance(vol, (int, float)) else "-"
        ok_str = "yes" if r.get("ok") else ("refused" if r.get("refused") else "NO")
        deg_str = "yes" if r.get("degraded") else "no"
        lines.append(
            f"| `{r['stem']}` | {ok_str} | {_fmt_bounds(r.get('bounds_mm'))} | {vol_str} "
            f"| {cov_str} | {kcov_str} | {r.get('turns', 0)} | {r.get('elapsed_s', 0):.1f} | {deg_str} |"
        )
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _main_async(args: argparse.Namespace) -> int:
    out_dir = Path(args.out) / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)

    type_map: dict[str, str] = {}
    for spec in args.type or []:
        if "=" not in spec:
            raise ValueError(f"--type must be PATH=digitization_type, got {spec!r}")
        k, v = spec.split("=", 1)
        type_map[k.strip()] = v.strip()

    records: list[dict[str, Any]] = []
    for raw_path in args.images:
        img_path = Path(raw_path)
        if not img_path.is_file():
            print(f"[SKIP] missing file: {img_path}", file=sys.stderr, flush=True)
            continue
        dtype = (
            type_map.get(str(img_path))
            or type_map.get(img_path.name)
            or type_map.get(img_path.stem)
        )
        print(
            f"[RUN] {img_path.name} (method={args.method}, type={dtype or 'auto'}) ...", flush=True
        )
        rec = await _eval_one(
            img_path,
            out_dir,
            method=args.method,
            digitization_type=dtype,
            budget_s=float(args.budget),
        )
        records.append(rec)
        (out_dir / f"{img_path.stem}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        _write_summary(out_dir, args.tag, records)
        print(
            f"[DONE] {img_path.name}: ok={rec['ok']} bounds={_fmt_bounds(rec.get('bounds_mm'))} "
            f"vol={rec.get('volume_mm3')} cov={(rec.get('coverage') or {}).get('share')} "
            f"kcov={(rec.get('kernel_coverage') or {}).get('share')} "
            f"turns={rec.get('turns')} elapsed={rec.get('elapsed_s')}s degraded={rec.get('degraded')}",
            flush=True,
        )

    _write_summary(out_dir, args.tag, records)
    print(f"Summary written to {out_dir / 'summary.md'}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate CAD API pipeline on a drawing corpus.")
    parser.add_argument("--tag", required=True, help="Run tag (e.g. baseline, after, native)")
    parser.add_argument(
        "--method",
        choices=("cad_api", "cad_native"),
        default="cad_api",
        help="3D digitization engine to evaluate",
    )
    parser.add_argument("--out", default="/tmp/cad_api_eval", help="Output base directory")
    parser.add_argument("--budget", type=float, default=600.0, help="Per-drawing time budget (s)")
    parser.add_argument(
        "--type",
        action="append",
        default=[],
        help="Optional PATH_OR_NAME=digitization_type override (repeatable)",
    )
    parser.add_argument("images", nargs="+", help="Drawing image paths")
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
