"""Shared models, privacy guards, deterministic metrics, and diff helpers for CAD benchmarks.

Used by:
- ``backend/scripts/build_digitization_bench.py`` (P0.1 corpus manifest builder)
- ``backend/scripts/cad_digitize_bench.py`` (P0.2 unified benchmark harness)
- ``backend/tests/test_cad_digitize_bench.py`` (deterministic unit tests)
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.ai.cad_api_constructor.inspection import evaluate_unified_kernel_coverage
from app.ai.cad_ir.schema import (
    Arc,
    CadIR,
    Circle,
    DimensionEntity,
    Entity,
    Polyline,
    Segment,
    TextEntity,
)
from app.ai.cad_views.labels import parse_label

FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = (
    "cleanup_test_files",
    "test_vector_files",
    "example-invoices",
    "/tmp",
    "tmp/",
)

BenchMode = Literal["3d", "2d"]
BenchKind = Literal["detail", "assembly", "scheme"]
BenchSplit = Literal["dev", "holdout"]


class BenchTruth(BaseModel):
    """Ground-truth references for a single benchmark entry."""

    step: str | None = None
    step_confirmed: bool | None = None
    line_class_auto: bool | None = None
    bbox_mm: list[float] | None = None
    labels: list[dict[str, Any] | str] | None = None
    ir_dxf: str | None = None
    ir_json: str | None = None


_REAL_SCAN_SOURCES: frozenset[str] = frozenset({"test-drawings", "real-web"})
_UNCONFIRMED_REAL_STEP_IDS: frozenset[str] = frozenset(
    {"part_03_vtulka_gost", "4264de9f_p008", "4264de9f_p081", "c8d8313e_p006"}
)
_AUTO_2D_LINE_CLASS_IDS: frozenset[str] = frozenset(
    {
        "part_03_vtulka_gost",
        "part_05_krishka_gost",
        "4264de9f_p008",
        "4264de9f_p081",
        "4264de9f_p076",
        "793539cc_p013",
    }
)


def is_step_truth_confirmed(rec: dict[str, Any] | BenchEntry) -> bool:
    """Return False when a 3D STEP ground truth has not yet been confirmed by a human (R6.3.2)."""
    if isinstance(rec, BenchEntry):
        if rec.truth.step_confirmed is not None:
            return bool(rec.truth.step_confirmed)
        if not rec.truth.step:
            return True
        return str(rec.source or "") not in _REAL_SCAN_SOURCES
    flag = rec.get("step_truth_confirmed")
    if isinstance(flag, bool):
        return flag
    src = str(rec.get("source") or "")
    if src:
        return src not in _REAL_SCAN_SOURCES
    return str(rec.get("id") or "") not in _UNCONFIRMED_REAL_STEP_IDS


def is_line_class_auto_truth(rec: dict[str, Any] | BenchEntry) -> bool:
    """Return True when a 2D truth's line_class labels came from automatic OpenCV classification (R6.3.3)."""
    if isinstance(rec, BenchEntry):
        if rec.truth.line_class_auto is not None:
            return bool(rec.truth.line_class_auto)
        return str(rec.source or "") in _REAL_SCAN_SOURCES
    flag = rec.get("line_class_auto_truth")
    if isinstance(flag, bool):
        return flag
    src = str(rec.get("source") or "")
    if src:
        return src in _REAL_SCAN_SOURCES
    return str(rec.get("id") or "") in _AUTO_2D_LINE_CLASS_IDS


class BenchEntry(BaseModel):
    """Single sheet entry in the unified digitization benchmark manifest."""

    id: str
    path: str
    modes: list[BenchMode] = Field(min_length=1)
    kind: BenchKind
    class_hint: str
    split: BenchSplit
    source: str
    degradation: str = "clean"
    expect_refusal: bool = False
    expect_review: bool = False
    truth: BenchTruth = Field(default_factory=BenchTruth)


class BenchManifest(BaseModel):
    """Unified corpus manifest for 3D and 2D CAD digitization benchmarks."""

    schema_version: int = 1
    generated_at: str
    entries: list[BenchEntry] = Field(default_factory=list)


def _is_forbidden_path(raw_path: str, repo_root: Path | None = None) -> str | None:
    """Return the matched forbidden prefix if ``raw_path`` points into private/tmp storage."""
    normalized = str(raw_path or "").replace("\\", "/").strip()
    if not normalized:
        return None
    low = normalized.lower()
    for prefix in FORBIDDEN_PATH_PREFIXES:
        p_low = prefix.lower().rstrip("/")
        if low == p_low or low.startswith(p_low + "/") or f"/{p_low}/" in low:
            return prefix
    if repo_root is not None:
        candidate = Path(normalized)
        if not candidate.is_absolute():
            candidate = repo_root / candidate
        try:
            resolved = str(candidate.resolve()).replace("\\", "/").lower()
            for prefix in FORBIDDEN_PATH_PREFIXES:
                p_low = prefix.lower().rstrip("/")
                if resolved.startswith(p_low + "/") or f"/{p_low}/" in resolved:
                    return prefix
        except OSError:
            pass
    return None


