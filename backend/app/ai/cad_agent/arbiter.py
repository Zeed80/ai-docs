"""Deterministic acceptance arbiter (P4.5) for CAD digitization agent runs.

Model self-certification (e.g. "VERIFIED" in finalize summary) is intentionally ignored;
the final ``build_status`` is a pure function of deterministic B-Rep validity,
geometric-place label coverage, view reprojection, envelope discrepancies, and assumptions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace


@dataclass(frozen=True)
class ArbiterThresholds:
    """Acceptance thresholds for ``built_verified`` (calibrated on dev in P6.4)."""

    min_label_share: float = 0.70
    min_reproject_supported: float = 0.55
    min_reproject_explained: float = 0.50


@dataclass
class ArbiterVerdict:
    build_status: (
        str  # built_verified | preview_review_required | built_unverified | refused | blocked
    )
    degraded: bool
    selected_build_id: str | None = None
    review_reasons: list[str] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    summary_ru: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_status": self.build_status,
            "degraded": bool(self.degraded),
            "selected_build_id": self.selected_build_id,
            "review_reasons": list(self.review_reasons),
            "blockers": list(self.blockers),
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
            summary_ru=detail,
        )

    reasons: list[str] = []
    blockers: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {"deterministic_score": chosen.deterministic_score}

    if stop_reason in ("max_steps_exceeded", "time_budget_exceeded", "cancelled_by_operator"):
        reasons.append(
            f"Прогон остановлен досрочно ({stop_reason}); выбрана лучшая сборка {chosen.build_id}"
        )
        blockers.append(
            {
                "code": stop_reason.upper(),
                "subject": "run",
                "view_id": None,
                "label_id": None,
                "detail": f"Выбрана лучшая сборка {chosen.build_id}",
            }
        )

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

    # 1. Envelope / hard discrepancies
    env_ver = ks.get("envelope_verification")
    if isinstance(env_ver, dict):
        for hd in env_ver.get("hard_discrepancies") or []:
            txt = str(hd).strip()
            if txt:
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

    # 2. Geometric-place label coverage
    has_label_check = False
    lv = ks.get("label_verification")
    if isinstance(lv, dict):
        measurable_total = int(lv.get("measurable_total") or 0)
        label_share = float(lv.get("label_share") or 0.0)
        metrics["label_share"] = label_share
        metrics["measurable_labels"] = measurable_total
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

    # 3. Reprojection metrics
    has_reproj_check = False
    reproj_map = ks.get("reprojection_by_view")
    if isinstance(reproj_map, dict) and reproj_map:
        valid_views = [
            (vid, v) for vid, v in reproj_map.items() if isinstance(v, dict) and v.get("ok")
        ]
        if valid_views:
            has_reproj_check = True
            min_supp = min(float(v.get("body_supported") or 0.0) for _, v in valid_views)
            min_expl = min(float(v.get("sheet_explained") or 0.0) for _, v in valid_views)
            avg_f1 = sum(float(v.get("f1") or 0.0) for _, v in valid_views) / len(valid_views)
            metrics["reproject_min_supported"] = round(min_supp, 4)
            metrics["reproject_min_explained"] = round(min_expl, 4)
            metrics["reproject_avg_f1"] = round(avg_f1, 4)
            for vid, v in valid_views:
                bs = float(v.get("body_supported") or 0.0)
                se = float(v.get("sheet_explained") or 0.0)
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

    # 5. Guessed assumptions and open issues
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
        if txt:
            reasons.append(f"Открытый вопрос: {txt}")
            blockers.append(
                {
                    "code": "OPEN_ISSUE",
                    "subject": "model",
                    "view_id": None,
                    "label_id": None,
                    "detail": txt,
                }
            )

    if reasons:
        return ArbiterVerdict(
            build_status="preview_review_required",
            degraded=True,
            selected_build_id=chosen.build_id,
            review_reasons=reasons,
            blockers=blockers,
            summary_ru=f"Требуется проверка: {'; '.join(reasons[:3])}",
            metrics=metrics,
        )

    verified_evidence = has_reproj_check or has_label_check or chosen.deterministic_score >= 0.7
    if verified_evidence:
        return ArbiterVerdict(
            build_status="built_verified",
            degraded=False,
            selected_build_id=chosen.build_id,
            review_reasons=[],
            blockers=[],
            summary_ru=f"Сборка {chosen.build_id} прошла детерминированную проверку",
            metrics=metrics,
        )

    return ArbiterVerdict(
        build_status="built_unverified",
        degraded=False,
        selected_build_id=chosen.build_id,
        review_reasons=[],
        blockers=[],
        summary_ru=f"Сборка {chosen.build_id} построена (без полной геометрической верификации)",
        metrics=metrics,
    )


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
    term = workspace.terminal_action or {}
    if term.get("action") == "refuse":
        return evaluate_agent_outcome(
            workspace,
            requested_build_id=requested_build_id,
            stop_reason=stop_reason,
            thresholds=thresholds,
        )

    chosen = _select_build(workspace, requested_build_id)
    if chosen is not None and (chosen.build_id in workspace.runtime_builds):
        from app.ai.cad_agent.verify_tools import (
            run_verify_envelope,
            run_verify_labels,
            run_verify_reproject,
        )

        if workspace.label_registry and "label_verification" not in chosen.kernel_summary:
            await run_verify_labels(workspace, build_id=chosen.build_id)
        if "envelope_verification" not in chosen.kernel_summary:
            await run_verify_envelope(workspace, build_id=chosen.build_id)
        if (
            workspace.prepared_png
            and "reprojection_by_view" not in chosen.kernel_summary
            and workspace.runtime_builds.get(chosen.build_id, {}).get("candidate") is not None
        ):
            try:
                await run_verify_reproject(workspace, build_id=chosen.build_id)
            except Exception:  # noqa: BLE001 — degrade cleanly if kernel unavailable in unit tests
                pass

    return evaluate_agent_outcome(
        workspace,
        requested_build_id=requested_build_id,
        stop_reason=stop_reason,
        thresholds=thresholds,
    )
