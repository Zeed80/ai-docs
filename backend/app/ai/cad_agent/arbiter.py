"""Deterministic acceptance arbiter for CAD digitization agent runs.

Model self-certification is intentionally ignored; the final ``build_status`` is a
pure function of deterministic build validity, assumptions, and verification metrics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_status": self.build_status,
            "degraded": bool(self.degraded),
            "selected_build_id": self.selected_build_id,
            "review_reasons": list(self.review_reasons),
            "blockers": list(self.blockers),
            "summary_ru": self.summary_ru,
        }


def evaluate_agent_outcome(
    workspace: CadAgentWorkspace,
    *,
    requested_build_id: str | None = None,
    stop_reason: str = "",
) -> ArbiterVerdict:
    """Compute final deterministic verdict for a finished or interrupted agent run.

    Placeholder thresholds (solid_count == 1, zero assumptions, zero open issues) are
    upgraded with full reprojection + geometric-place label verification in P4.5 and
    calibrated on dev in P6.4.
    """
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

    chosen: BuildRecord | None = None
    if requested_build_id:
        cand = workspace.get_build(requested_build_id)
        if cand is not None and cand.ok:
            chosen = cand
    if chosen is None:
        chosen = workspace.best_so_far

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
        )

    if chosen.deterministic_score >= 0.7:
        return ArbiterVerdict(
            build_status="built_verified",
            degraded=False,
            selected_build_id=chosen.build_id,
            review_reasons=[],
            blockers=[],
            summary_ru=f"Сборка {chosen.build_id} прошла детерминированную проверку",
        )

    return ArbiterVerdict(
        build_status="built_unverified",
        degraded=False,
        selected_build_id=chosen.build_id,
        review_reasons=[],
        blockers=[],
        summary_ru=f"Сборка {chosen.build_id} построена (без полной геометрической верификации)",
    )