def validate_manifest_contract(
    manifest: BenchManifest,
    repo_root: Path,
    *,
    check_files_exist: bool = True,
) -> dict[str, Any]:
    """Validate corpus privacy, file presence, truth coverage, and holdout ratios."""
    seen_ids: set[str] = set()
    entries_3d: list[BenchEntry] = []
    entries_2d: list[BenchEntry] = []
    truth_3d_count = 0
    truth_2d_count = 0

    for entry in manifest.entries:
        if entry.id in seen_ids:
            raise ValueError(f"Duplicate benchmark entry id: {entry.id!r}")
        seen_ids.add(entry.id)

        paths_to_check: list[tuple[str, str | None]] = [
            ("path", entry.path),
            ("truth.step", entry.truth.step),
            ("truth.ir_dxf", entry.truth.ir_dxf),
            ("truth.ir_json", entry.truth.ir_json),
        ]
        for field_name, raw_p in paths_to_check:
            if not raw_p:
                continue
            forbidden = _is_forbidden_path(raw_p, repo_root if check_files_exist else None)
            if forbidden is not None:
                raise ValueError(
                    f"Entry {entry.id!r} field {field_name} references forbidden path {raw_p!r} ({forbidden})"
                )
            if check_files_exist:
                full = Path(raw_p) if Path(raw_p).is_absolute() else (repo_root / raw_p)
                if not full.is_file():
                    raise ValueError(
                        f"Entry {entry.id!r} field {field_name} file does not exist: {full}"
                    )

        if entry.truth.bbox_mm is not None:
            if len(entry.truth.bbox_mm) != 3 or any(
                not isinstance(v, (int, float)) or isinstance(v, bool) or float(v) <= 0
                for v in entry.truth.bbox_mm
            ):
                raise ValueError(
                    f"Entry {entry.id!r} has invalid truth.bbox_mm: {entry.truth.bbox_mm!r}"
                )

        if "3d" in entry.modes:
            entries_3d.append(entry)
            if entry.truth.step or entry.truth.bbox_mm:
                truth_3d_count += 1
        if "2d" in entry.modes:
            entries_2d.append(entry)
            if entry.truth.ir_json or entry.truth.ir_dxf:
                truth_2d_count += 1

    if len(entries_3d) < 40:
        raise ValueError(f"3D corpus must have >= 40 entries, got {len(entries_3d)}")
    if truth_3d_count < 15:
        raise ValueError(
            f"3D corpus must have >= 15 entries with STEP or bbox_mm truth, got {truth_3d_count}"
        )
    if len(entries_2d) < 15 or truth_2d_count < 15:
        raise ValueError(
            f"2D corpus must have >= 15 entries with IR/DXF truth, got {len(entries_2d)} (truth={truth_2d_count})"
        )

    holdout_3d_entries = [e for e in entries_3d if e.split == "holdout"]
    holdout_2d_entries = [e for e in entries_2d if e.split == "holdout"]
    holdout_3d = len(holdout_3d_entries)
    holdout_2d = len(holdout_2d_entries)
    if holdout_3d * 3 < len(entries_3d):
        raise ValueError(f"3D holdout split must be >= 1/3, got {holdout_3d}/{len(entries_3d)}")
    if holdout_2d * 3 < len(entries_2d):
        raise ValueError(f"2D holdout split must be >= 1/3, got {holdout_2d}/{len(entries_2d)}")

    def _is_synth(e: BenchEntry) -> bool:
        return str(e.source or "").startswith("synth-") or str(e.source or "") == "example-drawings"

    def _is_real_scan(e: BenchEntry) -> bool:
        return str(e.source or "") in ("test-drawings", "real-web")

    holdout_3d_real_bbox = sum(
        1 for e in holdout_3d_entries if _is_real_scan(e) and e.truth.bbox_mm
    )
    holdout_3d_real_step = sum(1 for e in holdout_3d_entries if _is_real_scan(e) and e.truth.step)
    holdout_3d_synth = sum(1 for e in holdout_3d_entries if _is_synth(e))
    holdout_2d_real_ir = sum(
        1 for e in holdout_2d_entries if _is_real_scan(e) and (e.truth.ir_json or e.truth.ir_dxf)
    )
    holdout_2d_synth = sum(1 for e in holdout_2d_entries if _is_synth(e))

    if check_files_exist:
        validate_r4_holdout_contract(manifest)

    return {
        "total_entries": len(manifest.entries),
        "count_3d": len(entries_3d),
        "dev_3d": len(entries_3d) - holdout_3d,
        "holdout_3d": holdout_3d,
        "holdout_3d_real_bbox": holdout_3d_real_bbox,
        "holdout_3d_real_step": holdout_3d_real_step,
        "holdout_3d_synth_share": round(holdout_3d_synth / holdout_3d, 4) if holdout_3d else 0.0,
        "truth_3d": truth_3d_count,
        "step_truth_3d": sum(1 for e in entries_3d if e.truth.step),
        "bbox_truth_3d": sum(1 for e in entries_3d if e.truth.bbox_mm),
        "count_2d": len(entries_2d),
        "dev_2d": len(entries_2d) - holdout_2d,
        "holdout_2d": holdout_2d,
        "holdout_2d_real_ir": holdout_2d_real_ir,
        "holdout_2d_synth_share": round(holdout_2d_synth / holdout_2d, 4) if holdout_2d else 0.0,
        "truth_2d": truth_2d_count,
    }


def validate_r4_holdout_contract(manifest: BenchManifest) -> dict[str, Any]:
    """Enforce R4.1 real-sheet holdout truth coverage and <= 50% synthetic cap."""

    def _is_synth(e: BenchEntry) -> bool:
        return str(e.source or "").startswith("synth-") or str(e.source or "") == "example-drawings"

    def _is_real(e: BenchEntry) -> bool:
        return str(e.source or "") in ("test-drawings", "real-web")

    h3 = [e for e in manifest.entries if "3d" in e.modes and e.split == "holdout"]
    h2 = [e for e in manifest.entries if "2d" in e.modes and e.split == "holdout"]
    if not h3 or not h2:
        raise ValueError("Holdout must contain both 3D and 2D entries")

    real_3d_bbox = sum(1 for e in h3 if _is_real(e) and e.truth.bbox_mm)
    real_3d_step = sum(1 for e in h3 if _is_real(e) and e.truth.step)
    synth_3d = sum(1 for e in h3 if _is_synth(e))
    real_2d_ir = sum(1 for e in h2 if _is_real(e) and e.truth.ir_json and e.truth.ir_dxf)
    synth_2d = sum(1 for e in h2 if _is_synth(e))

    if real_3d_bbox < 6:
        raise ValueError(
            f"R4.1 requires >= 6 real 3D holdout sheets with bbox_mm, got {real_3d_bbox}"
        )
    if real_3d_step < 3:
        raise ValueError(
            f"R4.1 requires >= 3 real 3D holdout sheets with STEP truth, got {real_3d_step}"
        )
    if synth_3d * 2 > len(h3):
        raise ValueError(f"R4.1 requires synthetic <= 50% of 3D holdout, got {synth_3d}/{len(h3)}")
    if real_2d_ir < 4:
        raise ValueError(
            f"R4.1 requires >= 4 real 2D holdout scans with IR+DXF truth, got {real_2d_ir}"
        )
    if synth_2d * 2 > len(h2):
        raise ValueError(f"R4.1 requires synthetic <= 50% of 2D holdout, got {synth_2d}/{len(h2)}")

    return {
        "holdout_3d": len(h3),
        "real_3d_bbox": real_3d_bbox,
        "real_3d_step": real_3d_step,
        "synth_3d_share": round(synth_3d / len(h3), 4),
        "holdout_2d": len(h2),
        "real_2d_ir": real_2d_ir,
        "synth_2d_share": round(synth_2d / len(h2), 4),
    }


def normalize_bounds_3(bounds: Any) -> list[float] | None:
    """Extract sorted 3-axis positive bounding dimensions in mm from dict or sequence."""
    vals: list[float] = []
    if isinstance(bounds, dict):
        raw = [bounds.get("x"), bounds.get("y"), bounds.get("z")]
    elif isinstance(bounds, (list, tuple)) and len(bounds) == 3:
        raw = list(bounds)
    else:
        return None
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        fv = float(v)
        if not math.isfinite(fv) or fv <= 0.0:
            return None
        vals.append(fv)
    return sorted(vals)


def score_bbox_match(
    pred_bounds: Any,
    truth_bbox_mm: list[float] | None,
    *,
    tol_rel: float = 0.01,
) -> dict[str, Any]:
    """Compare predicted 3D bounds against truth bbox along all 3 axes (rotation-invariant)."""
    truth_sorted = normalize_bounds_3(truth_bbox_mm)
    if truth_sorted is None:
        return {
            "has_truth": False,
            "match_1pct": None,
            "match_3pct": None,
            "max_rel_error": None,
            "axis_rel_errors": None,
        }
    pred_sorted = normalize_bounds_3(pred_bounds)
    if pred_sorted is None:
        return {
            "has_truth": True,
            "match_1pct": False,
            "match_3pct": False,
            "max_rel_error": 1.0,
            "axis_rel_errors": [1.0, 1.0, 1.0],
        }
    rel_errs = [round(abs(p - t) / max(abs(t), 1e-6), 6) for p, t in zip(pred_sorted, truth_sorted)]
    max_err = max(rel_errs)
    return {
        "has_truth": True,
        "match_1pct": max_err <= tol_rel,
        "match_3pct": max_err <= 0.03,
        "max_rel_error": round(max_err, 5),
        "axis_rel_errors": rel_errs,
    }


def _extract_label_texts(labels: list[Any] | None) -> list[str]:
    out: list[str] = []
    for item in labels or []:
        if isinstance(item, str):
            s = item.strip()
            if s:
                out.append(s)
        elif isinstance(item, dict):
            s = str(item.get("text") or item.get("label") or "").strip()
            if s:
                out.append(s)
    return out


