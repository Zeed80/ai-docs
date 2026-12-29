"""Deterministic acceptance arbiter (P4.5) for CAD digitization agent runs.

Model self-certification (e.g. "VERIFIED" in finalize summary) is intentionally ignored;
the final ``build_status`` is a pure function of deterministic B-Rep validity,
geometric-place label coverage, view reprojection, envelope discrepancies, and assumptions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace

_NON_GEOM_VIEW_ROLES: frozenset[str] = frozenset(
    {
        "title_block",
        "notes",
        "specification",
        "table",
        "isometric",
        "detail_view",
        "ignore",
        "other",
    }
)
_BBOX_ISSUE_RE = re.compile(
    r"(?:\[\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*\])"
    r"|(?:bbox\s*[=:]\s*\(?\[?\s*\d+)",
    re.IGNORECASE,
)


def _is_critical_discrepancy_text(txt: str) -> bool:
    low = txt.lower()
    if "критично" in low:
        return True
    if "внимание" in low:
        return False
    return True


def _is_geometry_bbox_issue(txt: str) -> bool:
    """R1.3: open_issue is a blocker ONLY if it points to geometry with a bounding box."""
    return bool(_BBOX_ISSUE_RE.search(txt))


@dataclass(frozen=True)
class ArbiterThresholds:
    """Acceptance thresholds for ``built_verified`` (calibrated on dev in R1.5)."""

    min_label_share: float = 0.65
    min_unlocated_value_found_share: float = 0.90
    min_reproject_supported: float = 0.70
    min_reproject_explained: float = 0.45
    max_extent_rel_error: float = 0.045


@dataclass
class ArbiterVerdict:
    build_status: (
        str  # built_verified | preview_review_required | built_unverified | refused | blocked
    )
    degraded: bool
    selected_build_id: str | None = None
    review_reasons: list[str] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    summary_ru: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_status": self.build_status,
            "degraded": bool(self.degraded),
            "selected_build_id": self.selected_build_id,
            "review_reasons": list(self.review_reasons),
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "summary_ru": self.summary_ru,
            "metrics": dict(self.metrics),
        }


def _select_build(
    workspace: CadAgentWorkspace,
    requested_build_id: str | None,
) -> BuildRecord | None:
    if requested_build_id:
        cand = workspace.get_build(requested_build_id)
        if cand is not None and cand.ok:
            return cand
    return workspace.best_so_far


def _merge_workspace_warnings(warnings: list[str], workspace: CadAgentWorkspace) -> list[str]:
    return list(dict.fromkeys([*warnings, *(workspace.run_warnings or [])]))


def evaluate_agent_outcome(
    workspace: CadAgentWorkspace,
    *,
    requested_build_id: str | None = None,
    stop_reason: str = "",
    thresholds: ArbiterThresholds | None = None,
) -> ArbiterVerdict:
    """Compute final deterministic verdict from recorded verification metrics."""
    th = thresholds or ArbiterThresholds()
    term = workspace.terminal_action or {}
    if term.get("action") == "refuse":
        code = str(term.get("code") or "UNREADABLE")
        reason = str(term.get("reason") or "Модель отказалась от построения")
        return ArbiterVerdict(
            build_status="refused",
            degraded=True,
            selected_build_id=None,
            review_reasons=[f"{code}: {reason}"],
            blockers=[
                {
                    "code": code,
                    "subject": "sheet",
                    "view_id": None,
                    "label_id": None,
                    "detail": reason,
                }
            ],
            warnings=_merge_workspace_warnings([], workspace),
            summary_ru=f"Отказ ({code}): {reason}",
        )

    chosen = _select_build(workspace, requested_build_id)
    if chosen is None:
        detail = stop_reason or "Не удалось получить ни одной валидной сборки"
        return ArbiterVerdict(
            build_status="blocked",
            degraded=True,
            selected_build_id=None,
            review_reasons=[detail],
            blockers=[
                {
                    "code": "NO_VALID_BUILD",
                    "subject": "solid",
                    "view_id": None,
                    "label_id": None,
                    "detail": detail,
                }
            ],
            warnings=_merge_workspace_warnings([], workspace),
            summary_ru=detail,
        )

    reasons: list[str] = []
    blockers: list[dict[str, Any]] = []
    warnings: list[str] = []
    metrics: dict[str, Any] = {
        "deterministic_score": chosen.deterministic_score,
        "stop_reason": stop_reason,
    }

    ks = chosen.kernel_summary or {}
    solid_count = int(ks.get("solid_count") or 1)
    if solid_count != 1:
        reasons.append(f"Некорректное число твёрдых тел B-Rep: {solid_count}")
        blockers.append(
            {
                "code": "INVALID_SOLID_COUNT",
                "subject": "solid",
                "view_id": None,
                "label_id": None,
                "detail": f"solid_count={solid_count}",
            }
        )

    # 1. Envelope discrepancies — R1.3: only КРИТИЧНО blocks; ВНИМАНИЕ goes to warnings
    env_ver = ks.get("envelope_verification")
    if isinstance(env_ver, dict):
        for w_msg in env_ver.get("warnings") or []:
            w_txt = str(w_msg).strip()
            if w_txt:
                warnings.append(w_txt)
        for hd in env_ver.get("critical_discrepancies", env_ver.get("hard_discrepancies")) or []:
            txt = str(hd).strip()
            if not txt:
                continue
            if _is_critical_discrepancy_text(txt):
                reasons.append(f"Расхождение габаритов: {txt}")
                blockers.append(
                    {
                        "code": "HARD_DISCREPANCY",
                        "subject": "envelope",
                        "view_id": None,
                        "label_id": None,
                        "detail": txt,
                    }
                )
            else:
                warnings.append(txt)

    # 2. Geometric-place label coverage (R1.2)
    has_label_check = False
    lv = ks.get("label_verification")
    if isinstance(lv, dict):
        measurable_total = int(lv.get("measurable_total") or 0)
        label_share = float(lv.get("label_share") or 0.0)
        metrics["label_share"] = label_share
        metrics["measurable_labels"] = measurable_total
        if "labels_value_found_share" in lv:
            metrics["labels_value_found_share"] = float(lv.get("labels_value_found_share") or 0.0)
        if measurable_total > 0:
            has_label_check = True
            if label_share < th.min_label_share:
                reasons.append(
                    f"Покрытие надписей на геометрическом месте {label_share:.0%} "
                    f"ниже порога {th.min_label_share:.0%}"
                )
                for miss in (lv.get("missed") or [])[:5]:
                    blockers.append(
                        {
                            "code": "LABEL_NOT_IN_BREP",
                            "subject": str(miss.get("text") or "label"),
                            "view_id": miss.get("view_id"),
                            "label_id": miss.get("id"),
                            "detail": str(miss.get("reason") or "Размер не подтверждён в B-Rep"),
                        }
                    )
        val_total = int(lv.get("labels_value_found_total") or 0)
        val_share = float(lv.get("labels_value_found_share") or 0.0)
        if val_total > 0:
            has_label_check = True
            eff_val_min = (
                th.min_label_share if measurable_total > 0 else th.min_unlocated_value_found_share
            )
            if val_share < eff_val_min:
                qual = (
                    f"ниже порога {eff_val_min:.0%}"
                    if measurable_total > 0
                    else f"ниже строгого порога {eff_val_min:.0%} (без привязки надписей к геометрическому месту)"
                )
                reasons.append(f"Доля размеров листа, найденных в B-Rep, {val_share:.0%} {qual}")
                blockers.append(
                    {
                        "code": "LABEL_VALUE_NOT_IN_BREP",
                        "subject": "labels_value_found",
                        "view_id": None,
                        "label_id": None,
                        "detail": (
                            f"found={lv.get('labels_value_found_count', 0)}/{val_total} "
                            f"({val_share:.1%}, min={eff_val_min:.0%}, measurable={measurable_total})"
                        ),
                    }
                )

    # 3. Sheet-wide multi-view reprojection (R1.1): main view + ALL geometry views with role.
    #    Unaligned or unscaled views are REPROJECT_UNALIGNED blockers, NEVER silently skipped.
    has_reproj_check = False
    reproj_err = ks.get("reprojection_error")
    if reproj_err:
        reasons.append(f"Перепроекция недоступна: {reproj_err}")
        blockers.append(
            {
                "code": "REPROJECT_UNALIGNED",
                "subject": "sheet",
                "view_id": None,
                "label_id": None,
                "detail": str(reproj_err),
            }
        )

    reproj_map = ks.get("reprojection_by_view")
    required_vids = [
        v.view_id for v in workspace.view_registry if v.role not in _NON_GEOM_VIEW_ROLES
    ]
    if isinstance(reproj_map, dict) and (reproj_map or required_vids):
        check_vids = list(required_vids)
        for vid in reproj_map:
            if vid not in check_vids:
                check_vids.append(vid)
        valid_views: list[tuple[str, dict[str, Any]]] = []
        for vid in check_vids:
            v = reproj_map.get(vid)
            if not isinstance(v, dict) or not v.get("ok") or v.get("scale_verified") is False:
                reason_txt = (
                    str(v.get("reason") or "view_unaligned")
                    if isinstance(v, dict)
                    else "view_missing_from_reprojection"
                )
                reasons.append(f"Перепроекция ({vid}): вид не совмещён ({reason_txt})")
                blockers.append(
                    {
                        "code": "REPROJECT_UNALIGNED",
                        "subject": "view",
                        "view_id": vid,
                        "label_id": None,
                        "detail": reason_txt,
                    }
                )
                continue
            valid_views.append((vid, v))
            bs = float(v.get("body_supported") or 0.0)
            se = float(v.get("sheet_explained") or 0.0)
            ext_err = float(v.get("extent_rel_error") or 0.0)
            if v.get("extent_ok") is False or ext_err > th.max_extent_rel_error:
                reasons.append(
                    f"Перепроекция ({vid}): расхождение габарита по масштабу листа {ext_err:.1%} > {th.max_extent_rel_error:.1%}"
                )
                blockers.append(
                    {
                        "code": "REPROJECT_SCALE_MISMATCH",
                        "subject": "scale",
                        "view_id": vid,
                        "label_id": None,
                        "detail": f"extent_rel_error={ext_err:.4f}",
                    }
                )
            if bs < th.min_reproject_supported:
                reasons.append(
                    f"Перепроекция ({vid}): body_supported={bs:.0%} < {th.min_reproject_supported:.0%}"
                )
                blockers.append(
                    {
                        "code": "REPROJECT_EXTRA_BODY",
                        "subject": "contour",
                        "view_id": vid,
                        "label_id": None,
                        "detail": f"body_supported={bs:.2f}, extra_boxes={v.get('extra_body_boxes_px')}",
                    }
                )
            if se < th.min_reproject_explained:
                reasons.append(
                    f"Перепроекция ({vid}): sheet_explained={se:.0%} < {th.min_reproject_explained:.0%}"
                )
                blockers.append(
                    {
                        "code": "REPROJECT_MISSED_SHEET",
                        "subject": "contour",
                        "view_id": vid,
                        "label_id": None,
                        "detail": f"sheet_explained={se:.2f}, missed_boxes={v.get('missed_sheet_boxes_px')}",
                    }
                )
        if valid_views:
            has_reproj_check = True
            min_supp = min(float(v.get("body_supported") or 0.0) for _, v in valid_views)
            min_expl = min(float(v.get("sheet_explained") or 0.0) for _, v in valid_views)
            avg_f1 = sum(float(v.get("f1") or 0.0) for _, v in valid_views) / len(valid_views)
            metrics["reproject_views_checked"] = len(check_vids)
            metrics["reproject_views_aligned"] = len(valid_views)
            metrics["reproject_min_supported"] = round(min_supp, 4)
            metrics["reproject_min_explained"] = round(min_expl, 4)
            metrics["reproject_avg_f1"] = round(avg_f1, 4)

    # 4. Mass check (if stamp mass was provided and outside 15%)
    mv = ks.get("mass_verification")
    if isinstance(mv, dict) and mv.get("within_15pct") is False:
        reasons.append(
            f"Масса модели {mv.get('computed_mass_kg')} кг расходится со штампом "
            f"{mv.get('stamp_mass_kg')} кг (>15%)"
        )
        blockers.append(
            {
                "code": "MASS_MISMATCH",
                "subject": "mass",
                "view_id": None,
                "label_id": None,
                "detail": f"rel_error={mv.get('rel_error')}",
            }
        )

    # 5. Guessed assumptions and open issues (R1.3)
    for a in workspace.assumptions:
        param = str(a.get("parameter") or "param")
        val = a.get("value")
        reasons.append(f"Допущение (guessed): {param}={val}")
        blockers.append(
            {
                "code": "GUESSED_ASSUMPTION",
                "subject": param,
                "view_id": None,
                "label_id": None,
                "detail": str(a.get("reason") or ""),
            }
        )

    for issue in term.get("open_issues") or []:
        txt = str(issue).strip()
        if not txt:
            continue
        if _is_geometry_bbox_issue(txt):
            reasons.append(f"Открытый вопрос по геометрии: {txt}")
            blockers.append(
                {
                    "code": "OPEN_ISSUE_GEOMETRY",
                    "subject": "geometry",
                    "view_id": None,
                    "label_id": None,
                    "detail": txt,
                }
            )
        else:
            warnings.append(f"Замечание модели: {txt}")

    # 6. Early stop — R1.3: warning always; blocker ONLY if checks are below threshold/incomplete
    #    R6.1.1: stagnation auto-finalize is an honest convergence stop (warning, never a budget blocker)
    verified_evidence = has_reproj_check or (has_label_check and not workspace.prepared_png)
    if stop_reason == "converged_stagnation_auto_finalize":
        warnings.append(
            f"Автофинализация по сходимости: оценка лучшей сборки {chosen.build_id} "
            f"({chosen.deterministic_score:.3f}) перестала улучшаться."
        )
    elif stop_reason in ("max_steps_exceeded", "time_budget_exceeded", "cancelled_by_operator"):
        stop_msg = (
            f"Прогон остановлен досрочно ({stop_reason}); выбрана лучшая сборка {chosen.build_id}"
        )
        warnings.append(stop_msg)
        if reasons or not verified_evidence or stop_reason == "cancelled_by_operator":
            reasons.append(stop_msg)
            blockers.append(
                {
                    "code": stop_reason.upper(),
                    "subject": "run",
                    "view_id": None,
                    "label_id": None,
                    "detail": f"Выбрана лучшая сборка {chosen.build_id}",
                }
            )

    merged_warnings = _merge_workspace_warnings(warnings, workspace)
    if reasons:
        return ArbiterVerdict(
            build_status="preview_review_required",
            degraded=True,
            selected_build_id=chosen.build_id,
            review_reasons=reasons,
            blockers=blockers,
            warnings=merged_warnings,
            summary_ru=f"Требуется проверка: {'; '.join(reasons[:3])}",
            metrics=metrics,
        )

    if verified_evidence:
        return ArbiterVerdict(
            build_status="built_verified",
            degraded=False,
            selected_build_id=chosen.build_id,
            review_reasons=[],
            blockers=[],
            warnings=merged_warnings,
            summary_ru=f"Сборка {chosen.build_id} прошла детерминированную проверку",
            metrics=metrics,
        )

    return ArbiterVerdict(
        build_status="built_unverified",
        degraded=False,
        selected_build_id=chosen.build_id,
        review_reasons=[],
        blockers=[],
        warnings=merged_warnings,
        summary_ru=f"Сборка {chosen.build_id} построена (без полной геометрической верификации)",
        metrics=metrics,
    )


def evaluate_2d_arbiter(
    workspace: CadAgentWorkspace,
    *,
    stop_reason: str = "",
) -> ArbiterVerdict:
    """Deterministic 2D arbiter (R1.4): verifies IR against independent Stage 1 registry & sheet scale."""
    from app.ai.cad_agent.ir_2d_tools import (
        ensure_working_ir,
        evaluate_2d_dimensions,
        evaluate_2d_texts,
    )
    from app.ai.cad_flat.raster_guard import apply_raster_guard
    from app.ai.cad_ir.svg_render import render_ir_to_svg

    term = workspace.terminal_action or {}
    if term.get("action") == "refuse":
        code = str(term.get("code") or "UNREADABLE")
        reason = str(term.get("reason") or "Агент отказался от 2D-оцифровки").strip()
        return ArbiterVerdict(
            build_status="refused",
            degraded=True,
            selected_build_id=None,
            review_reasons=[f"{code}: {reason}"],
            blockers=[{"code": f"refused_{code.lower()}", "detail": reason}],
            warnings=_merge_workspace_warnings([], workspace),
            summary_ru=f"Отказ ({code}): {reason}",
            metrics={"stop_reason": stop_reason},
        )

    ir = ensure_working_ir(workspace)
    if not ir.entities:
        return ArbiterVerdict(
            build_status="refused",
            degraded=True,
            selected_build_id=None,
            review_reasons=["Итоговый 2D CadIR пуст (0 сущностей)"],
            blockers=[{"code": "empty_2d_ir", "detail": "Нет сущностей в CadIR"}],
            warnings=_merge_workspace_warnings([], workspace),
            summary_ru="Не удалось построить 2D-чертёж (пустой CadIR)",
            metrics={"stop_reason": stop_reason},
        )

    # R1.4: use independent Stage 1 LabelRegistry (NEVER self-seeded from IR texts)
    indep_registry = list(workspace.independent_label_registry or [])
    texts_chk = evaluate_2d_texts(
        ir,
        indep_registry,
        sheet_width_px=workspace.sheet_width_px,
        sheet_height_px=workspace.sheet_height_px,
    )
    dims_chk = evaluate_2d_dimensions(
        ir,
        independent_label_registry=indep_registry,
        sheet_px_per_mm=workspace.sheet_px_per_mm,
    )
    recall_4px = 1.0
    precision_4px = 1.0
    warnings: list[str] = []
    src_png = workspace.cleaned_sheet_png or workspace.prepared_png
    if src_png:
        try:
            guard = apply_raster_guard(ir, src_png, render_ir_to_svg(ir))
            recall_4px = float(guard.recall_4px)
            precision_4px = float(guard.precision_4px)
        except Exception as exc:  # noqa: BLE001 — record warning instead of silent pass
            warnings.append(f"raster_guard_failed: {type(exc).__name__}: {str(exc)[:120]}")

    review_reasons: list[str] = []
    blockers: list[dict[str, Any]] = []

    # R1.4: stop on step/time limit or operator cancel is ALWAYS a blocker in 2D
    # R6.1.1: stagnation auto-finalize records honest warning without budget blocker
    if stop_reason == "converged_stagnation_auto_finalize":
        warnings.append("Автофинализация 2D по сходимости: оценка перестала улучшаться.")
    elif stop_reason in ("max_steps_exceeded", "time_budget_exceeded", "cancelled_by_operator"):
        detail = f"2D-агент остановлен досрочно ({stop_reason}) без штатной финализации"
        review_reasons.append(detail)
        blockers.append({"code": stop_reason.upper(), "detail": detail})
    elif stop_reason and stop_reason != "finalize" and term.get("action") != "finalize":
        detail = f"2D-агент завершился без finalize ({stop_reason})"
        review_reasons.append(detail)
        blockers.append({"code": "NOT_FINALIZED_2D", "detail": detail})

    if not indep_registry:
        detail = "Отсутствует независимый реестр надписей Stage 1 для проверки 2D-чертежа"
        review_reasons.append(detail)
        blockers.append({"code": "NO_INDEPENDENT_LABEL_REGISTRY", "detail": detail})
    elif texts_chk["total_labels"] > 0 and texts_chk["exact_share"] < 0.75:
        detail = (
            f"Надписи 2D (против независимого реестра): "
            f"{texts_chk['matched_count']}/{texts_chk['total_labels']} "
            f"({texts_chk['exact_share']:.0%} < 75%)"
        )
        review_reasons.append(detail)
        blockers.append({"code": "missing_2d_texts", "detail": detail})

    if dims_chk.get("scale_mismatch"):
        detail = (
            f"Масштаб 2D IR ({dims_chk.get('current_scale_mm_per_px')} мм/px) расходится с "
            f"независимым масштабом листа ({dims_chk.get('sheet_scale_mm_per_px')} мм/px)"
        )
        review_reasons.append(detail)
        blockers.append({"code": "SCALE_MISMATCH_2D", "detail": detail})

    if dims_chk["total_dimensions"] > 0 and dims_chk["agreement_share"] < 0.75:
        detail = (
            f"Размеры 2D: согласовано {dims_chk['consistent_count']}/{dims_chk['total_dimensions']} "
            f"({dims_chk['agreement_share']:.0%} < 75%)"
        )
        review_reasons.append(detail)
        blockers.append({"code": "dim_agreement_low", "detail": detail})

    expected_dim_labels = int(dims_chk.get("expected_dim_labels") or 0)
    dim_recall_share = float(dims_chk.get("dimension_recall_share", 1.0))
    if expected_dim_labels > 0 and dim_recall_share < 0.60:
        detail = (
            f"Полнота размеров 2D против независимого реестра: "
            f"{dims_chk.get('covered_dim_labels', 0)}/{expected_dim_labels} "
            f"({dim_recall_share:.0%} < 60%)"
        )
        review_reasons.append(detail)
        blockers.append({"code": "DIM_COVERAGE_LOW_2D", "detail": detail})

    if recall_4px < 0.85:
        detail = f"Покрытие контура (recall@4px) = {recall_4px:.1%} < 85%"
        review_reasons.append(detail)
        blockers.append({"code": "recall_low", "detail": detail})
    if workspace.assumptions:
        detail = f"Есть допущения без подтверждения ({len(workspace.assumptions)})"
        review_reasons.append(detail)
        blockers.append({"code": "GUESSED_ASSUMPTION", "detail": detail})

    metrics = {
        "entities_total": len(ir.entities),
        "independent_labels_total": texts_chk["total_labels"],
        "texts_exact_share": texts_chk["exact_share"],
        "dimensions_agreement_share": dims_chk["agreement_share"],
        "dimensions_recall_share": dim_recall_share,
        "dimensions_total": dims_chk["total_dimensions"],
        "expected_dim_labels": expected_dim_labels,
        "recall_4px": round(recall_4px, 4),
        "precision_4px": round(precision_4px, 4),
        "stop_reason": stop_reason,
    }
    merged_warnings = _merge_workspace_warnings(warnings, workspace)
    if not review_reasons:
        return ArbiterVerdict(
            build_status="built_verified",
            degraded=False,
            selected_build_id="ir_2d",
            warnings=merged_warnings,
            summary_ru=(
                f"2D-чертёж принят арбитром: сущностей={len(ir.entities)}, "
                f"надписи={texts_chk['exact_share']:.0%}, размеры={dims_chk['agreement_share']:.0%} "
                f"(покрытие {dim_recall_share:.0%}), recall@4px={recall_4px:.0%}"
            ),
            metrics=metrics,
        )
    return ArbiterVerdict(
        build_status="preview_review_required",
        degraded=True,
        selected_build_id="ir_2d",
        review_reasons=review_reasons,
        blockers=blockers,
        warnings=merged_warnings,
        summary_ru="2D-чертёж собран, требуется проверка оператора: "
        + "; ".join(review_reasons[:3]),
        metrics=metrics,
    )


def check_ready_to_finalize(
    workspace: CadAgentWorkspace,
    *,
    thresholds: ArbiterThresholds | None = None,
) -> tuple[bool, str | None, str]:
    """Return ``(ready, build_id, hint_ru)`` when deterministic checks have passed arbiter thresholds (R6.1.1)."""
    if workspace.terminal_action is not None:
        return False, None, ""

    if workspace.mode == "2d":
        if not (
            workspace.last_texts_check
            and workspace.last_dimensions_check
            and workspace.last_overlay_metrics
        ):
            return False, None, ""
        v2d = evaluate_2d_arbiter(workspace, stop_reason="")
        if v2d.build_status == "built_verified":
            return (
                True,
                "ir_2d",
                "[ГОТОВО К ЗАВЕРШЕНИЮ] 2D-чертёж прошёл все пороги арбитра (тексты, размеры, наложение). "
                "Если пропущенных элементов не осталось — сразу вызывай finalize.",
            )
        return False, None, ""

    best = workspace.best_so_far
    if best is None or not best.ok:
        return False, None, ""
    ks = best.kernel_summary or {}
    reproj_map = ks.get("reprojection_by_view")
    if not (isinstance(reproj_map, dict) and reproj_map):
        return False, None, ""
    if workspace.label_registry:
        lv = ks.get("label_verification")
        if not isinstance(lv, dict):
            return False, None, ""
        reg_len = lv.get("registry_len")
        if isinstance(reg_len, int) and reg_len != len(workspace.label_registry):
            return False, None, ""

    verdict = evaluate_agent_outcome(
        workspace,
        requested_build_id=best.build_id,
        stop_reason="",
        thresholds=thresholds,
    )
    if verdict.build_status == "built_verified":
        return (
            True,
            best.build_id,
            f"[ГОТОВО К ЗАВЕРШЕНИЮ] Сборка {best.build_id} прошла все детерминированные пороги арбитра "
            "(перепроекция по видам, надписи на месте, габариты). Если на чертеже не осталось "
            f"заведомо пропущенных элементов — сразу вызывай finalize(build_id='{best.build_id}', summary=...), "
            "не делая лишних вырезов и не записывая стандартные правила ЕСКД в note.assumption.",
        )
    return False, None, ""


async def run_full_r1_checks_for_build(
    workspace: CadAgentWorkspace,
    target: BuildRecord,
    *,
    force_refresh: bool = False,
) -> bool:
    """Compile (if lazy) and run full deterministic R1 verification on ``target``.

    Updates ``target.deterministic_score`` and returns True if ``target`` remains valid.
    """
    if target.build_id not in workspace.runtime_builds and (
        target.kernel_summary.get("compiled") is False or bool(target.code.strip())
    ):
        from app.ai.cad_agent.build_tools import ensure_runtime_build

        _rec, rt, compile_err = await ensure_runtime_build(workspace, target.build_id)
        if rt is None and compile_err:
            target.ok = False
            target.error = compile_err
            target.kernel_summary["compile_error"] = compile_err
            target.deterministic_score = 0.0
            return False

    if target.build_id not in workspace.runtime_builds:
        return bool(target.ok)

    from app.ai.cad_agent.verify_tools import (
        run_verify_envelope,
        run_verify_labels,
        run_verify_reproject_sheet,
    )

    ks = target.kernel_summary or {}
    # R1.1: Always run sheet-wide multi-view reprojection FIRST so R1.2 label verification
    # has exact 3D view orientations and sheet scale. Never swallow errors silently.
    need_reproj = (
        force_refresh
        or not isinstance(ks.get("reprojection_by_view"), dict)
        or not ks.get("reprojection_by_view")
    )
    if (
        need_reproj
        and workspace.prepared_png
        and workspace.runtime_builds.get(target.build_id, {}).get("candidate") is not None
    ):
        try:
            target.kernel_summary.pop("reprojection_error", None)
            await run_verify_reproject_sheet(workspace, build_id=target.build_id)
        except Exception as exc:  # noqa: BLE001 — record explicitly as blocker/warning
            target.kernel_summary["reprojection_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    if workspace.label_registry and (
        force_refresh or not isinstance(target.kernel_summary.get("label_verification"), dict)
    ):
        await run_verify_labels(workspace, build_id=target.build_id)
    if force_refresh or not isinstance(target.kernel_summary.get("envelope_verification"), dict):
        await run_verify_envelope(workspace, build_id=target.build_id)
    return bool(target.ok)


async def evaluate_agent_outcome_async(
    workspace: CadAgentWorkspace,
    *,
    requested_build_id: str | None = None,
    stop_reason: str = "",
    thresholds: ArbiterThresholds | None = None,
) -> ArbiterVerdict:
    """Independently run deterministic verifiers on the chosen build before scoring.

    Ensures the final verdict never relies on whether the model remembered to call
    ``verify.*`` tools or what it claimed in ``finalize(summary=...)``.
    """
    if workspace.mode == "2d":
        return evaluate_2d_arbiter(workspace, stop_reason=stop_reason)

    term = workspace.terminal_action or {}
    if term.get("action") == "refuse":
        return evaluate_agent_outcome(
            workspace,
            requested_build_id=requested_build_id,
            stop_reason=stop_reason,
            thresholds=thresholds,
        )

    effective_requested = requested_build_id
    if effective_requested:
        chosen = _select_build(workspace, effective_requested)
        if chosen is not None:
            ok_chosen = await run_full_r1_checks_for_build(workspace, chosen, force_refresh=True)
            if not ok_chosen:
                alt = _select_build(workspace, None)
                if alt is not None and alt.build_id != chosen.build_id:
                    await run_full_r1_checks_for_build(workspace, alt, force_refresh=True)
                    effective_requested = alt.build_id
            else:
                # R6.4: If newer ok builds exist after the explicitly finalized build, evaluate
                # up to the last 2 newer builds on equal R1 footing so a genuinely better recent
                # build (passing built_verified or >= +0.02 higher full-R1 score) is not discarded.
                newer = [b for b in workspace.builds if b.ok and b.step_index > chosen.step_index][
                    -2:
                ]
                if newer:
                    v_chosen = evaluate_agent_outcome(
                        workspace,
                        requested_build_id=chosen.build_id,
                        stop_reason=stop_reason,
                        thresholds=thresholds,
                    )
                    best_newer: BuildRecord | None = None
                    best_newer_verified = False
                    for nb in newer:
                        if not await run_full_r1_checks_for_build(
                            workspace, nb, force_refresh=True
                        ):
                            continue
                        v_nb = evaluate_agent_outcome(
                            workspace,
                            requested_build_id=nb.build_id,
                            stop_reason=stop_reason,
                            thresholds=thresholds,
                        )
                        nb_ver = v_nb.build_status == "built_verified"
                        if best_newer is None or (nb_ver, nb.deterministic_score, nb.step_index) > (
                            best_newer_verified,
                            best_newer.deterministic_score,
                            best_newer.step_index,
                        ):
                            best_newer = nb
                            best_newer_verified = nb_ver
                    if best_newer is not None:
                        chosen_ver = v_chosen.build_status == "built_verified"
                        should_upgrade = (best_newer_verified and not chosen_ver) or (
                            best_newer_verified == chosen_ver
                            and best_newer.deterministic_score >= chosen.deterministic_score + 0.02
                        )
                        if should_upgrade:
                            workspace.add_warning(
                                f"arbiter_upgraded_to_newer_build:{chosen.build_id}->{best_newer.build_id}"
                            )
                            workspace.best_build_id = best_newer.build_id
                            effective_requested = best_newer.build_id
    else:
        # R6.4: When auto-finalizing without an explicit finalize(build_id=...), verify
        # both best_so_far and the latest ok builds on equal R1 footing before selecting!
        valid_builds = [b for b in workspace.builds if b.ok]
        candidates: list[BuildRecord] = []
        seen_ids: set[str] = set()
        for cand in (workspace.best_so_far, *valid_builds[-2:]):
            if cand is not None and cand.ok and cand.build_id not in seen_ids:
                seen_ids.add(cand.build_id)
                candidates.append(cand)
        for cand in candidates:
            await run_full_r1_checks_for_build(workspace, cand, force_refresh=True)
        surviving = [b for b in workspace.builds if b.ok]
        if surviving:
            best_after = max(surviving, key=lambda b: (b.deterministic_score, b.step_index))
            workspace.best_build_id = best_after.build_id
            effective_requested = best_after.build_id

    return evaluate_agent_outcome(
        workspace,
        requested_build_id=effective_requested,
        stop_reason=stop_reason,
        thresholds=thresholds,
    )
