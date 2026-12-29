"""Serializable workspace state for an agentic CAD digitization run."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class ViewEntry:
    """Single detected or confirmed drawing view on the prepared sheet."""

    view_id: str
    bbox_px: list[float]
    role: str = "unknown"
    axis: str | None = None
    scale: float | None = None
    projection_of: str | None = None
    has_hatch: bool = False
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "view_id": self.view_id,
            "bbox_px": list(self.bbox_px),
            "role": self.role,
            "axis": self.axis,
            "scale": self.scale,
            "projection_of": self.projection_of,
            "has_hatch": bool(self.has_hatch),
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ViewEntry:
        return cls(
            view_id=str(data.get("view_id") or ""),
            bbox_px=[float(v) for v in (data.get("bbox_px") or [0, 0, 0, 0])[:4]],
            role=str(data.get("role") or "unknown"),
            axis=str(data["axis"]) if data.get("axis") else None,
            scale=float(data["scale"]) if data.get("scale") is not None else None,
            projection_of=str(data["projection_of"]) if data.get("projection_of") else None,
            has_hatch=bool(data.get("has_hatch", False)),
            label=str(data.get("label") or ""),
        )


@dataclass
class BuildRecord:
    """One compiled 3D/2D build candidate produced during the agent run."""

    build_id: str
    step_index: int
    engine: Literal["cad_api", "cad_native", "cad_2d"] = "cad_api"
    mode: str = "replace"
    code: str = ""
    ok: bool = False
    error: str = ""
    kernel_summary: dict[str, Any] = field(default_factory=dict)
    deterministic_score: float = 0.0
    step_ref: str | None = None
    brep_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_id": self.build_id,
            "step_index": int(self.step_index),
            "engine": self.engine,
            "mode": self.mode,
            "code": self.code,
            "ok": bool(self.ok),
            "error": self.error,
            "kernel_summary": dict(self.kernel_summary),
            "deterministic_score": float(self.deterministic_score),
            "step_ref": self.step_ref,
            "brep_ref": self.brep_ref,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BuildRecord:
        eng = str(data.get("engine") or "cad_api")
        if eng not in ("cad_api", "cad_native", "cad_2d"):
            eng = "cad_api"
        return cls(
            build_id=str(data.get("build_id") or ""),
            step_index=int(data.get("step_index") or 0),
            engine=eng,  # type: ignore[arg-type]
            mode=str(data.get("mode") or "replace"),
            code=str(data.get("code") or ""),
            ok=bool(data.get("ok", False)),
            error=str(data.get("error") or ""),
            kernel_summary=dict(data.get("kernel_summary") or {}),
            deterministic_score=float(data.get("deterministic_score") or 0.0),
            step_ref=str(data["step_ref"]) if data.get("step_ref") else None,
            brep_ref=str(data["brep_ref"]) if data.get("brep_ref") else None,
        )


@dataclass
class CadAgentWorkspace:
    """Mutable state of an agentic digitization run.

    ``to_state_dict()`` is strictly JSON-serializable for Postgres ``params.cad_agent_state``
    and NEVER includes raw image, STEP, or B-Rep binary/base64 payloads.
    """

    generation_id: str
    mode: Literal["3d", "2d"] = "3d"
    sheet_width_px: int = 0
    sheet_height_px: int = 0
    sheet_px_per_mm: float | None = None
    scale_unresolved_reason: str | None = None
    prepared_image_ref: str | None = None
    seed_passport: dict[str, Any] = field(default_factory=dict)
    digitization_type: str | None = None
    label_registry: list[dict[str, Any]] = field(default_factory=list)
    independent_label_registry: list[dict[str, Any]] = field(default_factory=list)
    view_registry: list[ViewEntry] = field(default_factory=list)
    start_packet: dict[str, Any] = field(default_factory=dict)
    zoom_cache: list[dict[str, Any]] = field(default_factory=list)
    builds: list[BuildRecord] = field(default_factory=list)
    current_build_id: str | None = None
    best_build_id: str | None = None
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    operator_questions: list[dict[str, Any]] = field(default_factory=list)
    methods_read: list[str] = field(default_factory=list)
    step_history: list[dict[str, Any]] = field(default_factory=list)
    terminal_action: dict[str, Any] | None = None
    elapsed_prior_s: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    active_engine: Literal["cad_api", "cad_native"] = "cad_api"
    accepted_steps: list[dict[str, Any]] = field(default_factory=list)
    # P8.2: 2D agent state (working CadIR JSON + last verification summaries)
    working_ir_json: dict[str, Any] | None = None
    last_overlay_metrics: dict[str, Any] = field(default_factory=dict)
    last_dimensions_check: dict[str, Any] = field(default_factory=dict)
    last_texts_check: dict[str, Any] = field(default_factory=dict)
    # R4.2 / R4.3: vector source protection and structured run warnings
    is_vector_source: bool = False
    vector_context_notes: str = ""
    baseline_overlay_recall: float | None = None
    run_warnings: list[str] = field(default_factory=list)
    # R6.1.1: convergence stagnation tracker persisted across checkpoints
    best_verified_score: float = 0.0
    last_score_improvement_step: int = 0
    # Transient runtime-only fields (never serialized to Postgres)
    prepared_png: bytes | None = field(default=None, repr=False)
    cleaned_sheet_png: bytes | None = field(default=None, repr=False)
    candidate_ir: Any | None = field(default=None, repr=False)
    working_ir: Any | None = field(default=None, repr=False)
    native_session_id: str | None = field(default=None, repr=False)
    runtime_builds: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    start_packet_overview_b64: str | None = field(default=None, repr=False)
    session_measurements: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    @property
    def completed_steps(self) -> int:
        return len(self.step_history)

    @property
    def best_so_far(self) -> BuildRecord | None:
        if self.best_build_id:
            for b in self.builds:
                if b.build_id == self.best_build_id and b.ok:
                    return b
        valid = [b for b in self.builds if b.ok]
        if not valid:
            return None
        return max(valid, key=lambda b: (b.deterministic_score, b.step_index))

    def add_warning(self, msg: str) -> None:
        """Record a non-empty deduplicated run warning (capped at 100 entries)."""
        cleaned = str(msg or "").strip()
        if not cleaned or cleaned in self.run_warnings or len(self.run_warnings) >= 100:
            return
        self.run_warnings.append(cleaned)

    def get_build(self, build_id: str | None) -> BuildRecord | None:
        if not build_id:
            return None
        for b in self.builds:
            if b.build_id == build_id:
                return b
        return None

    def register_build(self, record: BuildRecord) -> None:
        self.builds.append(record)
        if record.ok:
            self.current_build_id = record.build_id
            prev_best = self.best_so_far
            if prev_best is None or record.deterministic_score >= prev_best.deterministic_score:
                self.best_build_id = record.build_id

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "generation_id": self.generation_id,
            "mode": self.mode,
            "sheet_width_px": int(self.sheet_width_px),
            "sheet_height_px": int(self.sheet_height_px),
            "sheet_px_per_mm": float(self.sheet_px_per_mm)
            if self.sheet_px_per_mm is not None
            else None,
            "scale_unresolved_reason": self.scale_unresolved_reason,
            "prepared_image_ref": self.prepared_image_ref,
            "seed_passport": dict(self.seed_passport),
            "digitization_type": self.digitization_type,
            "label_registry": list(self.label_registry),
            "independent_label_registry": list(self.independent_label_registry),
            "view_registry": [v.to_dict() for v in self.view_registry],
            "start_packet": dict(self.start_packet),
            "zoom_cache": list(self.zoom_cache),
            "builds": [b.to_dict() for b in self.builds],
            "current_build_id": self.current_build_id,
            "best_build_id": self.best_build_id,
            "assumptions": list(self.assumptions),
            "operator_questions": list(self.operator_questions),
            "methods_read": list(self.methods_read),
            "step_history": list(self.step_history),
            "terminal_action": dict(self.terminal_action) if self.terminal_action else None,
            "elapsed_prior_s": round(float(self.elapsed_prior_s), 2),
            "total_input_tokens": int(self.total_input_tokens),
            "total_output_tokens": int(self.total_output_tokens),
            "active_engine": self.active_engine,
            "accepted_steps": list(self.accepted_steps),
            "working_ir_json": (
                self.working_ir.model_dump(mode="json")
                if self.working_ir is not None and hasattr(self.working_ir, "model_dump")
                else self.working_ir_json
            ),
            "last_overlay_metrics": dict(self.last_overlay_metrics),
            "last_dimensions_check": dict(self.last_dimensions_check),
            "last_texts_check": dict(self.last_texts_check),
            "is_vector_source": bool(self.is_vector_source),
            "vector_context_notes": str(self.vector_context_notes or ""),
            "baseline_overlay_recall": (
                float(self.baseline_overlay_recall)
                if self.baseline_overlay_recall is not None
                else None
            ),
            "run_warnings": list(self.run_warnings),
            "best_verified_score": round(float(self.best_verified_score), 4),
            "last_score_improvement_step": int(self.last_score_improvement_step),
        }

    @classmethod
    def from_state_dict(
        cls,
        data: dict[str, Any],
        *,
        prepared_png: bytes | None = None,
    ) -> CadAgentWorkspace:
        mode = str(data.get("mode") or "3d")
        if mode not in ("3d", "2d"):
            mode = "3d"
        return cls(
            generation_id=str(data.get("generation_id") or ""),
            mode=mode,  # type: ignore[arg-type]
            sheet_width_px=int(data.get("sheet_width_px") or 0),
            sheet_height_px=int(data.get("sheet_height_px") or 0),
            sheet_px_per_mm=(
                float(data["sheet_px_per_mm"]) if data.get("sheet_px_per_mm") is not None else None
            ),
            scale_unresolved_reason=(
                str(data["scale_unresolved_reason"])
                if data.get("scale_unresolved_reason")
                else None
            ),
            prepared_image_ref=str(data["prepared_image_ref"])
            if data.get("prepared_image_ref")
            else None,
            seed_passport=dict(data.get("seed_passport") or {}),
            digitization_type=str(data["digitization_type"])
            if data.get("digitization_type")
            else None,
            label_registry=list(data.get("label_registry") or []),
            independent_label_registry=list(data.get("independent_label_registry") or []),
            view_registry=[
                ViewEntry.from_dict(v)
                for v in (data.get("view_registry") or [])
                if isinstance(v, dict)
            ],
            start_packet=dict(data.get("start_packet") or {})
            if isinstance(data.get("start_packet"), dict)
            else {},
            zoom_cache=[z for z in (data.get("zoom_cache") or []) if isinstance(z, dict)],
            builds=[
                BuildRecord.from_dict(b) for b in (data.get("builds") or []) if isinstance(b, dict)
            ],
            current_build_id=str(data["current_build_id"])
            if data.get("current_build_id")
            else None,
            best_build_id=str(data["best_build_id"]) if data.get("best_build_id") else None,
            assumptions=list(data.get("assumptions") or []),
            operator_questions=list(data.get("operator_questions") or []),
            methods_read=list(data.get("methods_read") or []),
            step_history=list(data.get("step_history") or []),
            terminal_action=dict(data["terminal_action"])
            if isinstance(data.get("terminal_action"), dict)
            else None,
            elapsed_prior_s=float(data.get("elapsed_prior_s") or 0.0),
            total_input_tokens=int(data.get("total_input_tokens") or 0),
            total_output_tokens=int(data.get("total_output_tokens") or 0),
            active_engine="cad_native" if data.get("active_engine") == "cad_native" else "cad_api",
            accepted_steps=list(data.get("accepted_steps") or []),
            working_ir_json=(
                dict(data["working_ir_json"])
                if isinstance(data.get("working_ir_json"), dict)
                else None
            ),
            last_overlay_metrics=dict(data.get("last_overlay_metrics") or {}),
            last_dimensions_check=dict(data.get("last_dimensions_check") or {}),
            last_texts_check=dict(data.get("last_texts_check") or {}),
            is_vector_source=bool(data.get("is_vector_source", False)),
            vector_context_notes=str(data.get("vector_context_notes") or ""),
            baseline_overlay_recall=(
                float(data["baseline_overlay_recall"])
                if data.get("baseline_overlay_recall") is not None
                else None
            ),
            run_warnings=[
                str(w).strip() for w in (data.get("run_warnings") or []) if str(w or "").strip()
            ][:100],
            best_verified_score=float(data.get("best_verified_score") or 0.0),
            last_score_improvement_step=int(data.get("last_score_improvement_step") or 0),
            prepared_png=prepared_png,
        )