def _collect_typed_kernel_measures(kernel_report: dict[str, Any]) -> dict[str, Any]:
    """Collect typed geometric measurements (cylinders, radii, threads, planar spans) from kernel."""
    cyl_diams: list[float] = []
    edge_diams: list[float] = []
    pcd_diams: list[float] = []
    planar_spans: dict[str, list[float]] = {"x": [], "y": [], "z": []}
    all_linear_spans: list[float] = []
    thread_diams: list[float] = []
    thread_specs: list[str] = []

    bounds = kernel_report.get("bounds_mm")
    if isinstance(bounds, dict):
        for axis in ("x", "y", "z"):
            v = bounds.get(axis)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                fv = float(v)
                planar_spans[axis].append(fv)
                all_linear_spans.append(fv)
    elif isinstance(bounds, (list, tuple)) and len(bounds) == 3:
        for axis, v in zip(("x", "y", "z"), bounds):
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                fv = float(v)
                planar_spans[axis].append(fv)
                all_linear_spans.append(fv)

    for body in kernel_report.get("bodies") or []:
        if not isinstance(body, dict):
            continue
        bb = body.get("bounds_mm") or {}
        for axis, lo_k, hi_k in (
            ("x", "x_min", "x_max"),
            ("y", "y_min", "y_max"),
            ("z", "z_min", "z_max"),
        ):
            lo, hi = bb.get(lo_k), bb.get(hi_k)
            if (
                isinstance(lo, (int, float))
                and not isinstance(lo, bool)
                and isinstance(hi, (int, float))
                and not isinstance(hi, bool)
            ):
                span = abs(float(hi) - float(lo))
                if span > 0.05:
                    planar_spans[axis].append(span)
                    all_linear_spans.append(span)

    axis_levels: dict[str, set[float]] = {"x": set(), "y": set(), "z": set()}
    cyl_pcd_groups: dict[tuple[str, float, float], int] = {}
    for face in kernel_report.get("faces") or []:
        if not isinstance(face, dict):
            continue
        cd = face.get("cylinder_diameter_mm")
        if isinstance(cd, (int, float)) and not isinstance(cd, bool) and cd > 0:
            cyl_diams.append(float(cd))
            ax_dict = face.get("axis") or face.get("normal")
            com = face.get("center_of_mass_mm")
            if isinstance(ax_dict, dict) and isinstance(com, dict):
                for ax_name, perp_a, perp_b in (
                    ("z", "x", "y"),
                    ("x", "y", "z"),
                    ("y", "x", "z"),
                ):
                    av = ax_dict.get(ax_name)
                    ca, cb = com.get(perp_a), com.get(perp_b)
                    if (
                        isinstance(av, (int, float))
                        and not isinstance(av, bool)
                        and abs(float(av)) > 0.99
                        and isinstance(ca, (int, float))
                        and not isinstance(ca, bool)
                        and isinstance(cb, (int, float))
                        and not isinstance(cb, bool)
                    ):
                        rad = math.hypot(float(ca), float(cb))
                        if rad > 0.5:
                            key = (ax_name, round(float(cd), 1), round(rad, 1))
                            cyl_pcd_groups[key] = cyl_pcd_groups.get(key, 0) + 1
                        break
        if face.get("surface") == "Plane":
            normal = face.get("normal")
            com = face.get("center_of_mass_mm")
            if isinstance(normal, dict) and isinstance(com, dict):
                for axis in ("x", "y", "z"):
                    nv, cv = normal.get(axis), com.get(axis)
                    if (
                        isinstance(nv, (int, float))
                        and not isinstance(nv, bool)
                        and abs(float(nv)) > 0.999
                        and isinstance(cv, (int, float))
                        and not isinstance(cv, bool)
                    ):
                        axis_levels[axis].add(round(round(float(cv) / 0.05) * 0.05, 4))

    for (_ax, _cd, rad), count in cyl_pcd_groups.items():
        if count >= 2:
            pcd_diams.append(round(2.0 * rad, 2))

    for axis in ("x", "y", "z"):
        levels = sorted(axis_levels[axis])
        if len(levels) < 2:
            continue
        for i in range(len(levels) - 1):
            span = levels[i + 1] - levels[i]
            if span > 0.05:
                planar_spans[axis].append(span)
                all_linear_spans.append(span)
        for i in range(1, len(levels)):
            span = levels[i] - levels[0]
            if span > 0.05:
                planar_spans[axis].append(span)
                all_linear_spans.append(span)
        for i in range(len(levels) - 1):
            span = levels[-1] - levels[i]
            if span > 0.05:
                planar_spans[axis].append(span)
                all_linear_spans.append(span)

    for edge in kernel_report.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        ed = edge.get("diameter_mm")
        if isinstance(ed, (int, float)) and not isinstance(ed, bool) and ed > 0:
            edge_diams.append(float(ed))
        if edge.get("curve") == "Line":
            el = edge.get("length_mm")
            if isinstance(el, (int, float)) and not isinstance(el, bool) and el > 0.05:
                all_linear_spans.append(float(el))

    for th in kernel_report.get("cosmetic_threads") or []:
        if not isinstance(th, dict):
            continue
        td = th.get("diameter_mm")
        if isinstance(td, (int, float)) and not isinstance(td, bool) and td > 0:
            thread_diams.append(float(td))
        spec = str(th.get("spec") or "").strip()
        if spec:
            thread_specs.append(spec.upper().replace(",", "."))

    return {
        "diameters": cyl_diams + edge_diams + pcd_diams,
        "radii": [0.5 * d for d in (cyl_diams + edge_diams)],
        "planar_spans": planar_spans,
        "linear_spans": all_linear_spans,
        "thread_diams": thread_diams,
        "thread_specs": thread_specs,
    }


def _close_any(target: float, candidates: list[float], tol: float) -> bool:
    return any(abs(c - target) <= tol for c in candidates)


def score_labels_value_found(
    truth_labels: list[Any] | None,
    read_labels: list[str],
    kernel_report: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate unified kcov and typed value-found-anywhere coverage in B-Rep (R1.2 rename).

    Note: this metric checks whether the numeric value of each label exists on SOME
    matching feature type anywhere in the B-Rep. True geometric-place verification
    (bound label -> 3D feature at view coordinates) is performed by
    ``verify_tools.run_verify_labels``.
    """
    truth_texts = _extract_label_texts(truth_labels)
    truth_anchored = bool(truth_texts)
    eval_items: list[tuple[str, str | None]] = []
    if truth_anchored:
        for item in truth_labels or []:
            if isinstance(item, str) and item.strip():
                eval_items.append((item.strip(), None))
            elif isinstance(item, dict):
                txt = str(item.get("text") or item.get("label") or "").strip()
                axis = str(item.get("axis") or "").strip().lower() or None
                if txt:
                    eval_items.append((txt, axis))
    else:
        eval_items = [(s.strip(), None) for s in (read_labels or []) if str(s or "").strip()]

    eval_texts = [t for t, _ax in eval_items]
    kcov = evaluate_unified_kernel_coverage(eval_texts, kernel_report or {})
    read_kcov = (
        evaluate_unified_kernel_coverage(list(read_labels or []), kernel_report or {})
        if truth_anchored
        else kcov
    )

    measures = _collect_typed_kernel_measures(kernel_report or {})
    matched: list[str] = []
    missing: list[str] = []
    seen_norm: set[str] = set()

    for raw_text, axis_hint in eval_items:
        parsed = parse_label(raw_text)
        if parsed.kind not in ("diameter", "radius", "thread", "linear", "thickness", "pcd"):
            continue
        if parsed.value is None or parsed.value <= 0:
            continue
        dedup_key = f"{parsed.kind}:{round(parsed.value, 2)}:{axis_hint or ''}"
        if dedup_key in seen_norm:
            continue
        seen_norm.add(dedup_key)

        val = float(parsed.value)
        ok = False
        if parsed.kind in ("diameter", "pcd"):
            tol = max(0.25, 0.015 * val)
            ok = _close_any(val, measures["diameters"], tol)
        elif parsed.kind == "radius":
            tol = max(0.25, 0.025 * val)
            ok = _close_any(val, measures["radii"], tol)
        elif parsed.kind == "thread":
            tol = max(0.35, 0.02 * val)
            tap_drill = val - float(parsed.pitch) if parsed.pitch else (val * 0.85)
            ok = (
                _close_any(val, measures["thread_diams"], tol)
                or _close_any(val, measures["diameters"], tol)
                or _close_any(tap_drill, measures["diameters"], 0.6)
            )
        else:
            tol = max(0.35, 0.02 * val)
            if axis_hint in ("x", "y", "z"):
                ok = _close_any(val, measures["planar_spans"][axis_hint], tol)
            else:
                ok = _close_any(val, measures["linear_spans"], tol)

        if ok:
            matched.append(raw_text)
        else:
            missing.append(raw_text)

    total = len(matched) + len(missing)
    return {
        "share": round(len(matched) / total, 4) if total else None,
        "matched": matched,
        "missing": missing,
        "measurable_count": total,
        "truth_anchored": truth_anchored,
        "kcov_share": kcov.get("share"),
        "read_kcov_share": read_kcov.get("share"),
        "metric_kind": "value_found_anywhere",
    }


# Backward-compatible alias (R1.2): use ``score_labels_value_found`` in new code.
score_labels_at_place = score_labels_value_found


def score_honest_outcome(
    *,
    entry: BenchEntry,
    built: bool,
    refused: bool,
    degraded: bool,
    reason: str = "",
    sheet_kind: str = "",
    review_reasons: list[str] | None = None,
) -> dict[str, Any]:
    """Check whether refusal / review / build matches the sheet's ground-truth expectation."""
    reviews = list(review_reasons or [])
    if entry.expect_refusal:
        ok = bool(refused and not built)
        return {
            "expected": "refusal",
            "ok": ok,
            "detail": reason or sheet_kind or ("built_unexpectedly" if built else "not_refused"),
        }
    if entry.expect_review:
        ok = bool(refused or degraded or bool(reviews))
        return {
            "expected": "refusal_or_review",
            "ok": ok,
            "detail": reason or ("; ".join(reviews[:2]) if reviews else "unflagged_build"),
        }
    return {
        "expected": "build",
        "ok": bool(built and not refused),
        "detail": "ok" if built else (reason or "not_built"),
    }


_DIAM_RE = re.compile(r"(?:[ØøΦφ⌀]|Ф)(?=\s*\d)")
_MULT_RE = re.compile(r"(?<=\d)\s*[×хХxX]\s*(?=\d)")
_COMMA_DEC_RE = re.compile(r"(?<=\d),(?=\d)")
_WS_RE = re.compile(r"\s+")


def normalize_cad_label_text(text: str) -> str:
    """Normalize sheet label text for exact 2D text comparison (preserving all numbers/fits)."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _DIAM_RE.sub("Ø", s)
    s = _MULT_RE.sub("x", s)
    s = _COMMA_DEC_RE.sub(".", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def extract_ir_texts(ir: CadIR) -> list[str]:
    """Extract all non-empty normalized text strings from TextEntity and DimensionEntity."""
    out: list[str] = []
    for entity in ir.entities:
        if getattr(entity, "construction", False):
            continue
        if isinstance(entity, (TextEntity, DimensionEntity)):
            norm = normalize_cad_label_text(entity.text)
            if norm:
                out.append(norm)
    return out


def _sample_geom_entity_points(entity: Entity, n_samples: int = 9) -> list[tuple[float, float]]:
    """Sample representative points along a 2D geometric entity."""
    if isinstance(entity, Segment):
        return [
            (
                entity.p1.x + (entity.p2.x - entity.p1.x) * (i / max(1, n_samples - 1)),
                entity.p1.y + (entity.p2.y - entity.p1.y) * (i / max(1, n_samples - 1)),
            )
            for i in range(n_samples)
        ]
    if isinstance(entity, Circle):
        return [
            (
                entity.center.x + entity.radius * math.cos(2.0 * math.pi * i / n_samples),
                entity.center.y + entity.radius * math.sin(2.0 * math.pi * i / n_samples),
            )
            for i in range(n_samples)
        ]
    if isinstance(entity, Arc):
        span = entity.end_angle - entity.start_angle
        if span <= 0:
            span += 360.0
        return [
            (
                entity.center.x
                + entity.radius
                * math.cos(math.radians(entity.start_angle + span * i / max(1, n_samples - 1))),
                entity.center.y
                + entity.radius
                * math.sin(math.radians(entity.start_angle + span * i / max(1, n_samples - 1))),
            )
            for i in range(n_samples)
        ]
    if isinstance(entity, Polyline):
        pts = [(p.x, p.y) for p in entity.points]
        if entity.closed and len(pts) >= 2:
            pts.append(pts[0])
        if len(pts) <= n_samples:
            return pts
        step = max(1, len(pts) // n_samples)
        return pts[::step][:n_samples]
    return []


def _point_to_segment_dist(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    dx, dy = x2 - x1, y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len_sq))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _point_to_entity_dist(px: float, py: float, entity: Entity) -> float:
    if isinstance(entity, Segment):
        return _point_to_segment_dist(px, py, entity.p1.x, entity.p1.y, entity.p2.x, entity.p2.y)
    if isinstance(entity, Circle):
        return abs(math.hypot(px - entity.center.x, py - entity.center.y) - entity.radius)
    if isinstance(entity, Arc):
        # Fast radial distance bounded by endpoints
        ang = math.degrees(math.atan2(py - entity.center.y, px - entity.center.x)) % 360.0
        sa = entity.start_angle % 360.0
        ea = entity.end_angle % 360.0
        in_arc = (sa <= ang <= ea) if sa <= ea else (ang >= sa or ang <= ea)
        if in_arc:
            return abs(math.hypot(px - entity.center.x, py - entity.center.y) - entity.radius)
        p_s = (
            entity.center.x + entity.radius * math.cos(math.radians(entity.start_angle)),
            entity.center.y + entity.radius * math.sin(math.radians(entity.start_angle)),
        )
        p_e = (
            entity.center.x + entity.radius * math.cos(math.radians(entity.end_angle)),
            entity.center.y + entity.radius * math.sin(math.radians(entity.end_angle)),
        )
        return min(math.hypot(px - p_s[0], py - p_s[1]), math.hypot(px - p_e[0], py - p_e[1]))
    if isinstance(entity, Polyline):
        pts = list(entity.points)
        if entity.closed and len(pts) >= 2:
            pts.append(pts[0])
        if len(pts) < 2:
            return 1e9
        return min(_point_to_segment_dist(px, py, a.x, a.y, b.x, b.y) for a, b in zip(pts, pts[1:]))
    return 1e9


def _entity_bbox_tuple(entity: Entity) -> tuple[float, float, float, float] | None:
    if isinstance(entity, Segment):
        return (
            min(entity.p1.x, entity.p2.x),
            min(entity.p1.y, entity.p2.y),
            max(entity.p1.x, entity.p2.x),
            max(entity.p1.y, entity.p2.y),
        )
    if isinstance(entity, (Circle, Arc)):
        return (
            entity.center.x - entity.radius,
            entity.center.y - entity.radius,
            entity.center.x + entity.radius,
            entity.center.y + entity.radius,
        )
    if isinstance(entity, Polyline) and entity.points:
        xs = [p.x for p in entity.points]
        ys = [p.y for p in entity.points]
        return (min(xs), min(ys), max(xs), max(ys))
    return None


def score_2d_ir_against_truth(
    pred_ir: CadIR,
    truth_ir: CadIR,
    *,
    line_tol_px: float = 4.0,
    bind_tol_px: float = 16.0,
) -> dict[str, Any]:
    """Compute Section 5 2D metrics against a ground-truth CadIR."""
    # 1. Exact text recall/precision (multiset intersection on normalized labels)
    truth_texts = extract_ir_texts(truth_ir)
    pred_texts = extract_ir_texts(pred_ir)
    truth_c = Counter(truth_texts)
    pred_c = Counter(pred_texts)
    matched_texts = sum((truth_c & pred_c).values())
    label_recall = round(matched_texts / len(truth_texts), 4) if truth_texts else None
    label_precision = (
        round(matched_texts / len(pred_texts), 4) if pred_texts else (0.0 if truth_texts else None)
    )

    # 2. Dimension binding and geometric agreement
    mm_per_px = (
        float(pred_ir.scale)
        if pred_ir.scale and pred_ir.scale > 0
        else (float(truth_ir.scale) if truth_ir.scale and truth_ir.scale > 0 else 0.25)
    )
    geom_pred = [
        e
        for e in pred_ir.entities
        if not getattr(e, "construction", False) and isinstance(e, (Segment, Arc, Circle, Polyline))
    ]
    contour_pred = [
        e for e in geom_pred if e.line_class in ("contour", "hidden", "thin")
    ] or geom_pred
    contour_boxes = [(e, _entity_bbox_tuple(e)) for e in contour_pred]

    def _near_contour(px: float, py: float) -> bool:
        for ent, box in contour_boxes:
            if box is None:
                continue
            if (
                px < box[0] - bind_tol_px
                or px > box[2] + bind_tol_px
                or py < box[1] - bind_tol_px
                or py > box[3] + bind_tol_px
            ):
                continue
            if _point_to_entity_dist(px, py, ent) <= bind_tol_px:
                return True
        return False

    pred_dims = [
        e
        for e in pred_ir.entities
        if not getattr(e, "construction", False) and isinstance(e, DimensionEntity)
    ]
    truth_dims = [
        e
        for e in truth_ir.entities
        if not getattr(e, "construction", False) and isinstance(e, DimensionEntity)
    ]

    consistent_pred_vals: list[float] = []
    consistent_pred_count = 0
    for dim in pred_dims:
        val_mm = dim.value_mm
        if val_mm is None and dim.text:
            parsed = parse_label(dim.text)
            if parsed.value is not None and parsed.value > 0:
                val_mm = float(parsed.value)
        if val_mm is None or val_mm <= 0:
            continue
        span_mm = math.hypot(dim.p2.x - dim.p1.x, dim.p2.y - dim.p1.y) * mm_per_px
        tol_mm = max(0.8, 0.03 * val_mm)
        geom_ok = abs(span_mm - val_mm) <= tol_mm
        if not geom_ok and dim.kind == "radial":
            geom_ok = abs(span_mm - val_mm) <= tol_mm or abs(2.0 * span_mm - val_mm) <= tol_mm
        bound_ok = _near_contour(dim.p1.x, dim.p1.y) and _near_contour(dim.p2.x, dim.p2.y)
        if geom_ok and bound_ok:
            consistent_pred_count += 1
            consistent_pred_vals.append(float(val_mm))

    pred_consistent_share: float | None
    if pred_dims:
        pred_consistent_share = round(consistent_pred_count / len(pred_dims), 4)
    elif truth_dims:
        pred_consistent_share = 0.0
    else:
        pred_consistent_share = None

    truth_dim_recovered_share: float | None = None
    if truth_dims:
        truth_vals: list[float] = []
        for td in truth_dims:
            v = td.value_mm
            if v is None and td.text:
                p = parse_label(td.text)
                if p.value is not None and p.value > 0:
                    v = float(p.value)
            if v is not None and v > 0:
                truth_vals.append(float(v))
        if truth_vals:
            remaining = list(consistent_pred_vals)
            matched_dims = 0
            for tv in truth_vals:
                tol_mm = max(0.8, 0.03 * tv)
                hit_idx = next(
                    (idx for idx, pv in enumerate(remaining) if abs(pv - tv) <= tol_mm),
                    None,
                )
                if hit_idx is not None:
                    matched_dims += 1
                    remaining.pop(hit_idx)
            truth_dim_recovered_share = round(matched_dims / len(truth_vals), 4)

    dim_agreement = (
        truth_dim_recovered_share
        if truth_dim_recovered_share is not None
        else pred_consistent_share
    )

    # 3. Line class accuracy (ГОСТ 2.303) on truth geometric entities
    truth_geom = [
        e
        for e in truth_ir.entities
        if not getattr(e, "construction", False) and isinstance(e, (Segment, Arc, Circle, Polyline))
    ]
    pred_boxes = [(e, _entity_bbox_tuple(e)) for e in geom_pred]
    accurate = 0
    matched_geom = 0
    per_class_total: dict[str, int] = {}
    per_class_ok: dict[str, int] = {}

    for t_ent in truth_geom:
        cls = t_ent.line_class
        per_class_total[cls] = per_class_total.get(cls, 0) + 1
        pts = _sample_geom_entity_points(t_ent, n_samples=7)
        t_box = _entity_bbox_tuple(t_ent)
        if not pts or t_box is None:
            continue
        best_dist = 1e9
        best_cls: str | None = None
        for p_ent, p_box in pred_boxes:
            if p_box is None:
                continue
            if (
                p_box[2] < t_box[0] - line_tol_px
                or p_box[0] > t_box[2] + line_tol_px
                or p_box[3] < t_box[1] - line_tol_px
                or p_box[1] > t_box[3] + line_tol_px
            ):
                continue
            dists = sorted(_point_to_entity_dist(px, py, p_ent) for px, py in pts)
            med = dists[len(dists) // 2]
            if med < best_dist:
                best_dist = med
                best_cls = p_ent.line_class
        if best_dist <= line_tol_px:
            matched_geom += 1
            if best_cls == cls:
                accurate += 1
                per_class_ok[cls] = per_class_ok.get(cls, 0) + 1

    line_class_acc = round(accurate / len(truth_geom), 4) if truth_geom else None
    per_class_acc = {
        cls: round(per_class_ok.get(cls, 0) / cnt, 4) for cls, cnt in per_class_total.items() if cnt
    }

    return {
        "label_recall_exact": label_recall,
        "label_precision_exact": label_precision,
        "truth_texts_count": len(truth_texts),
        "pred_texts_count": len(pred_texts),
        "matched_texts_count": matched_texts,
        "dimension_agreement_share": dim_agreement,
        "pred_dim_consistent_share": pred_consistent_share,
        "truth_dim_recovered_share": truth_dim_recovered_share,
        "pred_dims_count": len(pred_dims),
        "truth_dims_count": len(truth_dims),
        "line_class_accuracy": line_class_acc,
        "truth_geom_count": len(truth_geom),
        "matched_geom_count": matched_geom,
        "per_line_class_accuracy": per_class_acc,
    }


def _mean(vals: list[float], digits: int = 4) -> float | None:
    if not vals:
        return None
    return round(sum(vals) / len(vals), digits)


def aggregate_bench_records(
    records: list[dict[str, Any]],
    *,
    mode: BenchMode,
) -> dict[str, Any]:
    """Aggregate per-sheet benchmark records into summary metrics (Section 5)."""
    elapsed_vals = [
        float(r["elapsed_s"]) for r in records if isinstance(r.get("elapsed_s"), (int, float))
    ]
    if mode == "3d":
        details = [r for r in records if r.get("kind") == "detail" and not r.get("expect_refusal")]
        refusal_cases = [r for r in records if r.get("expect_refusal") or r.get("expect_review")]
        built_count = sum(1 for r in details if r.get("built"))
        step_recs = [r for r in details if r.get("has_step_truth")]
        ious_all = [
            float(r["step_iou"])
            if r.get("built") and isinstance(r.get("step_iou"), (int, float))
            else 0.0
            for r in step_recs
        ]
        ious_built = [
            float(r["step_iou"])
            for r in step_recs
            if r.get("built") and isinstance(r.get("step_iou"), (int, float))
        ]
        confirmed_step_recs = [r for r in step_recs if is_step_truth_confirmed(r)]
        unconfirmed_step_truth_count = len(step_recs) - len(confirmed_step_recs)
        ious_confirmed = [
            float(r["step_iou"])
            if r.get("built") and isinstance(r.get("step_iou"), (int, float))
            else 0.0
            for r in confirmed_step_recs
        ]
        bbox_recs = [r for r in details if (r.get("bbox_match") or {}).get("has_truth")]
        bbox_ok = sum(1 for r in bbox_recs if (r.get("bbox_match") or {}).get("match_1pct"))
        lap_vals = [
            float((r.get("labels_at_place") or {}).get("share"))
            for r in details
            if isinstance((r.get("labels_at_place") or {}).get("share"), (int, float))
        ]
        kcov_vals = [
            float((r.get("labels_at_place") or {}).get("kcov_share"))
            for r in details
            if isinstance((r.get("labels_at_place") or {}).get("kcov_share"), (int, float))
        ]
        reproj_vals = [
            float((r.get("reprojection") or {}).get("f1"))
            for r in details
            if isinstance((r.get("reprojection") or {}).get("f1"), (int, float))
        ]
        honest_ok = sum(1 for r in refusal_cases if (r.get("honest_outcome") or {}).get("ok"))
        turns_vals = [
            float(r["turns"]) for r in records if isinstance(r.get("turns"), (int, float))
        ]
        turns_sorted = sorted(turns_vals)
        median_turns: float | None = None
        if turns_sorted:
            mid = len(turns_sorted) // 2
            median_turns = round(
                turns_sorted[mid]
                if len(turns_sorted) % 2 == 1
                else 0.5 * (turns_sorted[mid - 1] + turns_sorted[mid]),
                2,
            )
        max_turns = int(max(turns_sorted)) if turns_sorted else None
        product_verified_count = sum(
            1 for r in details if r.get("build_status") == "built_verified"
        )
        r1_verified_count = sum(
            1 for r in details if r.get("r1_independent_status") == "built_verified"
        )
        false_product_verified_count = sum(
            1
            for r in records
            if r.get("build_status") == "built_verified"
            and (
                bool(r.get("expect_refusal"))
                or (isinstance(r.get("step_iou"), (int, float)) and float(r["step_iou"]) < 0.85)
            )
        )
        total_tokens = sum(
            int(r.get("total_tokens") or 0)
            for r in records
            if isinstance(r.get("total_tokens"), (int, float))
        )
        return {
            "total_sheets": len(records),
            "detail_count": len(details),
            "built_count": built_count,
            "built_rate": round(built_count / len(details), 4) if details else None,
            "product_verified_count": product_verified_count,
            "r1_verified_count": r1_verified_count,
            "false_product_verified_count": false_product_verified_count,
            "step_truth_count": len(step_recs),
            "unconfirmed_step_truth_count": unconfirmed_step_truth_count,
            "mean_step_iou_all": _mean(ious_all, 4),
            "mean_step_iou_built": _mean(ious_built, 4),
            "mean_step_iou_confirmed_only": _mean(ious_confirmed, 4),
            "bbox_truth_count": len(bbox_recs),
            "bbox_match_1pct_count": bbox_ok,
            "bbox_match_1pct_rate": round(bbox_ok / len(bbox_recs), 4) if bbox_recs else None,
            "mean_labels_at_place": _mean(lap_vals, 4),
            "mean_kcov": _mean(kcov_vals, 4),
            "mean_reproject_f1": _mean(reproj_vals, 4),
            "honest_refusal_count": honest_ok,
            "honest_refusal_total": len(refusal_cases),
            "honest_refusal_rate": round(honest_ok / len(refusal_cases), 4)
            if refusal_cases
            else None,
            "mean_turns": _mean(turns_vals, 2),
            "median_turns": median_turns,
            "max_turns": max_turns,
            "total_tokens": total_tokens,
            "mean_elapsed_s": _mean(elapsed_vals, 1),
            "total_elapsed_s": round(sum(elapsed_vals), 1),
        }

    ok_count = sum(1 for r in records if r.get("ok"))
    lbl_vals = [
        float((r.get("metrics_2d") or {}).get("label_recall_exact"))
        for r in records
        if isinstance((r.get("metrics_2d") or {}).get("label_recall_exact"), (int, float))
    ]
    dim_vals = [
        float((r.get("metrics_2d") or {}).get("dimension_agreement_share"))
        for r in records
        if isinstance((r.get("metrics_2d") or {}).get("dimension_agreement_share"), (int, float))
    ]
    lc_vals = [
        float((r.get("metrics_2d") or {}).get("line_class_accuracy"))
        for r in records
        if isinstance((r.get("metrics_2d") or {}).get("line_class_accuracy"), (int, float))
    ]
    auto_lc_recs = [
        r
        for r in records
        if isinstance((r.get("metrics_2d") or {}).get("line_class_accuracy"), (int, float))
        and is_line_class_auto_truth(r)
    ]
    confirmed_lc_vals = [
        float((r.get("metrics_2d") or {}).get("line_class_accuracy"))
        for r in records
        if isinstance((r.get("metrics_2d") or {}).get("line_class_accuracy"), (int, float))
        and not is_line_class_auto_truth(r)
    ]
    r4_vals = [
        float(r["recall_4px"]) for r in records if isinstance(r.get("recall_4px"), (int, float))
    ]
    p4_vals = [
        float(r["precision_4px"])
        for r in records
        if isinstance(r.get("precision_4px"), (int, float))
    ]
    dxf_ok = sum(1 for r in records if r.get("dxf_roundtrip_ok"))
    prod_ver_2d = sum(1 for r in records if r.get("build_status") == "built_verified")
    r1_ver_2d = sum(1 for r in records if r.get("r1_independent_status") == "built_verified")
    return {
        "sheet_count": len(records),
        "ok_count": ok_count,
        "ok_rate": round(ok_count / len(records), 4) if records else None,
        "product_verified_count": prod_ver_2d,
        "r1_verified_count": r1_ver_2d,
        "mean_label_recall_exact": _mean(lbl_vals, 4),
        "mean_dimension_agreement_share": _mean(dim_vals, 4),
        "mean_line_class_accuracy": _mean(lc_vals, 4),
        "auto_line_class_truth_count": len(auto_lc_recs),
        "mean_line_class_accuracy_confirmed": _mean(confirmed_lc_vals, 4),
        "mean_recall_4px": _mean(r4_vals, 4),
        "mean_precision_4px": _mean(p4_vals, 4),
        "dxf_roundtrip_rate": round(dxf_ok / len(records), 4) if records else None,
        "mean_elapsed_s": _mean(elapsed_vals, 1),
        "total_elapsed_s": round(sum(elapsed_vals), 1),
    }


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.1%}"
    return "-"


def _fmt_num(val: Any, digits: int = 3) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "-"


def _fmt_bool(val: Any) -> str:
    if val is True:
        return "yes"
    if val is False:
        return "NO"
    return "-"


def render_summary_markdown(
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    *,
    tag: str,
    method: str,
    split: str,
    mode: BenchMode,
) -> str:
    """Render a readable Markdown summary for a single benchmark tag."""
    lines = [
        f"# CAD Digitization Benchmark — `{tag}`",
        "",
        f"- **Method:** `{method}` · **Mode:** `{mode}` · **Split:** `{split}` · **Sheets:** `{len(records)}`",
        "",
    ]
    if mode == "3d":
        lines.extend(
            [
                "## Aggregate Metrics (3D)",
                "",
                "| built | prod verified (`build_status`) | offline verified (`r1_independent_status`) | false prod verified | IoU (all / built) | bbox ±1% | labels@place | kcov | reproj F1 | median/max turns | honest refusal/review | mean time |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                (
                    f"| {summary.get('built_count')}/{summary.get('detail_count')} ({_fmt_pct(summary.get('built_rate'))}) "
                    f"| {summary.get('product_verified_count', 0)}/{summary.get('detail_count')} "
                    f"| {summary.get('r1_verified_count', 0)}/{summary.get('detail_count')} "
                    f"| {summary.get('false_product_verified_count', 0)} "
                    f"| {_fmt_num(summary.get('mean_step_iou_all'), 4)} / {_fmt_num(summary.get('mean_step_iou_built'), 4)} "
                    f"| {summary.get('bbox_match_1pct_count')}/{summary.get('bbox_truth_count')} ({_fmt_pct(summary.get('bbox_match_1pct_rate'))}) "
                    f"| {_fmt_pct(summary.get('mean_labels_at_place'))} "
                    f"| {_fmt_pct(summary.get('mean_kcov'))} "
                    f"| {_fmt_pct(summary.get('mean_reproject_f1'))} "
                    f"| {_fmt_num(summary.get('median_turns'), 1)} / {summary.get('max_turns') or '-'} "
                    f"| {summary.get('honest_refusal_count')}/{summary.get('honest_refusal_total')} "
                    f"| {_fmt_num(summary.get('mean_elapsed_s'), 1)} s |"
                ),
            ]
        )
        unconf_cnt = int(summary.get("unconfirmed_step_truth_count") or 0)
        if unconf_cnt > 0:
            lines.append("")
            lines.append(
                f"> Примечание (R6.3.2): {unconf_cnt} из {summary.get('step_truth_count')} STEP-эталонов — "
                f"реальные листы со статусом **эталон не подтверждён** (карточки сверки: "
                f"`docs/audit-2026-12/14-r6-3-real-step-truth-cards.md`); "
                f"IoU только по подтверждённым синтетическим эталонам: "
                f"**{_fmt_num(summary.get('mean_step_iou_confirmed_only'), 4)}**."
            )
        lines.extend(
            [
                "",
                "## Per-Sheet Results",
                "",
                "| id | class | kind | built | turns | builds | zooms | IoU | bbox ±1% | labels@place | reproj F1 | prod (`build_status`) | offline (`r1_independent_status`) | honest | time (s) |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for r in records:
            bm = r.get("bbox_match") or {}
            lap = r.get("labels_at_place") or {}
            rp = r.get("reprojection") or {}
            ho = r.get("honest_outcome") or {}
            built_s = "refused" if r.get("refused") else _fmt_bool(r.get("built"))
            tr = r.get("agent_trace") or []
            b_cnt = (
                r.get("builds_count")
                if isinstance(r.get("builds_count"), int)
                else sum(
                    1
                    for t in tr
                    if isinstance(t, dict)
                    and t.get("tool") in ("build.exec", "build.run", "build.boolean", "build.patch")
                    and t.get("ok") is True
                )
            )
            z_cnt = (
                r.get("zooms_count")
                if isinstance(r.get("zooms_count"), int)
                else sum(1 for t in tr if isinstance(t, dict) and t.get("tool") == "sheet.zoom")
            )
            prod_st = str(r.get("build_status") or "-")
            off_st = str(r.get("r1_independent_status") or "-")
            iou_s = _fmt_num(r.get("step_iou"), 4)
            if isinstance(r.get("step_iou"), (int, float)) and not is_step_truth_confirmed(r):
                iou_s = f"{iou_s} (эталон не подтверждён)"
            lines.append(
                f"| `{r.get('id')}` | {r.get('class_hint')} | {r.get('kind')} | {built_s} "
                f"| {r.get('turns') if r.get('turns') is not None else '-'} | {b_cnt} | {z_cnt} "
                f"| {iou_s} | {_fmt_bool(bm.get('match_1pct'))} "
                f"| {_fmt_pct(lap.get('share'))} | {_fmt_pct(rp.get('f1'))} "
                f"| `{prod_st}` | `{off_st}` | {_fmt_bool(ho.get('ok'))} "
                f"| {_fmt_num(r.get('elapsed_s'), 1)} |"
            )
    else:
        auto_lc_cnt = int(summary.get("auto_line_class_truth_count") or 0)
        lc_agg_s = _fmt_pct(summary.get("mean_line_class_accuracy"))
        if auto_lc_cnt > 0 and lc_agg_s != "-":
            lc_agg_s = f"{lc_agg_s} (вкл. против автоматической разметки)"
        lines.extend(
            [
                "## Aggregate Metrics (2D)",
                "",
                "| ok | prod verified (`build_status`) | offline verified (`r1_independent_status`) | labels exact | dim agree | line class | recall@4px | prec@4px | DXF ok | mean time |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                (
                    f"| {summary.get('ok_count')}/{summary.get('sheet_count')} "
                    f"| {summary.get('product_verified_count', 0)}/{summary.get('sheet_count')} "
                    f"| {summary.get('r1_verified_count', 0)}/{summary.get('sheet_count')} "
                    f"| {_fmt_pct(summary.get('mean_label_recall_exact'))} "
                    f"| {_fmt_pct(summary.get('mean_dimension_agreement_share'))} "
                    f"| {lc_agg_s} "
                    f"| {_fmt_pct(summary.get('mean_recall_4px'))} "
                    f"| {_fmt_pct(summary.get('mean_precision_4px'))} "
                    f"| {_fmt_pct(summary.get('dxf_roundtrip_rate'))} "
                    f"| {_fmt_num(summary.get('mean_elapsed_s'), 1)} s |"
                ),
            ]
        )
        if auto_lc_cnt > 0:
            lines.append("")
            lines.append(
                f"> Примечание (R6.3.3): на {auto_lc_cnt} реальных 2D-листах метрика `line_class` измеряется "
                f"**против автоматической разметки** OpenCV-эталона (не ручной истины); "
                f"`line_class` только по синтетическим 2D-эталонам: "
                f"**{_fmt_pct(summary.get('mean_line_class_accuracy_confirmed'))}**."
            )
        lines.extend(
            [
                "",
                "## Per-Sheet Results",
                "",
                "| id | class | ok | labels exact | dim agree | line class | recall@4px | prec@4px | DXF | prod (`build_status`) | offline (`r1_independent_status`) | time (s) |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for r in records:
            m2 = r.get("metrics_2d") or {}
            prod_st = str(r.get("build_status") or "-")
            off_st = str(r.get("r1_independent_status") or "-")
            lc_val = m2.get("line_class_accuracy")
            lc_s = _fmt_pct(lc_val)
            if isinstance(lc_val, (int, float)) and is_line_class_auto_truth(r):
                lc_s = f"{lc_s} (против автоматической разметки)"
            lines.append(
                f"| `{r.get('id')}` | {r.get('class_hint')} | {_fmt_bool(r.get('ok'))} "
                f"| {_fmt_pct(m2.get('label_recall_exact'))} "
                f"| {_fmt_pct(m2.get('dimension_agreement_share'))} "
                f"| {lc_s} "
                f"| {_fmt_pct(r.get('recall_4px'))} | {_fmt_pct(r.get('precision_4px'))} "
                f"| {_fmt_bool(r.get('dxf_roundtrip_ok'))} | `{prod_st}` | `{off_st}` "
                f"| {_fmt_num(r.get('elapsed_s'), 1)} |"
            )
    return "\n".join(lines) + "\n"


def render_diff_markdown(
    curr_records: list[dict[str, Any]],
    base_records: list[dict[str, Any]],
    *,
    curr_tag: str,
    base_tag: str,
    mode: BenchMode,
) -> str:
    """Render per-file comparison Markdown between current run and baseline."""
    base_by_id = {str(r.get("id")): r for r in base_records}
    curr_by_id = {str(r.get("id")): r for r in curr_records}
    all_ids = list(dict.fromkeys([*base_by_id.keys(), *curr_by_id.keys()]))

    regressions: list[str] = []
    rows: list[str] = []

    if mode == "3d":
        header = (
            "| id | split | class | built (base→curr) | turns (base→curr) | IoU (base→curr) | bbox±1% (base→curr) "
            "| labels@place (base→curr) | reproj (base→curr) | prod `build_status` (base→curr) "
            "| offline `r1_independent` (base→curr) | time (s) | status |"
        )
        sep = "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
        for sid in all_ids:
            b = base_by_id.get(sid) or {}
            c = curr_by_id.get(sid) or {}
            b_built = bool(b.get("built"))
            c_built = bool(c.get("built"))
            b_iou = b.get("step_iou")
            c_iou = c.get("step_iou")
            b_bbox = (b.get("bbox_match") or {}).get("match_1pct")
            c_bbox = (c.get("bbox_match") or {}).get("match_1pct")
            b_lap = (b.get("labels_at_place") or {}).get("share")
            c_lap = (c.get("labels_at_place") or {}).get("share")
            b_rp = (b.get("reprojection") or {}).get("f1")
            c_rp = (c.get("reprojection") or {}).get("f1")

            regressed = False
            improved = False
            if b and c:
                is_refusal_case = bool(
                    c.get("expect_refusal")
                    or b.get("expect_refusal")
                    or c.get("expect_review")
                    or b.get("expect_review")
                )
                if is_refusal_case:
                    b_hon = (b.get("honest_outcome") or {}).get("ok")
                    c_hon = (c.get("honest_outcome") or {}).get("ok")
                    if b_hon is True and c_hon is False:
                        regressed = True
                    elif b_hon is False and c_hon is True:
                        improved = True
                else:
                    if b_built and not c_built:
                        regressed = True
                    elif not b_built and c_built:
                        improved = True
                    if isinstance(b_iou, (int, float)) and isinstance(c_iou, (int, float)):
                        if c_iou < b_iou - 0.02:
                            regressed = True
                        elif c_iou > b_iou + 0.02:
                            improved = True
                    if b_bbox is True and c_bbox is False:
                        regressed = True
                    elif b_bbox is False and c_bbox is True:
                        improved = True
                    near_exact_iou = isinstance(c_iou, (int, float)) and float(c_iou) >= 0.995
                    if (
                        not near_exact_iou
                        and isinstance(b_lap, (int, float))
                        and isinstance(c_lap, (int, float))
                    ):
                        if c_lap < b_lap - 0.05:
                            regressed = True
                        elif c_lap > b_lap + 0.05:
                            improved = True

            status = "REGRESSED" if regressed else ("IMPROVED" if improved else "SAME")
            if regressed:
                regressions.append(sid)
            iou_cell = f"{_fmt_num(b_iou, 3)} → {_fmt_num(c_iou, 3)}"
            if (
                isinstance(b_iou, (int, float)) or isinstance(c_iou, (int, float))
            ) and not is_step_truth_confirmed(c or b):
                iou_cell = f"{iou_cell} (эталон не подтверждён)"
            rows.append(
                f"| `{sid}` | {c.get('split') or b.get('split') or '-'} "
                f"| {c.get('class_hint') or b.get('class_hint') or '-'} "
                f"| {_fmt_bool(b.get('built'))} → {_fmt_bool(c.get('built'))} "
                f"| {b.get('turns') if b.get('turns') is not None else '-'} → {c.get('turns') if c.get('turns') is not None else '-'} "
                f"| {iou_cell} "
                f"| {_fmt_bool(b_bbox)} → {_fmt_bool(c_bbox)} "
                f"| {_fmt_pct(b_lap)} → {_fmt_pct(c_lap)} "
                f"| {_fmt_pct(b_rp)} → {_fmt_pct(c_rp)} "
                f"| `{b.get('build_status') or '-'}` → `{c.get('build_status') or '-'}` "
                f"| `{b.get('r1_independent_status') or '-'}` → `{c.get('r1_independent_status') or '-'}` "
                f"| {_fmt_num(b.get('elapsed_s'), 1)} → {_fmt_num(c.get('elapsed_s'), 1)} "
                f"| **{status}** |"
            )
    else:
        header = (
            "| id | split | class | labels exact (base→curr) | dim agree (base→curr) "
            "| line class (base→curr) | recall@4px (base→curr) | time (s) | status |"
        )
        sep = "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
        for sid in all_ids:
            b = base_by_id.get(sid) or {}
            c = curr_by_id.get(sid) or {}
            bm = b.get("metrics_2d") or {}
            cm = c.get("metrics_2d") or {}
            b_lbl, c_lbl = bm.get("label_recall_exact"), cm.get("label_recall_exact")
            b_dim, c_dim = bm.get("dimension_agreement_share"), cm.get("dimension_agreement_share")
            b_lc, c_lc = bm.get("line_class_accuracy"), cm.get("line_class_accuracy")
            b_r4, c_r4 = b.get("recall_4px"), c.get("recall_4px")
            regressed = False
            improved = False
            if b and c:
                for bv, cv in ((b_lbl, c_lbl), (b_dim, c_dim), (b_lc, c_lc)):
                    if isinstance(bv, (int, float)) and isinstance(cv, (int, float)):
                        if cv < bv - 0.03:
                            regressed = True
                        elif cv > bv + 0.03:
                            improved = True
            status = "REGRESSED" if regressed else ("IMPROVED" if improved else "SAME")
            if regressed:
                regressions.append(sid)
            lc_cell = f"{_fmt_pct(b_lc)} → {_fmt_pct(c_lc)}"
            if (
                isinstance(b_lc, (int, float)) or isinstance(c_lc, (int, float))
            ) and is_line_class_auto_truth(c or b):
                lc_cell = f"{lc_cell} (против автоматической разметки)"
            rows.append(
                f"| `{sid}` | {c.get('split') or b.get('split') or '-'} "
                f"| {c.get('class_hint') or b.get('class_hint') or '-'} "
                f"| {_fmt_pct(b_lbl)} → {_fmt_pct(c_lbl)} "
                f"| {_fmt_pct(b_dim)} → {_fmt_pct(c_dim)} "
                f"| {lc_cell} "
                f"| {_fmt_pct(b_r4)} → {_fmt_pct(c_r4)} "
                f"| {_fmt_num(b.get('elapsed_s'), 1)} → {_fmt_num(c.get('elapsed_s'), 1)} "
                f"| **{status}** |"
            )

    lines = [
        f"# Per-File Diff: `{base_tag}` → `{curr_tag}` (`{mode}`)",
        "",
        f"Regressions ({len(regressions)}): "
        + (", ".join(f"`{r}`" for r in regressions) if regressions else "none"),
        "",
        header,
        sep,
        *rows,
        "",
    ]
    return "\n".join(lines)
