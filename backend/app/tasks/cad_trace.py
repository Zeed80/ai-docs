"""Celery task: vectorize a scanned/photographed drawing into CAD IR + DXF.

The deterministic core of the «Точный чертёж» mode:

    source image → classical preprocess (dewarp/deskew/denoise/CLAHE)
    → binarize (Otsu + speck removal + gap closing)
    → recognize primitives: neural seq2seq arbitrated against CV by
      independent coverage scoring (cad_recognize.verify.arbitrate_recognition) —
      never picked on the model's own confidence
    → OCR text regions → TextEntity annotations (+ excluded from stroking)
    → sheet frame detection → px→mm scale (or SCALE_UNKNOWN)
    → assemble CAD IR → independent coverage verification → validate
    → render PNG/SVG/DXF, store IR revision 0

No diffusion and no LLM anywhere in this path. When a photo is too dirty,
the user first runs the existing diffusion *cleanup* operation and then
vectorizes its result (the composer already supports generation-as-source) —
the two pipelines stay composable instead of entangled.

CPU-only: no GPU lock, no ComfyUI dependency, so it runs in the default
Celery queue and works when the GPU is busy training LoRA.
"""

from __future__ import annotations

import math
import re
import traceback
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog

from app.tasks.async_runner import run_async
from app.tasks.celery_app import celery_app

# ГОСТ 2.104 stamp height in the drafter's paper-space pixels (55 mm × 4 px/mm).
_TITLE_BLOCK_H_MM_PX = 55.0 * 4.0

logger = structlog.get_logger()

# Лимит многоэтапного чтения и бюджет внутри него. Держатся вместе и названы
# один раз: числа стояли в трёх местах, разошлись, и сообщения о таймауте
# называли оператору 480 с при фактическом лимите 800 с.
_READER_TIMEOUT_SECONDS = 800
_READER_BUDGET_SECONDS = 750

_CAD_PROCESS_LOG_VERSION = 1
_CAD_PROCESS_LOG_MAX_EVENTS = 500
_CAD_MODEL_OUTPUT_MAX_ITEMS = 160


def _progress_for_event(
    stage: str,
    status: str,
    details: dict[str, Any],
    current: int,
) -> int:
    """Monotonic user-facing progress derived from durable stage events."""

    explicit = details.pop("_progress_pct", None)
    if explicit is not None:
        try:
            return max(current, min(100, int(explicit)))
        except (TypeError, ValueError):
            pass
    if stage == "pipeline" and status == "started":
        return max(current, 1)
    if stage.startswith("source."):
        return max(current, 3)
    if stage == "pipeline.manifest":
        return max(current, 5)
    if stage == "reader" and status == "started":
        return max(current, 7)
    if stage == "reader" and status == "completed":
        return max(current, 62)
    if stage == "reader.type_gate":
        return max(current, 65)
    if stage == "reader.followup":
        return max(current, 70 if status == "completed" else 66)
    if stage == "normalize.verify":
        return max(current, 76)
    if stage.startswith("solid."):
        return max(current, 82)
    if stage == "kernel.compile":
        return max(current, 90 if status == "completed" else 84)
    if stage == "kernel.verify":
        return max(current, 93)
    if stage.startswith("sheet."):
        return max(current, 96)
    if stage == "pipeline" and status == "completed":
        return 100
    return current


async def _append_cad_process_event(
    gen_uuid: uuid.UUID,
    stage: str,
    status: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> None:
    """Persist one live CAD pipeline event without owning the task session.

    A fresh short session makes every event visible to polling clients even if
    the worker is later killed by a hard/soft time limit.  Observability must
    never be able to fail the drawing itself, hence the best-effort boundary.
    """

    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory

    try:
        factory = _get_session_factory()
        async with factory() as db:
            gen = await db.get(ImageGeneration, gen_uuid)
            if gen is None:
                return
            params = dict(gen.params or {})
            process = dict(params.get("cad_process") or {})
            events = list(process.get("events") or [])
            now = datetime.now(UTC).isoformat()
            sequence = int(events[-1].get("sequence") or 0) + 1 if events else 1
            event_details = dict(details or {})
            model_output = event_details.pop("_model_output", None)
            partial_spec = event_details.pop("_partial_spec", None)
            if isinstance(model_output, dict):
                output_id = f"model-output-{sequence}"
                outputs = list(params.get("cad_model_outputs") or [])
                outputs.append(
                    {
                        "id": output_id,
                        "sequence": sequence,
                        "at": now,
                        "stage": stage,
                        **model_output,
                    }
                )
                params["cad_model_outputs"] = outputs[-_CAD_MODEL_OUTPUT_MAX_ITEMS:]
                event_details["model_output_id"] = output_id
            if isinstance(partial_spec, dict) and partial_spec:
                params["cad_partial_spec"] = partial_spec
                params["cad_partial_spec_sequence"] = sequence
            event = {
                "sequence": sequence,
                "at": now,
                "stage": stage,
                "status": status,
                "message": message,
                "details": event_details,
            }
            # Пять одинаковых `reader.diameter_dimensions / failed` подряд — это
            # не пять фактов, а один, повторённый на каждом проходе консенсуса.
            # В журнале из 141 события такие серии съедали место, в котором
            # надо было искать настоящую причину отказа.
            previous = events[-1] if events else None
            if (
                previous is not None
                and previous.get("stage") == stage
                and previous.get("status") == status
                and previous.get("message") == message
            ):
                previous["repeat"] = int(previous.get("repeat") or 1) + 1
                previous["at"] = now
                # Держим ПОСЛЕДНИЕ детали: у повтора они могут отличаться
                # (другой проход, другой блокер), и терять свежие ради первых
                # значит показывать оператору устаревшее.
                previous["details"] = event_details
            else:
                events.append(event)
            progress_pct = _progress_for_event(
                stage,
                status,
                event_details,
                int(process.get("progress_pct") or 0),
            )
            process.update(
                {
                    "version": _CAD_PROCESS_LOG_VERSION,
                    "status": (
                        "failed"
                        if stage == "pipeline" and status == "failed"
                        else "done"
                        if stage == "pipeline" and status == "completed"
                        else process.get("status", "running")
                    ),
                    "current_stage": stage,
                    "current_status": status,
                    "updated_at": now,
                    "progress_pct": progress_pct,
                    "current_message": message,
                    "events": events[-_CAD_PROCESS_LOG_MAX_EVENTS:],
                }
            )
            process.setdefault("started_at", now)
            params["cad_process"] = process
            gen.params = params
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - telemetry cannot break CAD work
        logger.warning(
            "cad_process_event_store_failed",
            generation_id=str(gen_uuid),
            stage=stage,
            error=str(exc)[:200],
        )


async def _load_cad_partial_spec(gen_uuid: uuid.UUID) -> dict[str, Any]:
    """Load the last committed consensus after an outer reader timeout.

    This snapshot was captured mid-read (``_record``'s ``_partial_spec``,
    e.g. the fragment consensus logged before the whole-sheet fallback even
    started) — never through ``read_spec_best_effort``'s own return path, so
    it never got ``assign_stable_feature_ids``. A timed-out read is common
    enough on a dense multi-view sheet (a live run on detal_126.png hit this
    exact branch) that skipping the id pass here silently starved the native
    EMG builder and every SpecView.features_shown reference downstream of a
    stable id to point at — apply it here, once, idempotently, so a
    timeout-recovered spec is not a second-class read.
    """

    from app.ai.cad_recognize.spec_vectorize import assign_stable_feature_ids
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory

    factory = _get_session_factory()
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        value = (gen.params or {}).get("cad_partial_spec") if gen else None
        return assign_stable_feature_ids(dict(value)) if isinstance(value, dict) else {}


async def _finalize_cad_task_failure(generation_id: str, message: str) -> None:
    """Make an out-of-coroutine Celery failure visible in API and UI."""

    from app.tasks.image_generation import _mark_failed

    gen_uuid = uuid.UUID(generation_id)
    await _append_cad_process_event(
        gen_uuid,
        "pipeline",
        "failed",
        message,
        {"terminal": True},
    )
    await _mark_failed(gen_uuid, message)


# ГОСТ 2.301 sheet sizes (portrait, mm) — landscape is matched by swapping.
_GOST_SHEETS = {
    "A4": (210.0, 297.0),
    "A3": (297.0, 420.0),
    "A2": (420.0, 594.0),
    "A1": (594.0, 841.0),
    "A0": (841.0, 1189.0),
}
_FRAME_LEFT_MARGIN_MM = 20.0
_FRAME_OTHER_MARGIN_MM = 5.0
_FRAME_MIN_AREA_FRACTION = 0.5
_FRAME_ASPECT_TOL = 0.06

# ГОСТ 2.104: основная надпись sits bottom-right — same bottom-15%×right-30%
# convention already used by drawing_cleanup._text_exclusion_boxes and
# drawing_preprocessor._detect_title_block; kept in sync deliberately.
_TITLE_BLOCK_WIDTH_RATIO = 0.30
_TITLE_BLOCK_HEIGHT_RATIO = 0.15
_TITLE_BLOCK_MIN_INK_FRACTION = 0.01


async def _editor_graph_base(
    db: Any, generation_id: str, *, lock: bool = False
) -> tuple[str, Any, bool]:
    """Use the design branch, falling back to the immutable read graph once."""
    from app.services.engineering_model_graph import latest_graph_revision

    source_graph_id = f"image-generation:{generation_id}"
    design_graph_id = f"{source_graph_id}:design"
    design = await latest_graph_revision(db, design_graph_id, lock=lock)
    if design is not None:
        return design_graph_id, design, False
    source = await latest_graph_revision(db, source_graph_id, lock=lock)
    return design_graph_id, source, True


async def _persist_editor_candidate(
    db: Any,
    *,
    generation_id: str,
    spec: dict[str, Any],
    base_candidate: Any,
    updated_candidate: Any,
    base_row: Any,
    pass_id: str,
    idempotency_key: str,
    source_sha256: str | None,
    source_uri: str | None,
    decision_note: str,
    actor_sub: str | None,
    fork_design_branch: bool,
) -> Any:
    """Fork once, then store the human edit as an audited atomic patch."""
    from app.services.engineering_model_graph import persist_feature_tree_revision

    design_graph_id = f"image-generation:{generation_id}:design"
    head = base_row
    if fork_design_branch:
        head = await persist_feature_tree_revision(
            db,
            graph_id=design_graph_id,
            spec=spec,
            candidate=base_candidate,
            producer="system",
            pass_id=f"design-fork:{base_row.graph_id}:r{base_row.revision}",
            idempotency_key=f"design-fork:{generation_id}:{base_row.canonical_sha256}",
            source_sha256=source_sha256,
            source_uri=source_uri,
        )
    return await persist_feature_tree_revision(
        db,
        graph_id=design_graph_id,
        spec=spec,
        candidate=updated_candidate,
        producer="human",
        pass_id=pass_id,
        idempotency_key=idempotency_key,
        source_sha256=source_sha256,
        source_uri=source_uri,
        expected_base_revision=head.revision,
        expected_base_sha256=head.canonical_sha256,
        decision_note=decision_note,
        actor_sub=actor_sub,
    )


def _fallback_spec_for_editor(
    params: dict[str, Any], candidate: Any | None = None
) -> dict[str, Any]:
    """Synthesize a minimal compatibility spec when editing a direct-views or
    prismatic model whose ``gen.params`` lacks a legacy ``spec`` dict.
    """
    existing = params.get("spec_corrected") or params.get("spec")
    if isinstance(existing, dict) and existing:
        return existing
    solid = params.get("solid_3d") if isinstance(params.get("solid_3d"), dict) else {}
    bounds = solid.get("bounds_mm") if isinstance(solid.get("bounds_mm"), dict) else {}
    bx = max(1.0, float(bounds.get("x") or 50.0))
    by = max(1.0, float(bounds.get("y") or 50.0))
    bz = max(1.0, float(bounds.get("z") or 20.0))
    label = str(
        solid.get("label") or (getattr(candidate, "label", None) if candidate else None) or "деталь"
    )
    return {
        "schema_version": 1,
        "part": label,
        "title_block": {"name": label},
        "main_view": {
            "type": "plate",
            "profile": {
                "shape": "rectangle",
                "width_mm": round(bx, 3),
                "height_mm": round(by, 3),
                "thickness_mm": round(bz, 3),
            },
        },
        "views": [
            {"kind": "front", "view_id": "views-front", "relation": "primary"},
            {"kind": "top", "view_id": "views-top"},
            {"kind": "side", "view_id": "views-side"},
        ],
        "unresolved": [],
    }


async def _store_editor_build(
    *,
    factory: Any,
    gen_uuid: Any,
    graph_row: Any,
    solid_result: dict[str, Any],
    spec: dict[str, Any],
    owner_sub: str | None,
) -> None:
    """Publish one graph build as a new, approval-invalidating CAD revision.

    The editor used to replace only ``params.solid_3d``.  CadIR, acceptance
    and the top-level artifact pointers consequently remained on the previous
    revision.  Persisting the sheet through ``cad_ir_store`` makes the graph,
    2D projection and downloadable 3D artifacts advance together.
    """
    from app.ai.cad_ir.schema import CadIR
    from app.ai.cad_validate import validate_ir
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import cad_ir_store

    sheet_ir = solid_result.pop("_sheet_ir", None)
    solid_result.pop("_dimensions", None)
    if not isinstance(sheet_ir, CadIR):
        raise ValueError("CAD build did not return a revision-bound drawing")
    sheet_ir.source.generation_id = str(gen_uuid)
    _overlay_spec_annotations(sheet_ir, spec)
    validate_ir(sheet_ir)
    sheet_ir.digitization_status = "review_required"

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            raise LookupError("not found")
        existing_params = dict(gen.params or {})
        existing_solid = (
            existing_params.get("solid_3d")
            if isinstance(existing_params.get("solid_3d"), dict)
            else {}
        )
        existing_paths = (
            existing_solid.get("paths") if isinstance(existing_solid.get("paths"), dict) else {}
        )
        paths = dict(solid_result.get("paths") or {})
        for immutable_key in ("brep", "overlay"):
            existing_path = existing_paths.get(immutable_key)
            if (
                isinstance(existing_path, str)
                and existing_path
                and (immutable_key == "brep" or not paths.get(immutable_key))
            ):
                paths[immutable_key] = existing_path
        solid_result["paths"] = paths
        ft = solid_result.get("feature_tree")
        if isinstance(ft, dict):
            for feat in ft.get("features") or []:
                if isinstance(feat, dict) and isinstance(feat.get("params"), dict):
                    feat["params"].pop("brep_zlib_b64", None)
        protected_paths = {p for p in paths.values() if isinstance(p, str) and p}
        cad_revision = await cad_ir_store.save_revision(
            db,
            gen,
            sheet_ir,
            origin="editor",
            created_by=owner_sub,
            keep_raster=None,
            thin_px=2,
            thick_px=4,
            draw_text=True,
            preserve_paths=protected_paths,
        )
        cad_revision.engineering_graph_revision_id = graph_row.id
        params = existing_params
        for key in (
            "full_check_revision",
            "full_check_status",
            "full_check_source_comparison",
        ):
            params.pop(key, None)
        for kind in ("step", "iges", "stl", "topology"):
            path = paths.get(kind)
            if path:
                params[f"{kind}_path"] = path
        params.update(
            {
                "cad_artifact_revision": cad_revision.revision,
                "cad_edit_context": {
                    "mode": "design",
                    "source_graph_id": f"image-generation:{gen_uuid}",
                    "design_graph_id": graph_row.graph_id,
                },
                "solid_3d": solid_result,
                "engineering_model_graph": {
                    "revision_id": str(graph_row.id),
                    "graph_id": graph_row.graph_id,
                    "revision": graph_row.revision,
                    "canonical_sha256": graph_row.canonical_sha256,
                },
            }
        )
        gen.params = params
        gen.status = ImageGenStatus.done
        await db.commit()


@celery_app.task(
    bind=True,
    name="cad_trace.rebuild_from_spec",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def rebuild_from_spec(
    self,
    generation_id: str,
    correction_event_id: str | None = None,
) -> dict:
    """Rebuild the part and its sheet from the CORRECTED spec — no model runs.

    Reading a sheet costs minutes of GPU and is where the mistakes come from;
    building from a complete reading is deterministic and cheap. Once a person
    has fixed a dimension, re-reading the drawing would be both slower and
    worse — it might come back with a different mistake. So this path starts
    from the stored spec and never looks at the image again.
    """
    return run_async(_rebuild_from_spec(generation_id, correction_event_id))


async def _rebuild_from_spec(
    generation_id: str,
    correction_event_id: str | None = None,
    *,
    revision_origin: str = "human",
    reading_source: str | None = None,
) -> dict:
    import uuid as _uuid

    from app.ai.cad_ir.schema import ValidationIssueIR
    from app.ai.cad_validate import validate_ir
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import cad_ir_store

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
    current_correction_event_id = params.get("spec_correction_event_id")
    if correction_event_id is not None and current_correction_event_id != correction_event_id:
        return {
            "ok": True,
            "superseded": True,
            "generation_id": generation_id,
            "correction_event_id": correction_event_id,
        }
    spec = params.get("spec_corrected") or params.get("spec")
    if not spec:
        return {"error": "нет сохранённой спецификации для пересборки"}

    from app.ai.cad_recognize.spec_assumptions import apply_assumptions

    spec, assumptions = apply_assumptions(_revalidated_spec(spec))
    from app.ai.cad_dimension_graph import build_dimension_graph

    dimension_graph = build_dimension_graph(spec)
    if dimension_graph["errors"]:
        spec = {
            **spec,
            "unresolved": list(
                dict.fromkeys(
                    [
                        *(spec.get("unresolved") or []),
                        *dimension_graph["errors"],
                    ]
                )
            ),
        }
    sheet_format = str(params.get("sheet_format") or "").upper() or None
    landscape = str(params.get("sheet_orientation") or "landscape").lower() != "portrait"
    engineering_graph = None
    engineering_graph_row = None
    engineering_graph_ref = None
    from app.config import settings as _settings

    if _settings.emg_enabled_for("mechanical"):
        import hashlib
        import json

        from app.ai.cad_solid import feature_tree_from_spec
        from app.services.engineering_model_graph import (
            load_graph,
            persist_feature_tree_revision,
        )

        rebuild_candidate = feature_tree_from_spec(spec)
        if rebuild_candidate is not None:
            patch_digest = hashlib.sha256(
                json.dumps(
                    {
                        "spec": spec,
                        "candidate": rebuild_candidate.model_dump(mode="json"),
                        "human": bool(params.get("spec_corrected")),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            patch_key = (
                f"spec-correction:{generation_id}:{correction_event_id}"
                if correction_event_id is not None
                else f"spec-rebuild:{generation_id}:{patch_digest}"
            )
            async with factory() as db:
                engineering_graph_row = await persist_feature_tree_revision(
                    db,
                    graph_id=f"image-generation:{generation_id}",
                    spec=spec,
                    candidate=rebuild_candidate,
                    producer="human" if params.get("spec_corrected") else "system",
                    pass_id=(
                        f"spec-correction:{correction_event_id}"
                        if correction_event_id is not None
                        else f"spec-rebuild:{generation_id}"
                    ),
                    idempotency_key=patch_key,
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                )
                engineering_graph = load_graph(engineering_graph_row)
                engineering_graph_ref = {
                    "revision_id": str(engineering_graph_row.id),
                    "graph_id": engineering_graph_row.graph_id,
                    "revision": engineering_graph_row.revision,
                    "canonical_sha256": engineering_graph_row.canonical_sha256,
                }
                await db.commit()
    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=sheet_format,
        landscape=landscape,
        # A plain retry must not bypass the raster evidence gate.  A stored
        # human correction is the explicit review action that may replace
        # missing model evidence for the corrected candidate.
        require_source_evidence=not bool(params.get("spec_corrected")),
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=engineering_graph,
    )
    if not solid_result or not solid_result.get("built"):
        return {
            "error": (solid_result or {}).get("error") or "деталь не собралась",
            "built": False,
        }
    from app.ai.cad_source_projection import evaluate_source_projection

    solid_result["source_projection_verification"] = evaluate_source_projection(
        spec, params.get("spec_crosscheck") or {}, solid_result
    )
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if engineering_graph is not None and (
        result_graph is None or result_graph.canonical_sha256 != engineering_graph.canonical_sha256
    ):
        return {"error": "CAD build returned a different EMG revision", "built": False}
    spec_ir = solid_result.pop("_sheet_ir", None)
    if spec_ir is None:
        return {"error": "CAD-ядро не построило лист", "built": False}
    spec_ir.source.generation_id = generation_id
    _overlay_spec_annotations(spec_ir, spec)
    dim_check = _unplaced_callouts(solid_result, spec)
    solid_result.pop("_dimensions", None)
    validate_ir(spec_ir)
    if dim_check.get("status") != "ok":
        spec_ir.validation.issues.append(
            ValidationIssueIR(
                code="SPEC_CALLOUTS_UNPLACED",
                severity="error",
                level=2,
                message_ru=(
                    "Не все геометрические размеры исходника размещены: "
                    + ", ".join(dim_check.get("unplaced") or [])
                ),
                fix_hint="Добавьте нужный вид/сечение или исправьте связь размера с feature",
            )
        )
    for assumption in assumptions:
        spec_ir.validation.issues.append(
            ValidationIssueIR(
                code=(
                    "SPEC_VALUE_DERIVED" if assumption.origin == "derived" else "SPEC_VALUE_ASSUMED"
                ),
                severity="warn",
                level=3,
                message_ru=(
                    f"{assumption.path}.{assumption.field} = "
                    f"{assumption.value:g} мм — {assumption.rule}"
                ),
                fix_hint="Проверьте по исходному листу и поправьте в редакторе",
            )
        )
    spec_ir.digitization_status = "review_required"

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        if (
            correction_event_id is not None
            and (gen.params or {}).get("spec_correction_event_id") != correction_event_id
        ):
            return {
                "ok": True,
                "superseded": True,
                "generation_id": generation_id,
                "correction_event_id": correction_event_id,
            }
        prev_overlay = (((gen.params or {}).get("solid_3d") or {}).get("paths") or {}).get(
            "overlay"
        )
        if prev_overlay and not (solid_result.get("paths") or {}).get("overlay"):
            solid_result = {
                **solid_result,
                "paths": {**(solid_result.get("paths") or {}), "overlay": prev_overlay},
            }
        gen.params = _json_sanitize(
            {
                **(gen.params or {}),
                "spec": spec,
                "cad_reading": {
                    "spec": spec,
                    "unresolved": list(spec.get("unresolved") or []),
                    "assumptions": [item.as_dict() for item in assumptions],
                    "dimension_graph": dimension_graph,
                    "source": reading_source
                    or ("human_correction" if params.get("spec_corrected") else "stored_read"),
                },
                "spec_dimension_check": dim_check,
                "dimension_graph": dimension_graph,
                "spec_assumptions": [item.as_dict() for item in assumptions],
                "solid_input": solid_result.get("kernel_input"),
                "solid_3d": solid_result,
                "rebuilt_from_spec": True,
                **(
                    {"engineering_model_graph": engineering_graph_ref}
                    if engineering_graph_ref is not None
                    else {}
                ),
            }
        )
        # A rebuild is a new REVISION, never an overwrite: the reader's own
        # attempt and the corrected one are both part of the record.
        rebuild_paths = dict(solid_result.get("paths") or {})
        protected_paths = {p for p in rebuild_paths.values() if isinstance(p, str) and p}
        cad_revision = await cad_ir_store.save_revision(
            db,
            gen,
            spec_ir,
            origin=revision_origin,
            created_by=owner_sub,
            keep_raster=None,
            thin_px=2,
            thick_px=4,
            draw_text=True,
            preserve_paths=protected_paths,
        )
        if engineering_graph_row is not None:
            cad_revision.engineering_graph_revision_id = engineering_graph_row.id
        post_params = dict(gen.params or {})
        for kind in ("step", "iges", "stl", "topology"):
            if rebuild_paths.get(kind):
                post_params[f"{kind}_path"] = rebuild_paths[kind]
        gen.params = _json_sanitize(post_params)
        gen.status = ImageGenStatus.done
        await db.commit()
    return {
        "ok": True,
        "generation_id": generation_id,
        "correction_event_id": correction_event_id,
        "entities": len(spec_ir.entities),
        "assumptions": len(assumptions),
    }


@celery_app.task(
    bind=True,
    name="cad_trace.add_feature_to_graph",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def add_feature_to_graph(
    self,
    generation_id: str,
    feature_kind: str,
    feature_params: dict,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    """Ф2 нового CAD-редактора (/root/.claude/plans/starry-mapping-hippo.md):
    add one human-authored BuildOperation on top of the graph's CURRENT
    state and recompile immediately.

    Deliberately NOT built on _rebuild_from_spec: that path always derives
    its candidate fresh from ``feature_tree_from_spec(spec)`` (see its own
    call above) — correct for "the drawing was misread, re-derive from the
    corrected numbers", but wrong here, since a feature added in the editor
    has no representation in ``spec`` at all and would be silently dropped
    on the very next spec-triggered rebuild. This task instead starts from
    ``feature_tree_from_graph`` — the graph's own current truth, corrections
    already included — appends one Feature3D, and seals+recompiles from
    that, exactly mirroring the old Cad3dPanel add-feature endpoint's
    Feature3D construction (_append_human_features in image_generation.py)
    but through the graph instead of the abandoned 2D-IR candidate index.
    """
    return run_async(
        _add_feature_to_graph(
            generation_id,
            feature_kind,
            feature_params,
            note,
            idempotency_key,
            actor_sub,
            expected_base_revision,
            expected_base_sha256,
        )
    )


async def _add_feature_to_graph(
    generation_id: str,
    feature_kind: str,
    feature_params: dict,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    import uuid as _uuid

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.ai.cad_ir.feature_tree import Feature3D, ParamProvenance
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph, persist_feature_tree_revision

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
        graph_id, latest_row, fork_design_branch = await _editor_graph_base(
            db, generation_id, lock=True
        )
    if latest_row is None:
        return {"error": "EngineeringModelGraph ещё не создан для этой генерации"}
    if (expected_base_revision is not None and latest_row.revision != expected_base_revision) or (
        expected_base_sha256 is not None and latest_row.canonical_sha256 != expected_base_sha256
    ):
        return {"error": "stale_graph_revision"}
    graph = load_graph(latest_row)
    base_candidate = feature_tree_from_graph(graph, target_id="preview")
    if base_candidate is None:
        return {"error": "не удалось прочитать текущее дерево построения из графа"}
    spec = _fallback_spec_for_editor(params, base_candidate)

    params_clean = dict(feature_params)
    raw_body_index = params_clean.pop("body_index", None)
    if feature_kind in ("extrude", "revolve", "loft", "sweep", "brep"):
        existing_bodies = {int(f.body_index) for f in base_candidate.features}
        target_body_index = (
            int(raw_body_index)
            if raw_body_index is not None and int(raw_body_index) not in existing_bodies
            else (max(existing_bodies) + 1 if existing_bodies else 0)
        )
    else:
        target_body_index = int(raw_body_index) if raw_body_index is not None else 0

    new_feature = Feature3D(
        kind=feature_kind,
        body_index=target_body_index,
        source_entity_ids=[],
        params=params_clean,
        param_provenance={
            key: ParamProvenance(origin="human", detail="добавлено человеком в CAD-редакторе")
            for key in params_clean
        },
        confidence=1.0,
    )
    updated_candidate = base_candidate.model_copy(deep=True)
    if feature_kind in (
        "extrude",
        "revolve",
        "loft",
        "sweep",
        "brep",
        "boolean",
        "fillet",
        "chamfer",
        "shell",
        "hole",
    ):
        updated_candidate.features.append(new_feature)
    else:
        insert_at = next(
            (
                index
                for index, feature in enumerate(updated_candidate.features)
                if feature.kind == "hole" and int(feature.body_index) == target_body_index
            ),
            len(updated_candidate.features),
        )
        updated_candidate.features.insert(insert_at, new_feature)
    updated_candidate.label = f"{updated_candidate.label}; добавлена операция: {feature_kind}"

    async with factory() as db:
        engineering_graph_row = await _persist_editor_candidate(
            db,
            generation_id=generation_id,
            spec=spec,
            base_candidate=base_candidate,
            updated_candidate=updated_candidate,
            base_row=latest_row,
            pass_id=f"human-add-feature:{feature_kind}",
            idempotency_key=idempotency_key,
            source_sha256=params.get("normalized_source_sha256"),
            source_uri=params.get("normalized_source_path"),
            decision_note=note,
            actor_sub=actor_sub,
            fork_design_branch=fork_design_branch,
        )
        engineering_graph = load_graph(engineering_graph_row)
        await db.commit()

    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=not bool(params.get("spec_corrected")),
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=engineering_graph,
        # A human-added feature is EXPECTED to grow the envelope/volume past
        # the read profile (a boss on the end face; any additive geometry) —
        # verify_solid_against_spec's length/diameter/volume-above-profile
        # checks assume the opposite and would reject every legitimate
        # addition. Topology and feature_complete still gate.
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        error_message = (solid_result or {}).get("error") or "деталь не собралась"
        # Фаза 6 (/root/.claude/plans/starry-mapping-hippo.md): a failed
        # add-feature attempt must never become the graph's permanent
        # "latest" revision — before this fix, latest_graph_revision (which
        # EVERY graph read resolves against, not gen.params) kept loading
        # this broken revision as the base for every subsequent operation,
        # requiring a manual docker-exec cleanup script 3+ times this
        # session. base_candidate is exactly the state before this attempt
        # (updated_candidate = base_candidate + the one feature that just
        # failed to build) — re-persisting it as a fresh revision restores
        # "latest" to last-known-good. The failure itself is still fully
        # surfaced via `error` below; only the graph's own bookkeeping heals.
        async with factory() as db:
            try:
                rollback_row = await persist_feature_tree_revision(
                    db,
                    graph_id=graph_id,
                    spec=spec,
                    candidate=base_candidate,
                    producer="human",
                    pass_id=f"human-add-feature-rollback:{feature_kind}",
                    idempotency_key=f"{idempotency_key}:rollback",
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                )
                # The rollback revision's CONTENT is identical to whatever
                # gen.params.solid_3d was already built from — only the
                # revision number moved. Point gen.params at it too, or
                # "latest" (rollback_row) and "current" (gen.params) stay
                # out of sync exactly like the original bug, just one
                # level removed: the next add/remove would see the tree's
                # own operation_id prefix as "stale" against the new
                # latest and be refused for no real reason.
                gen_for_rollback = await db.get(ImageGeneration, gen_uuid)
                if gen_for_rollback is not None:
                    current_emg = dict(
                        (gen_for_rollback.params or {}).get("engineering_model_graph") or {}
                    )
                    if current_emg:
                        gen_for_rollback.params = {
                            **(gen_for_rollback.params or {}),
                            "engineering_model_graph": {
                                **current_emg,
                                "revision_id": str(rollback_row.id),
                                "revision": rollback_row.revision,
                                "canonical_sha256": rollback_row.canonical_sha256,
                            },
                        }
                await db.commit()
            except Exception:
                # Best-effort: the original build error is the one that
                # matters to the caller — a failed rollback (e.g. a genuine
                # idempotency collision) must not mask it.
                pass
        return {"error": error_message, "built": False}
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if result_graph is None or result_graph.canonical_sha256 != engineering_graph.canonical_sha256:
        return {"error": "CAD build returned a different EMG revision", "built": False}
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=engineering_graph_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {
        "ok": True,
        "generation_id": generation_id,
        "feature_kind": feature_kind,
        "note": note,
    }


def _parse_operation_id(operation_id: str) -> tuple[str | None, int]:
    """Parse ``operation:{prefix}:{index:04d}`` (r1+) or ``operation:{index}`` (r0).

    Raises ``ValueError`` on anything else — never guesses an index from a
    malformed id.
    """
    parts = operation_id.split(":")
    if len(parts) == 2 and parts[0] == "operation" and parts[1].isdigit():
        return None, int(parts[1])
    if len(parts) == 3 and parts[0] == "operation" and parts[2].isdigit():
        return parts[1], int(parts[2])
    raise ValueError(f"неверный формат id операции: {operation_id!r}")


@celery_app.task(
    bind=True,
    name="cad_trace.rebuild_from_graph",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def rebuild_from_graph(self, generation_id: str, actor_sub: str | None = None) -> dict:
    """Recompile 3D B-Rep solid and 2D ESKD sheet directly from the active EMG
    revision (preserving ``:design`` branch edits and direct-views operations).
    """
    return run_async(_rebuild_from_graph(generation_id, actor_sub))


async def _rebuild_from_graph(generation_id: str, actor_sub: str | None = None) -> dict:
    import uuid as _uuid

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = actor_sub or gen.owner_sub
        _graph_id, latest_row, _fork = await _editor_graph_base(db, generation_id, lock=False)
    if latest_row is None:
        return {"error": "EngineeringModelGraph ещё не создан для этой генерации"}
    graph = load_graph(latest_row)
    candidate = feature_tree_from_graph(graph, target_id="preview")
    if candidate is None or not candidate.features:
        return {"error": "В графе нет операций построения"}
    spec = _fallback_spec_for_editor(params, candidate)
    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=False,
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=graph,
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        return {
            "error": (solid_result or {}).get("error") or "деталь не собралась",
            "built": False,
        }
    solid_result.pop("_engineering_model_graph", None)
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=latest_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {"ok": True, "generation_id": generation_id, "revision": latest_row.revision}


@celery_app.task(
    bind=True,
    name="cad_trace.update_operation_in_graph",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def update_operation_in_graph(
    self,
    generation_id: str,
    operation_id: str,
    updated_params: dict,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    """Update parameters of any BuildOperation in the active EMG and recompile."""
    return run_async(
        _update_operation_in_graph(
            generation_id,
            operation_id,
            updated_params,
            note,
            idempotency_key,
            actor_sub,
            expected_base_revision,
            expected_base_sha256,
        )
    )


async def _rebuild_native_brep_from_steps(
    candidate: Any,
    *,
    generation_id: str,
    owner_sub: str | None,
) -> tuple[bool, str]:
    """Re-execute ordered `brep_step` fragments via cad-freecad-runner and update `brep_ref` (P7.1)."""
    import hashlib

    from app.ai.cad_ir.feature_tree import ParamProvenance
    from app.ai.cad_native.steps import execute_native_steps_in_session
    from app.storage import upload_file

    brep_feat = next((f for f in candidate.features if f.kind == "brep"), None)
    step_feats = [f for f in candidate.features if f.kind == "brep_step"]
    if brep_feat is None or not step_feats:
        return False, "в графе отсутствует базовое тело brep или шаги brep_step"

    ordered_steps = [
        (
            str((f.params or {}).get("step_name") or f"step_{idx + 1}"),
            str((f.params or {}).get("code_fragment") or ""),
        )
        for idx, f in enumerate(step_feats)
    ]
    steps_res = await execute_native_steps_in_session(ordered_steps)
    if not steps_res.ok or steps_res.run_res is None or not steps_res.run_res.brep_bytes:
        return False, str(steps_res.error or "не удалось пересобрать шаги cad_native")

    raw_brep = steps_res.run_res.brep_bytes
    sha = hashlib.sha256(raw_brep).hexdigest()
    brep_path = f"image-gen/{owner_sub or 'shared'}/{generation_id}_step_{sha[:16]}.brep"
    upload_file(raw_brep, brep_path, "application/octet-stream")

    brep_feat.params.pop("brep_zlib_b64", None)
    brep_feat.params["brep_ref"] = {"path": brep_path, "sha256": sha}
    brep_feat.params["measurements"] = dict(steps_res.run_res.measurements or {})
    brep_feat.param_provenance["brep_ref"] = ParamProvenance(
        origin="human", detail="пересобрано через cad-freecad-runner из шагов brep_step"
    )
    for idx, (feat, rec) in enumerate(zip(step_feats, steps_res.steps, strict=False)):
        feat.params["step_index"] = idx
        feat.params["step_name"] = rec.step_name
        if rec.volume_after_mm3 is not None:
            feat.params["volume_after_mm3"] = rec.volume_after_mm3
        if rec.volume_delta_mm3 is not None:
            feat.params["volume_delta_mm3"] = rec.volume_delta_mm3
    return True, ""


async def _update_operation_in_graph(
    generation_id: str,
    operation_id: str,
    updated_params: dict[str, Any],
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    import uuid as _uuid

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.ai.cad_ir.feature_tree import ParamProvenance
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph, persist_feature_tree_revision

    try:
        prefix, index = _parse_operation_id(operation_id)
    except ValueError as exc:
        return {"error": str(exc)}

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
        graph_id, latest_row, fork_design_branch = await _editor_graph_base(
            db, generation_id, lock=True
        )
    if latest_row is None:
        return {"error": "EngineeringModelGraph ещё не создан для этой генерации"}
    if (expected_base_revision is not None and latest_row.revision != expected_base_revision) or (
        expected_base_sha256 is not None and latest_row.canonical_sha256 != expected_base_sha256
    ):
        return {"error": "stale_graph_revision"}
    graph = load_graph(latest_row)
    if prefix is not None and prefix != f"r{graph.revision}":
        return {
            "error": (
                "Дерево построения устарело (граф изменился с момента открытия) "
                "— обновите страницу и повторите."
            )
        }
    base_candidate = feature_tree_from_graph(graph, target_id="preview")
    if base_candidate is None:
        return {"error": "не удалось прочитать текущее дерево построения из графа"}
    if not (0 <= index < len(base_candidate.features)):
        return {"error": f"операция {operation_id} не найдена в текущем дереве"}
    spec = _fallback_spec_for_editor(params, base_candidate)

    updated_candidate = base_candidate.model_copy(deep=True)
    target = updated_candidate.features[index]
    clean_updates = dict(updated_params or {})
    if "body_index" in clean_updates and clean_updates["body_index"] is not None:
        target.body_index = int(clean_updates.pop("body_index"))
    for key, val in clean_updates.items():
        if val is None:
            target.params.pop(key, None)
            target.param_provenance.pop(key, None)
        else:
            target.params[key] = val
            target.param_provenance[key] = ParamProvenance(
                origin="human", detail="изменено инженером в 3D-редакторе"
            )
    updated_candidate.label = f"{updated_candidate.label}; правка {target.kind}"
    if target.kind == "brep_step":
        ok_rb, err_rb = await _rebuild_native_brep_from_steps(
            updated_candidate, generation_id=generation_id, owner_sub=owner_sub
        )
        if not ok_rb:
            return {"error": f"Ошибка пересборки шагов cad_native: {err_rb}", "built": False}

    async with factory() as db:
        engineering_graph_row = await _persist_editor_candidate(
            db,
            generation_id=generation_id,
            spec=spec,
            base_candidate=base_candidate,
            updated_candidate=updated_candidate,
            base_row=latest_row,
            pass_id=f"human-update-feature:{target.kind}",
            idempotency_key=idempotency_key,
            source_sha256=params.get("normalized_source_sha256"),
            source_uri=params.get("normalized_source_path"),
            decision_note=note or f"Правка параметров операции {target.kind} в 3D-редакторе",
            actor_sub=actor_sub,
            fork_design_branch=fork_design_branch,
        )
        engineering_graph = load_graph(engineering_graph_row)
        await db.commit()

    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=False,
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=engineering_graph,
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        error_message = (solid_result or {}).get("error") or "деталь не собралась"
        async with factory() as db:
            try:
                rollback_row = await persist_feature_tree_revision(
                    db,
                    graph_id=graph_id,
                    spec=spec,
                    candidate=base_candidate,
                    producer="human",
                    pass_id=f"human-update-feature-rollback:{target.kind}",
                    idempotency_key=f"{idempotency_key}:rollback",
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                )
                gen_for_rollback = await db.get(ImageGeneration, gen_uuid)
                if gen_for_rollback is not None:
                    current_emg = dict(
                        (gen_for_rollback.params or {}).get("engineering_model_graph") or {}
                    )
                    if current_emg:
                        gen_for_rollback.params = {
                            **(gen_for_rollback.params or {}),
                            "engineering_model_graph": {
                                **current_emg,
                                "revision_id": str(rollback_row.id),
                                "revision": rollback_row.revision,
                                "canonical_sha256": rollback_row.canonical_sha256,
                            },
                        }
                await db.commit()
            except Exception:
                pass
        return {"error": error_message, "built": False}
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if result_graph is None or result_graph.canonical_sha256 != engineering_graph.canonical_sha256:
        return {"error": "CAD build returned a different EMG revision", "built": False}
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=engineering_graph_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {
        "ok": True,
        "generation_id": generation_id,
        "operation_id": operation_id,
        "feature_kind": target.kind,
    }


@celery_app.task(
    bind=True,
    name="cad_trace.remove_feature_from_graph",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def remove_feature_from_graph(
    self,
    generation_id: str,
    operation_id: str,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    """Фаза 6 нового CAD-редактора: remove ONE BuildOperation from the
    graph's current state and recompile. Mirrors add_feature_to_graph in
    shape (feature_tree_from_graph + persist_feature_tree_revision +
    _build_spec_solid, all reused unchanged) — the removal mechanism
    itself (a corrected candidate.features list superseding the old
    operation.kind assertions) already existed in feature_tree_revision_
    patch; this is the first endpoint to expose it as a single, targeted
    "remove this one operation" action instead of "resubmit the whole
    document" (see the plan's own note on this — it's the exact operation
    every manual cleanup script this session performed by hand).
    """
    return run_async(
        _remove_feature_from_graph(
            generation_id,
            operation_id,
            note,
            idempotency_key,
            actor_sub,
            expected_base_revision,
            expected_base_sha256,
        )
    )


async def _remove_feature_from_graph(
    generation_id: str,
    operation_id: str,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    import uuid as _uuid

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph, persist_feature_tree_revision

    try:
        prefix, index = _parse_operation_id(operation_id)
    except ValueError as exc:
        return {"error": str(exc)}

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
        graph_id, latest_row, fork_design_branch = await _editor_graph_base(
            db, generation_id, lock=True
        )
    if latest_row is None:
        return {"error": "EngineeringModelGraph ещё не создан для этой генерации"}
    if (expected_base_revision is not None and latest_row.revision != expected_base_revision) or (
        expected_base_sha256 is not None and latest_row.canonical_sha256 != expected_base_sha256
    ):
        return {"error": "stale_graph_revision"}
    graph = load_graph(latest_row)
    # feature_tree_revision_patch stamps EVERY operation node with a fresh
    # prefix "r{graph.revision+1}" on every single persist (cad_emg_compat.py)
    # — so an operation_id's own prefix always equals the revision that
    # created it, which for the graph we just loaded as "latest" is exactly
    # f"r{graph.revision}". A mismatch means the graph moved on since the
    # tree the user is looking at was last loaded (a concurrent edit) —
    # refuse rather than delete the wrong feature by coincidental index
    # collision.
    expected_prefix = f"r{graph.revision}"
    if prefix is not None and prefix != expected_prefix:
        return {
            "error": (
                "Дерево построения устарело (граф изменился с момента открытия) "
                "— обновите страницу и повторите."
            )
        }
    base_candidate = feature_tree_from_graph(graph, target_id="preview")
    if base_candidate is None:
        return {"error": "не удалось прочитать текущее дерево построения из графа"}
    spec = _fallback_spec_for_editor(params, base_candidate)
    if not (0 <= index < len(base_candidate.features)):
        return {"error": f"операция {operation_id} не найдена в текущем дереве"}

    updated_candidate = base_candidate.model_copy(deep=True)
    removed = updated_candidate.features.pop(index)
    updated_candidate.label = f"{updated_candidate.label}; удалена операция: {removed.kind}"
    if removed.kind == "brep_step":
        remaining_steps = [f for f in updated_candidate.features if f.kind == "brep_step"]
        if not remaining_steps:
            return {
                "error": "Нельзя удалить единственный шаг построения cad_native",
                "built": False,
            }
        ok_rb, err_rb = await _rebuild_native_brep_from_steps(
            updated_candidate, generation_id=generation_id, owner_sub=owner_sub
        )
        if not ok_rb:
            return {"error": f"Ошибка пересборки шагов cad_native: {err_rb}", "built": False}

    async with factory() as db:
        engineering_graph_row = await _persist_editor_candidate(
            db,
            generation_id=generation_id,
            spec=spec,
            base_candidate=base_candidate,
            updated_candidate=updated_candidate,
            base_row=latest_row,
            pass_id=f"human-remove-feature:{removed.kind}",
            idempotency_key=idempotency_key,
            source_sha256=params.get("normalized_source_sha256"),
            source_uri=params.get("normalized_source_path"),
            decision_note=note,
            actor_sub=actor_sub,
            fork_design_branch=fork_design_branch,
        )
        engineering_graph = load_graph(engineering_graph_row)
        await db.commit()

    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=not bool(params.get("spec_corrected")),
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=engineering_graph,
        # Same reasoning as add_feature_to_graph: removal is a corrective
        # action, not a fresh read — the envelope/volume-vs-profile checks
        # don't apply here either way. Topology/feature_complete still gate.
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        error_message = (solid_result or {}).get(
            "error"
        ) or "деталь не собралась после удаления операции"
        # Same auto-rollback principle as add_feature_to_graph's own failure
        # branch: a delete that leaves the model unbuildable (e.g. removing
        # geometry a later fillet's edge_key depended on) must not become
        # "latest" either — restore the pre-delete state.
        async with factory() as db:
            try:
                rollback_row = await persist_feature_tree_revision(
                    db,
                    graph_id=graph_id,
                    spec=spec,
                    candidate=base_candidate,
                    producer="human",
                    pass_id=f"human-remove-feature-rollback:{removed.kind}",
                    idempotency_key=f"{idempotency_key}:rollback",
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                )
                # Same reasoning as add_feature_to_graph's own rollback: keep
                # gen.params's "current" pointer in sync with "latest", or
                # the next add/remove sees a falsely-stale operation_id
                # prefix and gets refused for no real reason.
                gen_for_rollback = await db.get(ImageGeneration, gen_uuid)
                if gen_for_rollback is not None:
                    current_emg = dict(
                        (gen_for_rollback.params or {}).get("engineering_model_graph") or {}
                    )
                    if current_emg:
                        gen_for_rollback.params = {
                            **(gen_for_rollback.params or {}),
                            "engineering_model_graph": {
                                **current_emg,
                                "revision_id": str(rollback_row.id),
                                "revision": rollback_row.revision,
                                "canonical_sha256": rollback_row.canonical_sha256,
                            },
                        }
                await db.commit()
            except Exception:
                pass
        return {"error": error_message, "built": False}
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if result_graph is None or result_graph.canonical_sha256 != engineering_graph.canonical_sha256:
        return {"error": "CAD build returned a different EMG revision", "built": False}
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=engineering_graph_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {
        "ok": True,
        "generation_id": generation_id,
        "removed_kind": removed.kind,
        "note": note,
    }


def _pattern_offsets(pattern: dict, base_x: float, base_y: float) -> list[tuple[float, float]]:
    """Фаза 8: N (x, y) centres for one patterned feature — i=0 is always
    exactly the original position, matching the convention every real CAD
    tool uses ("the original IS the first instance", not a separate,
    un-patterned leftover). Pure arithmetic, no kernel/FreeCAD involved —
    this is the whole "backend-only pre-expansion" idea: the kernel never
    learns a pattern exists, only N ordinary features.
    """
    kind = pattern.get("kind")
    count = int(pattern["count"])
    if kind == "linear":
        dx, dy = float(pattern["dx_mm"]), float(pattern["dy_mm"])
        return [(base_x + i * dx, base_y + i * dy) for i in range(count)]
    if kind == "circular":
        cx, cy = float(pattern.get("center_x_mm") or 0.0), float(pattern.get("center_y_mm") or 0.0)
        total = float(pattern.get("total_angle_deg") or 360.0)
        step = math.radians(total / count)
        rel_x, rel_y = base_x - cx, base_y - cy
        offsets = []
        for i in range(count):
            angle = i * step
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            offsets.append(
                (
                    cx + rel_x * cos_a - rel_y * sin_a,
                    cy + rel_x * sin_a + rel_y * cos_a,
                )
            )
        return offsets
    raise ValueError(f"неизвестный вид массива: {kind!r}")


@celery_app.task(
    bind=True,
    name="cad_trace.pattern_feature_in_graph",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def pattern_feature_in_graph(
    self,
    generation_id: str,
    operation_id: str,
    pattern: dict,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    """Фаза 8 нового CAD-редактора: replace ONE existing BuildOperation with
    N patterned copies (linear or circular), offsetting center_x_mm/
    center_y_mm. Mirrors remove_feature_from_graph's own shape exactly —
    same operation_id parsing, same prefix-staleness guard, same auto-
    rollback-on-failed-build. The only new arithmetic is _pattern_offsets
    above; everything else (persist/build/rollback) is the established
    pattern from Ф6/Ф2, reused unchanged."""
    return run_async(
        _pattern_feature_in_graph(
            generation_id,
            operation_id,
            pattern,
            note,
            idempotency_key,
            actor_sub,
            expected_base_revision,
            expected_base_sha256,
        )
    )


async def _pattern_feature_in_graph(
    generation_id: str,
    operation_id: str,
    pattern: dict,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    import uuid as _uuid

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.ai.cad_ir.feature_tree import Feature3D, ParamProvenance
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph, persist_feature_tree_revision

    try:
        prefix, index = _parse_operation_id(operation_id)
    except ValueError as exc:
        return {"error": str(exc)}

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
        graph_id, latest_row, fork_design_branch = await _editor_graph_base(
            db, generation_id, lock=True
        )
    if latest_row is None:
        return {"error": "EngineeringModelGraph ещё не создан для этой генерации"}
    if (expected_base_revision is not None and latest_row.revision != expected_base_revision) or (
        expected_base_sha256 is not None and latest_row.canonical_sha256 != expected_base_sha256
    ):
        return {"error": "stale_graph_revision"}
    graph = load_graph(latest_row)
    expected_prefix = f"r{graph.revision}"
    if prefix is not None and prefix != expected_prefix:
        return {
            "error": (
                "Дерево построения устарело (граф изменился с момента открытия) "
                "— обновите страницу и повторите."
            )
        }
    base_candidate = feature_tree_from_graph(graph, target_id="preview")
    if base_candidate is None:
        return {"error": "не удалось прочитать текущее дерево построения из графа"}
    spec = _fallback_spec_for_editor(params, base_candidate)
    if not (0 <= index < len(base_candidate.features)):
        return {"error": f"операция {operation_id} не найдена в текущем дереве"}

    target = base_candidate.features[index]
    if "center_x_mm" not in target.params or "center_y_mm" not in target.params:
        return {
            "error": (
                f"операция «{target.kind}» не имеет center_x_mm/center_y_mm "
                "— массив к ней неприменим"
            )
        }
    try:
        offsets = _pattern_offsets(
            pattern,
            float(target.params["center_x_mm"]),
            float(target.params["center_y_mm"]),
        )
    except (KeyError, ValueError, TypeError) as exc:
        return {"error": f"некорректные параметры массива: {exc}"}

    patterned = [
        Feature3D(
            kind=target.kind,
            source_entity_ids=list(target.source_entity_ids),
            params={**target.params, "center_x_mm": x, "center_y_mm": y},
            param_provenance={
                key: (
                    ParamProvenance(
                        origin="human",
                        detail=(f"массив CAD-редактора, экземпляр {i + 1}/{len(offsets)}"),
                    )
                    if key in {"center_x_mm", "center_y_mm"}
                    else target.param_provenance.get(
                        key,
                        ParamProvenance(
                            origin="propagated",
                            detail="унаследовано от исходной операции массива",
                        ),
                    )
                )
                for key in target.params
            },
            confidence=1.0,
        )
        for i, (x, y) in enumerate(offsets)
    ]
    updated_candidate = base_candidate.model_copy(deep=True)
    updated_candidate.features[index : index + 1] = patterned
    updated_candidate.label = f"{updated_candidate.label}; массив: {target.kind} × {len(patterned)}"

    async with factory() as db:
        engineering_graph_row = await _persist_editor_candidate(
            db,
            generation_id=generation_id,
            spec=spec,
            base_candidate=base_candidate,
            updated_candidate=updated_candidate,
            base_row=latest_row,
            pass_id=f"human-pattern-feature:{target.kind}",
            idempotency_key=idempotency_key,
            source_sha256=params.get("normalized_source_sha256"),
            source_uri=params.get("normalized_source_path"),
            decision_note=note,
            actor_sub=actor_sub,
            fork_design_branch=fork_design_branch,
        )
        engineering_graph = load_graph(engineering_graph_row)
        await db.commit()

    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=not bool(params.get("spec_corrected")),
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=engineering_graph,
        # Same reasoning as add/remove-feature: a pattern is a corrective/
        # additive human action, not a fresh read.
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        error_message = (solid_result or {}).get(
            "error"
        ) or "деталь не собралась после создания массива"
        async with factory() as db:
            try:
                rollback_row = await persist_feature_tree_revision(
                    db,
                    graph_id=graph_id,
                    spec=spec,
                    candidate=base_candidate,
                    producer="human",
                    pass_id=f"human-pattern-feature-rollback:{target.kind}",
                    idempotency_key=f"{idempotency_key}:rollback",
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                )
                gen_for_rollback = await db.get(ImageGeneration, gen_uuid)
                if gen_for_rollback is not None:
                    current_emg = dict(
                        (gen_for_rollback.params or {}).get("engineering_model_graph") or {}
                    )
                    if current_emg:
                        gen_for_rollback.params = {
                            **(gen_for_rollback.params or {}),
                            "engineering_model_graph": {
                                **current_emg,
                                "revision_id": str(rollback_row.id),
                                "revision": rollback_row.revision,
                                "canonical_sha256": rollback_row.canonical_sha256,
                            },
                        }
                await db.commit()
            except Exception:
                pass
        return {"error": error_message, "built": False}
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if result_graph is None or result_graph.canonical_sha256 != engineering_graph.canonical_sha256:
        return {"error": "CAD build returned a different EMG revision", "built": False}
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=engineering_graph_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {
        "ok": True,
        "generation_id": generation_id,
        "pattern_kind": target.kind,
        "instances": len(patterned),
        "note": note,
    }


@celery_app.task(
    bind=True,
    name="cad_trace.restore_design_revision",
    max_retries=0,
    soft_time_limit=600,
    time_limit=660,
)
def restore_design_revision(
    self,
    generation_id: str,
    target_revision: int,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    """Restore old design content as a new immutable graph/CadIR revision."""
    return run_async(
        _restore_design_revision(
            generation_id,
            target_revision,
            note,
            idempotency_key,
            actor_sub,
            expected_base_revision,
            expected_base_sha256,
        )
    )


async def _restore_design_revision(
    generation_id: str,
    target_revision: int,
    note: str,
    idempotency_key: str,
    actor_sub: str | None = None,
    expected_base_revision: int | None = None,
    expected_base_sha256: str | None = None,
) -> dict:
    import uuid as _uuid

    from sqlalchemy import select

    from app.ai.cad_emg_compat import feature_tree_from_graph
    from app.db.models import EngineeringGraphRevision, ImageGeneration
    from app.db.session import _get_session_factory
    from app.services.engineering_model_graph import load_graph

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    graph_id = f"image-generation:{generation_id}:design"
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"error": "not found"}
        params = dict(gen.params or {})
        owner_sub = gen.owner_sub
        _resolved_id, latest_row, needs_fork = await _editor_graph_base(
            db, generation_id, lock=True
        )
        if latest_row is None or needs_fork:
            return {"error": "Ветка конструкции ещё не создана"}
        if (
            expected_base_revision is not None and latest_row.revision != expected_base_revision
        ) or (
            expected_base_sha256 is not None and latest_row.canonical_sha256 != expected_base_sha256
        ):
            return {"error": "stale_graph_revision"}
        target_row = (
            await db.execute(
                select(EngineeringGraphRevision).where(
                    EngineeringGraphRevision.graph_id == graph_id,
                    EngineeringGraphRevision.revision == target_revision,
                )
            )
        ).scalar_one_or_none()
        if target_row is None:
            return {"error": f"Ревизия конструкции r{target_revision} не найдена"}
        if target_row.id == latest_row.id:
            return {"error": "Выбранная ревизия уже является текущей"}
        current_candidate = feature_tree_from_graph(load_graph(latest_row), target_id="preview")
        target_candidate = feature_tree_from_graph(load_graph(target_row), target_id="preview")
    if current_candidate is None or target_candidate is None:
        return {"error": "Не удалось восстановить дерево построения из ревизии"}
    spec = params.get("spec_corrected") or params.get("spec")
    if not spec:
        return {"error": "нет сохранённой спецификации"}

    async with factory() as db:
        restored_row = await _persist_editor_candidate(
            db,
            generation_id=generation_id,
            spec=spec,
            base_candidate=current_candidate,
            updated_candidate=target_candidate,
            base_row=latest_row,
            pass_id=f"human-restore-design:r{target_revision}",
            idempotency_key=idempotency_key,
            source_sha256=params.get("normalized_source_sha256"),
            source_uri=params.get("normalized_source_path"),
            decision_note=note,
            actor_sub=actor_sub,
            fork_design_branch=False,
        )
        restored_graph = load_graph(restored_row)
        await db.commit()

    solid_result = await _build_spec_solid(
        spec,
        generation_id,
        owner_sub,
        sheet_format=str(params.get("sheet_format") or "").upper() or None,
        landscape=str(params.get("sheet_orientation") or "landscape").lower() != "portrait",
        require_source_evidence=not bool(params.get("spec_corrected")),
        source_sha256=params.get("normalized_source_sha256"),
        source_uri=params.get("normalized_source_path"),
        engineering_graph_override=restored_graph,
        require_envelope_match=False,
    )
    if not solid_result or not solid_result.get("built"):
        error_message = (solid_result or {}).get(
            "error"
        ) or "Не удалось пересобрать выбранную ревизию конструкции"
        async with factory() as db:
            try:
                rollback_row = await _persist_editor_candidate(
                    db,
                    generation_id=generation_id,
                    spec=spec,
                    base_candidate=target_candidate,
                    updated_candidate=current_candidate,
                    base_row=restored_row,
                    pass_id=f"system-restore-rollback:r{target_revision}",
                    idempotency_key=f"{idempotency_key}:rollback",
                    source_sha256=params.get("normalized_source_sha256"),
                    source_uri=params.get("normalized_source_path"),
                    decision_note=f"Автооткат неуспешного восстановления: {note}",
                    actor_sub=actor_sub,
                    fork_design_branch=False,
                )
                rollback_gen = await db.get(ImageGeneration, gen_uuid)
                if rollback_gen is not None:
                    rollback_params = dict(rollback_gen.params or {})
                    rollback_params["engineering_model_graph"] = {
                        "revision_id": str(rollback_row.id),
                        "graph_id": rollback_row.graph_id,
                        "revision": rollback_row.revision,
                        "canonical_sha256": rollback_row.canonical_sha256,
                    }
                    rollback_gen.params = rollback_params
                await db.commit()
            except Exception:
                pass
        return {"error": error_message, "built": False}
    result_graph = solid_result.pop("_engineering_model_graph", None)
    if result_graph is None or result_graph.canonical_sha256 != restored_graph.canonical_sha256:
        return {"error": "CAD build returned a different EMG revision", "built": False}
    await _store_editor_build(
        factory=factory,
        gen_uuid=gen_uuid,
        graph_row=restored_row,
        solid_result=solid_result,
        spec=spec,
        owner_sub=owner_sub,
    )
    return {
        "ok": True,
        "generation_id": generation_id,
        "target_revision": target_revision,
        "restored_as_revision": restored_row.revision,
        "note": note,
    }


@celery_app.task(
    bind=True,
    name="cad_trace.run_cad_trace",
    max_retries=2,
    # The «по описанию» spec path can spend up to 800s reading (5 consensus
    # passes, asyncio.timeout above) before the rest of the pipeline (solid
    # build, redraw, crosscheck) even starts — raised from 600/660 alongside
    # the pass-count bump so a slower, more thorough read doesn't just get
    # killed mid-flight instead of failing gracefully.
    soft_time_limit=2400,
    time_limit=2520,
)
def run_cad_trace(self, generation_id: str) -> dict:
    import time as _time

    from app.core import metrics

    started = _time.monotonic()
    try:
        result = run_async(_run(generation_id, self.request.id))
    except Exception as exc:
        metrics.cad_digitize_total.labels(status="error").inc()
        # A Celery soft limit can be raised while the event loop is polling,
        # outside ``_run`` and therefore outside its normal fail-closed handler.
        # Persist a terminal state here so the generation never remains
        # permanently ``running`` after the worker has stopped.
        message = (
            f"Оцифровка остановлена по лимиту времени ({self.soft_time_limit or 2400} с). "
            "Откройте журнал этапов: последний running-этап показывает место задержки."
            if type(exc).__name__ == "SoftTimeLimitExceeded"
            else f"{type(exc).__name__}: {exc}"
        )
        try:
            run_async(_finalize_cad_task_failure(generation_id, message))
        except Exception as persist_exc:  # noqa: BLE001
            logger.error(
                "cad_trace_terminal_failure_not_persisted",
                generation_id=generation_id,
                error=str(persist_exc)[:200],
            )
        raise
    finally:
        metrics.cad_digitize_duration_seconds.observe(_time.monotonic() - started)
    status = "error" if result.get("error") else ("declined" if result.get("declined") else "done")
    metrics.cad_digitize_total.labels(status=status).inc()
    return result


async def _run_cad_agent_task(
    generation_id: str,
    celery_task_id: str | None = None,
    *,
    router_override: Any | None = None,
    registry_override: Any | None = None,
) -> dict:
    """Execute or resume a checkpointed CAD agent digitization run inside Postgres + MinIO."""
    import asyncio
    import uuid as _uuid

    from app.ai.agent_config import (
        get_builtin_agent_config,
        thinking_enabled_for,
        thinking_level_for,
    )
    from app.ai.cad_agent.cancel import (
        acquire_cad_agent_claim,
        acquire_cad_agent_gpu_lock,
        clear_cad_agent_cancel,
        is_cad_agent_cancelled,
        refresh_cad_agent_claim,
        refresh_cad_agent_gpu_lock,
        release_cad_agent_claim,
        release_cad_agent_gpu_lock,
    )
    from app.ai.cad_agent.loop import run_cad_agent_loop
    from app.ai.cad_agent.trace import CadAgentTracer
    from app.ai.cad_agent.workspace import CadAgentWorkspace
    from app.ai.router import ai_router
    from app.db.models import ImageGeneration
    from app.db.session import _get_session_factory
    from app.storage import download_file, upload_file

    factory = _get_session_factory()

    claim_token = acquire_cad_agent_claim(generation_id)
    if claim_token is None:
        logger.warning("cad_agent_duplicate_delivery_skipped", generation_id=generation_id)
        return {"ok": False, "skipped": True, "reason": "already_running"}

    gpu_token: str | None = None
    try:
        # Single-flight GPU wait across celery-worker slots (-c 4 on queue 'celery')
        while gpu_token is None:
            if is_cad_agent_cancelled(generation_id):
                break
            gpu_token = acquire_cad_agent_gpu_lock()
            if gpu_token is None:
                refresh_cad_agent_claim(generation_id, claim_token)
                await asyncio.sleep(2.0)

        gen_uuid = _uuid.UUID(generation_id)
        async with factory() as db:
            gen = await db.get(ImageGeneration, gen_uuid)
            if gen is None:
                return {"ok": False, "error": "generation_not_found"}
            params = dict(gen.params or {})
            owner_sub = gen.owner_sub
            source_path = (
                gen.source_image_paths[0] if gen.source_image_paths else None
            ) or params.get("source_image_path")
            saved_state = params.get("cad_agent_state")
            method = str(params.get("vectorize_method") or "cad_agent")
            mode = "2d" if method == "cad_agent_2d" else "3d"
            gen.status = "running"
            if celery_task_id:
                gen.celery_task_id = celery_task_id
            await db.commit()

        # Production `cad_agent` runs use the full shared CAD pipeline (`_run`:
        # PDF vector extract / dewarp / upscale → `_run_cad_agent_method` with
        # per-step Postgres checkpoints → `_persist_direct_views_emg_and_sheet`
        # → document sync), wrapped inside this task's 24h limits and single-flight
        # Redis claim + GPU lock.
        if router_override is None and registry_override is None and method == "cad_agent":
            try:
                return await _run(generation_id, celery_task_id)
            finally:
                clear_cad_agent_cancel(generation_id)

        prepared_png: bytes | None = None
        if source_path:
            try:
                prepared_png = download_file(str(source_path))
            except Exception as dl_exc:  # noqa: BLE001
                logger.warning("cad_agent_source_download_failed", error=str(dl_exc)[:160])

        if isinstance(saved_state, dict) and saved_state.get("generation_id") == generation_id:
            workspace = CadAgentWorkspace.from_state_dict(saved_state, prepared_png=prepared_png)
        else:
            workspace = CadAgentWorkspace(
                generation_id=generation_id,
                mode=mode,  # type: ignore[arg-type]
                prepared_image_ref=str(source_path) if source_path else None,
                digitization_type=params.get("digitization_type"),
                prepared_png=prepared_png,
            )

        cfg = get_builtin_agent_config()

        async def _persist_log(
            stage: str, status: str, message: str, details: dict[str, Any] | None = None
        ) -> None:
            async with factory() as db:
                row = await db.get(ImageGeneration, gen_uuid)
                if row is None:
                    return
                p = dict(row.params or {})
                log_list = list(p.get("cad_process_log") or [])
                log_list.append(
                    {
                        "stage": stage,
                        "status": status,
                        "message": message,
                        "details": details or {},
                    }
                )
                p["cad_process_log"] = log_list[-200:]
                row.params = p
                await db.commit()

        async def _on_checkpoint(ws: CadAgentWorkspace, trace_entry: dict[str, Any]) -> None:
            refresh_cad_agent_claim(generation_id, claim_token)
            if gpu_token:
                refresh_cad_agent_gpu_lock(gpu_token)
            async with factory() as db:
                row = await db.get(ImageGeneration, gen_uuid)
                if row is None:
                    return
                p = dict(row.params or {})
                p["cad_agent_state"] = ws.to_state_dict()
                trace_list = list(p.get("cad_agent_trace") or [])
                trace_list.append(trace_entry)
                p["cad_agent_trace"] = trace_list[-300:]
                row.params = p
                await db.commit()

        async def _is_cancelled() -> bool:
            return is_cad_agent_cancelled(generation_id)

        tracer = CadAgentTracer(
            generation_id=generation_id,
            owner_sub=owner_sub,
            record_fn=_persist_log,
            upload_fn=upload_file,
        )

        run_result = await run_cad_agent_loop(
            workspace,
            router=router_override or ai_router,
            registry=registry_override,
            tracer=tracer,
            tool_protocol=cfg.cad_agent_tool_protocol,
            max_steps=cfg.cad_agent_max_steps,
            budget_s=float(cfg.cad_agent_budget_s),
            max_images=cfg.cad_agent_max_images,
            compact_every=cfg.cad_agent_compact_every,
            thinking=thinking_enabled_for(cfg, "cad_agent"),
            thinking_level=thinking_level_for(cfg, "cad_agent"),  # type: ignore[arg-type]
            on_checkpoint=_on_checkpoint,
            is_cancelled=_is_cancelled,
        )

        verdict = run_result.verdict
        async with factory() as db:
            row = await db.get(ImageGeneration, gen_uuid)
            if row is not None:
                p = dict(row.params or {})
                p["cad_agent_state"] = run_result.workspace.to_state_dict()
                p["cad_agent_verdict"] = verdict.to_dict()
                row.params = p
                row.status = "done" if verdict.build_status not in ("blocked",) else "error"
                if verdict.build_status == "blocked":
                    row.error_message = verdict.summary_ru[:500]
                await db.commit()

        clear_cad_agent_cancel(generation_id)
        return {
            "ok": verdict.build_status not in ("blocked",),
            "generation_id": generation_id,
            "build_status": verdict.build_status,
            "stop_reason": run_result.stop_reason,
            "steps_executed": run_result.steps_executed_this_run,
            "total_steps": run_result.total_steps,
            "selected_build_id": verdict.selected_build_id,
        }
    finally:
        if gpu_token:
            release_cad_agent_gpu_lock(gpu_token)
        release_cad_agent_claim(generation_id, claim_token)


@celery_app.task(
    bind=True,
    name="cad_trace.run_cad_agent",
    max_retries=0,
    soft_time_limit=82800,
    time_limit=86400,
)
def run_cad_agent(self, generation_id: str) -> dict:
    """Long-running checkpointed Celery task for ``cad_agent`` / ``cad_agent_2d`` (P2.5)."""
    import time as _time

    from app.core import metrics

    started = _time.monotonic()
    try:
        result = run_async(_run_cad_agent_task(generation_id, self.request.id))
    except Exception as exc:
        metrics.cad_digitize_total.labels(status="error").inc()
        message = (
            f"Агентная оцифровка остановлена по лимиту времени ({self.soft_time_limit or 82800} с). "
            "Последний чекпоинт сохранён в cad_agent_state."
            if type(exc).__name__ == "SoftTimeLimitExceeded"
            else f"{type(exc).__name__}: {exc}"
        )
        try:
            run_async(_finalize_cad_task_failure(generation_id, message))
        except Exception as persist_exc:  # noqa: BLE001
            logger.error(
                "cad_agent_terminal_failure_not_persisted",
                generation_id=generation_id,
                error=str(persist_exc)[:200],
            )
        raise
    finally:
        metrics.cad_digitize_duration_seconds.observe(_time.monotonic() - started)
    status = "error" if not result.get("ok") else "done"
    metrics.cad_digitize_total.labels(status=status).inc()
    return result


# A global Otsu threshold assumes a roughly bimodal histogram (clean dark
# ink on clean light paper) — it fails on foxed/stained/uneven-lit paper by
# reading the mottled staining itself as "ink", inflating density well past
# what real line-drawing content would ever produce. Confirmed live
# (2026-07-11, an aged diazo-print photo in test_vector_files): Otsu read
# ink_fraction=0.34 (above extract_primitives' 0.30 density-decline gate —
# the exact "лист слишком плотный" failure the user hit), while a local
# adaptive threshold on the SAME image read 0.14 and, after the same speck/
# gap hygiene, produced 1301 usable entities passing the full production
# coverage bar (recall 0.85, precision 1.0). Otsu is tried first and used
# whenever it's not egregiously dense — it is the simpler, more literal
# read of the ink and the 4 other test files all pass comfortably below the
# retry trigger, so this never touches an already-working image.
_OTSU_RETRY_INK_FRACTION = 0.22
# Sauvola is the last binarization resort: local mean/stddev thresholding
# survives severe uneven lighting where even the Gaussian adaptive retry
# stays implausibly dense (the CV density-decline gate is 0.30).
_SAUVOLA_RETRY_INK_FRACTION = 0.30
# B1 degrade-vs-fail split: an empty recognition on a sheet denser than this
# is garbage input (a near-solid photo), not a drawing to review.
_DEGRADED_MAX_INK_FRACTION = 0.85


def _binarize(image_bytes: bytes):
    """Otsu binarization + speck/gap hygiene (same recipe the cleanup
    postprocess uses), retried with local adaptive thresholding when Otsu
    alone reads implausibly dense (uneven lighting/staining, not real ink).
    Returns (ink uint8 mask 255=ink, w, h)."""
    import cv2
    import numpy as np

    from app.ai.drawing_cleanup import _close_small_gaps, _open_on_white, _remove_small_specks

    img = _open_on_white(image_bytes)
    arr = np.asarray(img)
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)

    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    ink = cv2.bitwise_not(binary)
    ink = _remove_small_specks(ink, w * h)
    ink = _close_small_gaps(ink)

    if float((ink > 0).mean()) > _OTSU_RETRY_INK_FRACTION:
        block = (max(15, min(h, w) // 25)) | 1  # odd, scales with resolution
        adaptive = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 20
        )
        adaptive_ink = cv2.bitwise_not(adaptive)
        adaptive_ink = _remove_small_specks(adaptive_ink, w * h)
        adaptive_ink = _close_small_gaps(adaptive_ink)
        if float((adaptive_ink > 0).mean()) < float((ink > 0).mean()):
            logger.info(
                "cad_trace_binarize_adaptive_retry",
                otsu_ink_fraction=round(float((ink > 0).mean()), 4),
                adaptive_ink_fraction=round(float((adaptive_ink > 0).mean()), 4),
            )
            ink = adaptive_ink

    # Last resort of the cascade (B1): Sauvola local thresholding, for sheets
    # still implausibly dense after the Gaussian adaptive retry (severe
    # uneven lighting / aged paper). Picked only when it is both cleaner and
    # non-empty — the cascade must never turn a readable sheet into a blank.
    frac = float((ink > 0).mean())
    if frac > _SAUVOLA_RETRY_INK_FRACTION and hasattr(cv2, "ximgproc"):
        try:
            block = (max(15, min(h, w) // 25)) | 1
            sauvola = cv2.ximgproc.niBlackThreshold(
                gray,
                255,
                cv2.THRESH_BINARY,
                block,
                0.2,
                binarizationMethod=cv2.ximgproc.BINARIZATION_SAUVOLA,
            )
            sauvola_ink = cv2.bitwise_not(sauvola)
            sauvola_ink = _remove_small_specks(sauvola_ink, w * h)
            sauvola_ink = _close_small_gaps(sauvola_ink)
            s_frac = float((sauvola_ink > 0).mean())
            if 0.0 < s_frac < frac:
                logger.info(
                    "cad_trace_binarize_sauvola_retry",
                    prev_ink_fraction=round(frac, 4),
                    sauvola_ink_fraction=round(s_frac, 4),
                )
                ink = sauvola_ink
        except Exception as exc:  # noqa: BLE001 — cascade stage is best-effort
            logger.warning("cad_trace_binarize_sauvola_failed", error=str(exc)[:120])

    return ink, w, h


def _detect_sheet_frame_quad(ink, w: int, h: int):
    """Find the dominant near-full-page rectangle contour (the ГОСТ 2.301
    sheet frame) and return its 4 approximated corner points (cv2
    approxPolyDP's Nx1x2 int array, N==4), or None when no plausible frame
    is present."""
    import cv2

    contours, _ = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    best_area = -1.0
    for contour in contours:
        area = cv2.contourArea(contour)
        if area < _FRAME_MIN_AREA_FRACTION * w * h:
            continue
        peri = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.02 * peri, True)
        if len(approx) != 4:
            continue
        if area > best_area:
            best_area = area
            best = approx
    return best


def _scale_from_quad(
    quad,
    w: int,
    h: int,
    confirmed_format: str | None = None,
) -> tuple[float | None, str | None]:
    """Derive mm-per-px only from a user-confirmed ГОСТ sheet format.

    Every A-series sheet has the same aspect ratio. Image pixels therefore
    cannot distinguish A4 from A0; the former implementation always matched
    the first dict entry (A4) and silently scaled A3/A2/A1/A0 incorrectly.
    """
    import cv2

    if confirmed_format not in _GOST_SHEETS:
        return None, None
    _x, _y, fw, fh = cv2.boundingRect(quad)
    expected_w, expected_h = _frame_dimensions_mm(confirmed_format, landscape=fw >= fh)
    frame_aspect = fw / max(fh, 1.0)
    expected_aspect = expected_w / expected_h
    if abs(frame_aspect - expected_aspect) / expected_aspect > _FRAME_ASPECT_TOL:
        return None, None
    # The detected rectangle is the INNER drawing frame, not the paper edge.
    # ГОСТ margins are 20 mm on the binding side and 5 mm elsewhere.
    scale = ((expected_w / max(fw, 1.0)) + (expected_h / max(fh, 1.0))) / 2
    logger.info("sheet_frame_scale_confirmed", format=confirmed_format, scale=round(scale, 5))
    return scale, confirmed_format


def _frame_dimensions_mm(sheet_format: str, *, landscape: bool) -> tuple[float, float]:
    """Physical width/height of the inner ГОСТ frame for an A-series sheet."""
    short_mm, long_mm = _GOST_SHEETS[sheet_format]
    paper_w, paper_h = (long_mm, short_mm) if landscape else (short_mm, long_mm)
    return (
        paper_w - _FRAME_LEFT_MARGIN_MM - _FRAME_OTHER_MARGIN_MM,
        paper_h - 2 * _FRAME_OTHER_MARGIN_MM,
    )


def _pdf_page_to_png(pdf_bytes: bytes, page_index: int = 0, dpi: int = 300) -> bytes:
    """Render one PDF page into the same PNG contract as raster uploads."""
    import fitz

    if dpi < 72 or dpi > 600:
        raise ValueError("PDF DPI должен быть в диапазоне 72..600")
    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        if not 0 <= page_index < document.page_count:
            raise ValueError(
                f"Страница PDF {page_index + 1} отсутствует; всего страниц: {document.page_count}"
            )
        pixmap = document[page_index].get_pixmap(
            matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0),
            alpha=False,
        )
        return pixmap.tobytes("png")


def _frame_segments_from_quad(quad):
    """Synthesize the 4 sides of a detected sheet frame as Segment entities.

    The skeleton-tracing recognizer (drawing_vectorize) reliably finds the
    frame's ink but routinely FRAGMENTS it into dozens of short polylines —
    ГОСТ frames carry small perpendicular tick marks (zone/fold references)
    along their length, and each one is a junction that splits the
    continuous border into a new piece. Confirmed live (2026-07-11): on a
    clean, perfectly digital source drawing (detal_126.png — the easiest
    possible case) this fragmentation alone accounted for most of a 37%
    coverage-recall shortfall, because a rectangle's 4 long straight sides
    are exactly the geometry precision won't tolerate re-deriving via noisy
    fragment-stitching. The quad is already known deterministically from
    contour detection (same one _scale_from_quad uses) — emitting it
    directly is strictly more reliable than reassembling it from skeleton
    fragments, at the cost of some duplicate short polylines already found
    by CV along the same border (harmless for recall/precision scoring and
    editable away later; not worth an exclusion-zone plumbing change to
    avoid for revision 0).
    """
    from app.ai.cad_ir.schema import Point, Segment

    pts = [(float(p[0][0]), float(p[0][1])) for p in quad]
    return [
        Segment(
            p1=Point(x=pts[i][0], y=pts[i][1]),
            p2=Point(x=pts[(i + 1) % 4][0], y=pts[(i + 1) % 4][1]),
            line_class="contour",
            width_class="main",
            confidence=0.9,
            origin="cv",
        )
        for i in range(4)
    ]


def _detect_title_block(ink, w: int, h: int) -> dict | None:
    """Bottom-right heuristic (ГОСТ 2.104 основная надпись). Conservative:
    only reports a detection when that corner actually carries meaningful
    ink — an essentially blank corner (no stamp at all, or one cropped out
    of the scan) reports None rather than a confident-looking empty dict."""
    x0 = int(w * (1 - _TITLE_BLOCK_WIDTH_RATIO))
    y0 = int(h * (1 - _TITLE_BLOCK_HEIGHT_RATIO))
    region = ink[y0:h, x0:w]
    if region.size == 0:
        return None
    ink_fraction = float((region > 0).mean())
    if ink_fraction < _TITLE_BLOCK_MIN_INK_FRACTION:
        return None
    return {
        "detected": True,
        "region": {"x0": x0, "y0": y0, "x1": w, "y1": h},
        "ink_fraction": round(ink_fraction, 4),
    }


# ГОСТ 2.109 stamp scale callout, e.g. "М 1:2". The "М"/"M" prefix is
# REQUIRED (not just decorative) — the stamp region also carries "Лист X
# Листов Y" and drawing-number fields that could otherwise coincidentally
# look like a bare "N:M" ratio; a wrongly-inferred scale would produce a
# false ESKD_SCALE_NONSTANDARD warning, exactly the noise this is meant to
# avoid, not add.
_STAMP_SCALE_PATTERN = re.compile(
    r"[MМ]\s*(\d+(?:[.,]\d+)?)\s*:\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE
)


def _extract_stamp_scale(text_entities: list, region: dict) -> str | None:
    """The one real producer of ``ir.sheet.title_block["scale"]`` —
    cad_validate.ESKD_SCALE_NONSTANDARD reads that field but nothing wrote
    it before this: scan OCR text that landed inside the detected stamp
    region for a "N:M" ratio callout, normalized to bare "N:M" (stripping
    the "М" prefix) to match cad_validate's expected format exactly."""
    x0, y0, x1, y1 = region["x0"], region["y0"], region["x1"], region["y1"]
    for e in text_entities:
        pos = getattr(e, "position", None)
        text = getattr(e, "text", None)
        if pos is None or not text:
            continue
        if not (x0 <= pos.x <= x1 and y0 <= pos.y <= y1):
            continue
        m = _STAMP_SCALE_PATTERN.search(text)
        if m:
            num = m.group(1).replace(",", ".")
            den = m.group(2).replace(",", ".")
            return f"{num}:{den}"
    return None


# A tesseract hit is one of three things on a dense CAD sheet:
#   1. real text   → keep as a TextEntity, and exclude its box from tracing.
#   2. geometry misread as a glyph (a vertical line as "|", a crosshair as
#      "+", a tick as "~") → NOT text; must be TRACED, not excluded, so it is
#      dropped entirely here (no box, no entity).
#   3. a text-shaped smudge tesseract can't read confidently → exclude its
#      box so its strokes aren't traced as messy lines, but DON'T ship a
#      garbage TextEntity that clutters the drawing.
# Without this split a clean sheet came back with 220+ single-char "в"/"8"/
# "|" noise entities and holes punched in real geometry (B2 review, 2026-07-13).
_TEXT_MIN_CONF_SINGLE = 70.0
_TEXT_MIN_CONF_SHORT = 60.0  # 2 chars
_TEXT_MIN_CONF_LONG = 58.0  # 3+ chars
_TEXT_MAX_ASPECT = 8.0  # thinner than this = a line, not text
_TEXT_MIN_ALNUM_RATIO = 0.6  # mostly letters/digits, not stray punctuation


def _classify_ocr_region(region, lenient: bool = False) -> str:
    """ "text" (real label), "smudge" (exclude only) or "geometry" (ignore).

    ``lenient`` keeps low-confidence but plausibly text-shaped reads as text
    (for a downstream VLM re-read) instead of demoting them to smudge."""
    compact = (region.text or "").strip().replace(" ", "")
    w, h = max(region.w, 1), max(region.h, 1)
    aspect = max(w / h, h / w)
    # A very thin/elongated box or a pure-punctuation read is geometry.
    if aspect > _TEXT_MAX_ASPECT:
        return "geometry"
    if compact and all(not c.isalnum() for c in compact):
        return "geometry"
    if not compact or not any(c.isalnum() for c in compact):
        return "smudge"
    # A confident read polluted with punctuation ("en)", "c~", "0009 Д") is a
    # geometry-adjacent misread, not a clean label.
    alnum_ratio = sum(c.isalnum() for c in compact) / len(compact)
    if alnum_ratio < _TEXT_MIN_ALNUM_RATIO:
        return "smudge"
    if lenient:
        return "text"  # let the VLM stage judge the reading
    n = len(compact)
    threshold = (
        _TEXT_MIN_CONF_SINGLE if n == 1 else _TEXT_MIN_CONF_SHORT if n == 2 else _TEXT_MIN_CONF_LONG
    )
    return "text" if region.conf >= threshold else "smudge"


def _dewarp_photo(image_bytes: bytes) -> bytes:
    """Perspective-correct a phone photo to a straight-on sheet view.

    A raw album photo carries the desk, the spiral binding and perspective
    skew — all of which the recognizer otherwise traces as geometry (measured
    live: binding perforations and the table edge became segments). Reuse the
    cleanup path's document-scanner dewarp, which is saturation-based and only
    fires on a confident paper quad; for a clean scan/export it returns None
    and this is a no-op.
    """
    try:
        import io

        import numpy as np
        from PIL import Image

        from app.ai.drawing_cleanup import _dewarp_sheet

        arr = np.array(Image.open(io.BytesIO(image_bytes)).convert("RGB"))
        warped = _dewarp_sheet(arr)
        if warped is None:
            return image_bytes
        buffer = io.BytesIO()
        Image.fromarray(warped).save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 — dewarp is best-effort, never fatal
        return image_bytes


def _overlay_spec_annotations(ir, spec: dict) -> None:
    """Place the read annotations as ГОСТ 2.316 technical requirements.

    The drafted geometry already carries its own dimensions, so only the
    SEMANTIC layer belongs here: roughness, hardness, thread and tolerance
    notes plus the material. Dimensions are deliberately NOT repeated as prose
    — they are dimension entities on the geometry, and a duplicate text column
    would state them twice with no way to tell which one is authoritative.

    The block goes INSIDE the sheet, above the title block, per ГОСТ 2.316.
    It used to be written below ``image_height`` and then grew the canvas,
    which put it off the sheet and desynced the canvas from ``sheet.format``.
    """
    from app.ai.cad_ir.schema import Point, TextEntity
    from app.ai.cad_recognize.spec_vectorize import (
        TECHNICAL_REQUIREMENTS_COLUMN_MM,
        technical_requirements_lines,
    )

    # The SAME function the drafter used to reserve room for this block. Two
    # separate implementations would drift, and the failure mode is silent:
    # the sheet reserves one height and the annotator writes another, so the
    # requirements land back on top of the views.
    block = technical_requirements_lines(spec)
    if not block:
        return

    sheet_w = float(ir.source.image_width)
    sheet_h = float(ir.source.image_height)
    # Paper-space text height: ~5 mm at the drafter's 4 px/mm sheet canvas.
    height = 5.0 * 4.0
    px_per_mm = 4.0
    left = max(
        10.0 * px_per_mm,
        sheet_w - (TECHNICAL_REQUIREMENTS_COLUMN_MM + 20.0) * px_per_mm,
    )
    step = height * 1.6
    # Stack UPWARD from just above the stamp band: the block grows with the
    # part's requirements, and anchoring its top would push it into the views.
    bottom = sheet_h - (_TITLE_BLOCK_H_MM_PX + 10.0 * px_per_mm)
    top = bottom - step * len(block)
    if top < 0:  # more requirements than sheet — keep them on it regardless
        top = 0.0
    y = top + height
    for text in block:
        ir.entities.append(
            TextEntity(
                position=Point(x=left, y=y),
                text=text,
                height=height,
                line_class="dim",
                width_class="thin",
                origin="spec",
                assurance="inferred",
            )
        )
        y += step
    # The canvas is the sheet: it is NOT grown to fit annotations.


async def _derive_solid_views(candidate, report: dict) -> dict | None:
    """Orthographic views of the compiled solid, verified against it.

    Returns None when the kernel cannot project (an older kernel, an
    unprojectable shape): derived views are an enrichment of the redraw, not a
    precondition for it.
    """
    from app.ai.cad_projection import verify_views_against_solid
    from app.services.cad_kernel import project_candidate

    try:
        views = await project_candidate(candidate, views=("front", "side"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_projection_failed", error=str(exc))
        return None
    if not views:
        return None
    return {
        "views": views,
        "verification": verify_views_against_solid(views, report),
    }


def _candidate_without_disputed_cuts(candidate, spec: dict):
    """Тот же feature tree без вырезов, которые чтение пометило спорными.

    Спорный — это `review_required` у шпоночного паза: чтение само сказало,
    что паз не укладывается в одну ступень, то есть его положение или длина
    прочитаны неверно. Такой вырез и без ядра под вопросом, поэтому именно им
    жертвуют, когда ядро отказалось собрать деталь целиком.

    Возвращает ``None``, если жертвовать нечем: тогда отказ ядра остаётся
    отказом, а не превращается в тихо урезанную деталь.
    """
    # Пометка берётся из СПЕКА, а не из параметров элемента: параметры входят
    # в канонический хэш feature tree, и лишнее поле в них ломает
    # детерминированный golden-гейт EMG — проверено, ломает.
    starts = {
        round(float(item["axial_start_mm"]), 3)
        for body in [spec.get("main_view"), *(spec.get("parts") or [])]
        if isinstance(body, dict)
        for item in (body.get("keyways") or [])
        if isinstance(item, dict)
        and item.get("review_required")
        and isinstance(item.get("axial_start_mm"), (int, float))
    }
    disputed = [
        feature
        for feature in candidate.features
        if feature.kind == "keyway"
        and round(float((feature.params or {}).get("axial_start_mm", -1)), 3) in starts
    ]
    if not disputed:
        return None
    kept = [feature for feature in candidate.features if feature not in disputed]
    dropped = [
        "шпоночный паз "
        f"{(feature.params or {}).get('axial_start_mm')}"
        f"..{(feature.params or {}).get('axial_start_mm', 0) + (feature.params or {}).get('length_mm', 0)}"
        " мм — не построен: ядро отклонило сборку с ним"
        for feature in disputed
    ]
    return candidate.model_copy(update={"features": kept}), dropped


async def _build_spec_solid(
    spec: dict,
    generation_id: str,
    owner_sub: str | None,
    *,
    sheet_format: str | None = None,
    landscape: bool = True,
    require_source_evidence: bool = False,
    source_sha256: str | None = None,
    source_uri: str | None = None,
    engineering_graph_override: Any | None = None,
    require_envelope_match: bool = True,
) -> dict | None:
    """Compile the read spec into a solid, and draw the sheet from that solid.

    Returns a summary for ``params.solid_3d`` — plus, under ``_sheet_ir``, the
    drawing itself, which the caller pops off before storing. The solid is no
    longer an extra artifact beside a separately drafted sheet: it is where the
    sheet comes from, so nothing on paper can disagree with the part.

    Still never raises. A kernel that is down, or a part it cannot build, is
    reported as such — with what was read kept — rather than crashing the task.
    """
    from app.ai.cad_process_log import record_cad_process_event
    from app.ai.cad_solid import (
        estimate_mass_kg,
        feature_tree_from_spec,
        solid_build_gate,
        solid_preview_gate,
        verify_solid_against_spec,
    )
    from app.services.cad_kernel import (
        CadKernelError,
        candidate_compile_payload,
        compile_candidate,
    )
    from app.storage import upload_file as _upload

    await record_cad_process_event(
        "solid.normalize",
        "started",
        "Преобразование прочитанной спецификации в feature tree",
        None,
    )
    candidate = feature_tree_from_spec(spec)
    engineering_graph = engineering_graph_override
    from app.config import settings as _settings

    if engineering_graph is not None:
        from app.ai.cad_emg_compat import feature_tree_from_graph

        # Rebuilds prepare and persist their GraphPatch before entering the
        # kernel. The supplied immutable revision is therefore the only build
        # input, including when the corrected spec differs from the first read.
        candidate = feature_tree_from_graph(engineering_graph, target_id="preview")
    elif _settings.emg_enabled_for("mechanical"):
        from app.ai.cad_emg_compat import (
            feature_tree_from_graph,
            legacy_spec_as_low_assurance,
            spec_feature_tree_as_graph,
        )

        graph_id = f"image-generation:{generation_id}"
        if candidate is None:
            engineering_graph = legacy_spec_as_low_assurance(
                spec,
                graph_id=graph_id,
                source_sha256=source_sha256,
                source_uri=source_uri,
            )
        else:
            engineering_graph = spec_feature_tree_as_graph(
                spec,
                candidate,
                graph_id=graph_id,
                source_sha256=source_sha256,
                source_uri=source_uri,
            )
            # Ф2.6: the kernel never builds from the freshly-computed
            # candidate directly. The candidate is sealed into an EMG graph
            # revision first, then re-derived by compiling that same
            # revision's BuildOperation nodes — the graph, not the flat
            # spec read, is what the kernel boundary actually consumes.
            candidate = feature_tree_from_graph(
                engineering_graph,
                target_id="preview",
            )
    if candidate is None:
        await record_cad_process_event(
            "solid.normalize",
            "failed",
            "Feature tree не сформирован: недостаточно геометрии",
            None,
        )
        return {
            "built": False,
            "build_status": "blocked",
            "error": (
                "прочитанного не хватает на деталь: нужен либо ступенчатый контур "
                "с длинами, либо плоский контур с толщиной"
            ),
            "label": str(spec.get("part") or ""),
            **(
                {"_engineering_model_graph": engineering_graph}
                if engineering_graph is not None
                else {}
            ),
        }
    build_gate = solid_build_gate(spec, candidate, require_source_evidence=require_source_evidence)
    graph_admission = None
    if engineering_graph is not None:
        from app.services.engineering_model_graph import evaluate_build_admission

        graph_admission = evaluate_build_admission(
            engineering_graph,
            "preview",
            "mechanical_brep",
        )
        if not graph_admission.allowed:
            admission_blockers = [
                f"EMG {item.code}: {item.message}" for item in graph_admission.blockers
            ]
            build_gate = {
                **build_gate,
                "allowed": False,
                "blockers": list(
                    dict.fromkeys(
                        [
                            *(str(item) for item in build_gate["blockers"]),
                            *admission_blockers,
                        ]
                    )
                ),
            }
    preview_gate = solid_preview_gate(build_gate)
    # A2: a step whose length could not be read compiles anyway, with a
    # provisional average length (ParamProvenance.origin="guessed") — real
    # geometry for the 3D editor to show and let a human fix, instead of the
    # whole candidate silently discarded. Routed through the SAME
    # preview_review_required path as the existing excluded-geometry preview
    # (CadModelViewer draft, accept-vectorize refusal) rather than a third
    # parallel state — the human must correct or explicitly re-affirm the
    # guess (feature_spec_path correction + rebuild) before release.
    has_unconfirmed_guess = any(
        provenance.origin == "guessed"
        for feature in candidate.features
        for provenance in feature.param_provenance.values()
    )
    preview_mode = (
        not bool(build_gate["allowed"]) and bool(preview_gate["allowed"])
    ) or has_unconfirmed_guess
    confirm_assumptions = bool(build_gate["warnings"]) or preview_mode
    kernel_input = candidate_compile_payload(
        candidate,
        confirm_assumptions=confirm_assumptions,
        metadata={
            "generation_id": generation_id,
            "source": "spec_reader",
            "preview_review_required": preview_mode,
            "excluded_geometry": (" | ".join(preview_gate["excluded"]) if preview_mode else ""),
        },
    )
    await record_cad_process_event(
        "solid.gate",
        "completed" if build_gate["allowed"] else "failed",
        (
            "Feature tree допущен к CAD-ядру"
            if build_gate["allowed"]
            else "Feature tree заблокирован до CAD-ядра"
        ),
        {
            "label": candidate.label,
            "blockers": build_gate["blockers"],
            "warnings": build_gate["warnings"],
            "preview_gate": preview_gate,
            "kernel_payload_sha256": kernel_input.get("sha256"),
            "confirm_assumptions": confirm_assumptions,
            "graph_admission": (
                graph_admission.model_dump(mode="json") if graph_admission is not None else None
            ),
        },
    )
    if not build_gate["allowed"] and not preview_mode:
        await record_cad_process_event(
            "kernel.compile",
            "skipped",
            "CAD-ядро не вызвано из-за блокеров чтения",
            {"blockers": build_gate["blockers"]},
        )
        return {
            "built": False,
            "build_status": "blocked",
            "error": "критические данные чертежа не подтверждены",
            "blockers": build_gate["blockers"],
            "warnings": build_gate["warnings"],
            "preview_gate": preview_gate,
            "graph_admission": (
                graph_admission.model_dump(mode="json") if graph_admission is not None else None
            ),
            "label": candidate.label,
            "feature_tree": candidate.model_dump(mode="json"),
            "kernel_input": kernel_input,
            **(
                {"_engineering_model_graph": engineering_graph}
                if engineering_graph is not None
                else {}
            ),
        }
    await record_cad_process_event(
        "kernel.compile",
        "started",
        (
            "Доказанная часть feature tree передана в CAD-ядро как проверочный черновик"
            if preview_mode
            else "Точный payload передан в CAD-ядро"
        ),
        {
            "kernel_payload_sha256": kernel_input.get("sha256"),
            "candidate_kind": candidate.features[0].kind if candidate.features else None,
        },
    )
    try:
        artifacts = await compile_candidate(
            candidate,
            # Critical uncertainty has already been refused above.  Remaining
            # items are explicit review warnings (for example a drawing that
            # contains no section and may legitimately describe a solid shaft).
            confirm_assumptions=confirm_assumptions,
            metadata={
                "generation_id": generation_id,
                "source": "spec_reader",
                "preview_review_required": preview_mode,
                "excluded_geometry": (" | ".join(preview_gate["excluded"]) if preview_mode else ""),
            },
        )
    except CadKernelError as exc:
        # Ядро — единственный судья тому, режется ли эта геометрия. Правило по
        # признаку выводить нечем: замерено, что паз 8 мм через уступ Ø35/Ø30
        # даёт невалидное тело, он же внутри одной ступени строится, а на
        # эталонном detal_126 через уступ Ø80→Ø72 спокойно проходит паз 12 мм.
        # Поэтому вместо догадки — вторая попытка без тех элементов, которые
        # ЧТЕНИЕ САМО пометило противоречивыми (review_required). Ничего не
        # выдумывается и не подставляется: спорное откладывается человеку, а
        # остальная деталь перестаёт пропадать целиком из-за одного выреза.
        retry = _candidate_without_disputed_cuts(candidate, spec)
        if retry is not None:
            await record_cad_process_event(
                "kernel.compile",
                "review_required",
                "Ядро отклонило сборку; повтор без спорных вырезов",
                {"error": str(exc)[:200], "dropped": retry[1]},
            )
            try:
                artifacts = await compile_candidate(
                    retry[0],
                    confirm_assumptions=confirm_assumptions,
                    metadata={
                        "generation_id": generation_id,
                        "source": "spec_reader",
                        "preview_review_required": True,
                        "excluded_geometry": " | ".join(retry[1]),
                    },
                )
                candidate = retry[0]
                preview_mode = True
                preview_gate = {
                    **preview_gate,
                    "excluded": [*preview_gate.get("excluded", []), *retry[1]],
                }
            except Exception:  # noqa: BLE001 — не помогло, отдаём исходный отказ
                artifacts = None
        else:
            artifacts = None
        if artifacts is None:
            logger.warning("cad_solid_failed", generation_id=generation_id, error=str(exc))
            await record_cad_process_event(
                "kernel.compile",
                "failed",
                "CAD-ядро отклонило feature tree",
                {"error": str(exc)[:400]},
            )
            return {
                "built": False,
                "build_status": "blocked",
                "error": str(exc)[:400],
                "label": candidate.label,
                **(
                    {"_engineering_model_graph": engineering_graph}
                    if engineering_graph is not None
                    else {}
                ),
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_solid_error", generation_id=generation_id, error=str(exc))
        await record_cad_process_event(
            "kernel.compile",
            "failed",
            "Ошибка вызова CAD-ядра",
            {"error": f"{type(exc).__name__}: {exc}"[:400]},
        )
        return {
            "built": False,
            "build_status": "blocked",
            "error": str(exc)[:400],
            "label": candidate.label,
            **(
                {"_engineering_model_graph": engineering_graph}
                if engineering_graph is not None
                else {}
            ),
        }

    report = artifacts.report or {}
    await record_cad_process_event(
        "kernel.compile",
        "completed",
        "CAD-ядро вернуло B-Rep и отчёт операций",
        {
            "volume_mm3": report.get("volume_mm3"),
            "bounds_mm": report.get("bounds_mm"),
            "feature_operations": len(report.get("feature_operations") or []),
            "artifacts": {
                "step": bool(artifacts.step),
                "iges": bool(artifacts.iges),
                "stl": bool(artifacts.stl),
            },
        },
    )
    verification = verify_solid_against_spec(
        report, spec, candidate, require_envelope_match=require_envelope_match
    )
    await record_cad_process_event(
        "kernel.verify",
        "completed" if verification.ok else "failed",
        (
            (
                "B-Rep проверочного черновика прошёл проверку только включённых операций; "
                "исключённая геометрия остаётся блокером"
                if preview_mode
                else "B-Rep прошёл проверку размеров, топологии и всех операций"
            )
            if verification.ok
            else "B-Rep отклонён: размеры, топология или операции не совпали с feature tree"
        ),
        verification.as_dict(),
    )
    if not verification.ok:
        failed = verification.as_dict().get("failed_features") or []
        return {
            "built": False,
            "build_status": "blocked",
            "error": (
                "CAD-ядро не подтвердило всю геометрию"
                + (": " + "; ".join(str(item) for item in failed[:4]) if failed else "")
            )[:400],
            "label": candidate.label,
            "feature_tree": candidate.model_dump(mode="json"),
            "kernel_input": kernel_input,
            "verification": verification.as_dict(),
            "kernel_report": {
                "bounds_mm": report.get("bounds_mm"),
                "volume_mm3": report.get("volume_mm3"),
                "solid_count": report.get("solid_count"),
                "feature_results": report.get("feature_results") or [],
                "warnings": report.get("warnings") or [],
                "edges": report.get("edges") or [],
                "faces": report.get("faces") or [],
            },
            **(
                {"_engineering_model_graph": engineering_graph}
                if engineering_graph is not None
                else {}
            ),
        }
    # The sheet itself: views, sections and dimensions all measured off this
    # solid. A kernel too old to draw returns nothing, and the caller says so
    # rather than substituting a drawing made some other way.
    from app.ai.cad_ir.sheet_from_solid import build_sheet_from_solid

    sheet: Any = None
    await record_cad_process_event(
        "sheet.build",
        "started",
        "Построение необходимых 2D-видов из B-Rep",
        {"geometry_only": True, "sheet_format": sheet_format},
    )
    try:
        sheet = await build_sheet_from_solid(
            candidate,
            spec,
            report,
            sheet_format=sheet_format,
            landscape=landscape,
            geometry_only=True,
        )
    except Exception as exc:  # noqa: BLE001 — a drawing failure is reportable, not fatal
        logger.warning("cad_sheet_from_solid_failed", generation_id=generation_id, error=str(exc))
        await record_cad_process_event(
            "sheet.build",
            "failed",
            "Не удалось построить лист из B-Rep",
            {"error": f"{type(exc).__name__}: {exc}"[:400]},
        )
    # Stage 3: what the sheet said is bound to the edges the kernel built,
    # addressed by its own stable keys — the pair a CAM plan needs.
    projection = await _derive_solid_views(candidate, report)
    from app.ai.cad_semantics import bind_spec_to_solid, collect_part_properties

    semantics = bind_spec_to_solid(spec, report)
    properties = collect_part_properties(spec, report)
    # Stage 5: the ЕСТД generator's own input, built from measured geometry and
    # bound callouts instead of features guessed off a raster.
    from app.ai.cad_machining import blank_from_solid, surface_specs_from_solid

    machining = {
        "surfaces": surface_specs_from_solid(semantics, properties),
        "blank": blank_from_solid(properties),
    }
    graph_token = (
        f"r{engineering_graph.revision}-{engineering_graph.canonical_sha256[:16]}"
        if engineering_graph is not None
        else "unsealed"
    )
    prefix = f"image-gen/{owner_sub or 'shared'}/{generation_id}_solid_{graph_token}"
    paths: dict[str, str] = {}
    topology_bytes = None
    if artifacts.topology:
        import json as _json

        # Ф3.1/3.2: per-face tessellation for the interactive viewer's
        # raycasting — same optional, best-effort treatment as IGES.
        topology_bytes = _json.dumps(artifacts.topology, ensure_ascii=False).encode("utf-8")
    for suffix, extension, payload, content_type in (
        ("step", "step", artifacts.step, "application/step"),
        ("iges", "iges", artifacts.iges, "application/iges"),
        ("stl", "stl", artifacts.stl, "model/stl"),
        ("topology", "topology.json", topology_bytes, "application/json"),
    ):
        if not payload:
            continue
        path = f"{prefix}.{extension}"
        _upload(payload, path, content_type)
        paths[suffix] = path

    material = str((spec.get("title_block") or {}).get("material") or "")
    result = {
        "built": True,
        # Geometry-vs-spec is necessary but not sufficient: the spec itself was
        # read by a model.  Until an independent source-projection comparison
        # passes, a compiled body is explicitly unverified.
        "build_status": ("preview_review_required" if preview_mode else "built_unverified"),
        "complete": not preview_mode,
        "preview": preview_mode,
        "blockers": build_gate["blockers"],
        "excluded_geometry": preview_gate["excluded"] if preview_mode else [],
        "label": candidate.label,
        "paths": paths,
        "assumptions": candidate.missing_data,
        "build_gate": build_gate,
        "preview_gate": preview_gate,
        "graph_admission": (
            graph_admission.model_dump(mode="json") if graph_admission is not None else None
        ),
        "verification": {
            **verification.as_dict(),
            "feature_complete": not preview_mode,
            "preview_only": preview_mode,
        },
        "source_projection_verification": {
            "ok": False,
            "status": "not_run",
            "reason": "независимое сравнение проекций с исходным чертежом не выполнено",
        },
        "volume_mm3": report.get("volume_mm3"),
        "surface_area_mm2": report.get("surface_area_mm2"),
        "bounds_mm": report.get("bounds_mm"),
        "kernel_report": {
            "bounds_mm": report.get("bounds_mm"),
            "volume_mm3": report.get("volume_mm3"),
            "surface_area_mm2": report.get("surface_area_mm2"),
            "solid_count": report.get("solid_count"),
            # STEP переоткрыт ядром в отдельном процессе (валидность, число тел,
            # объём, хэш) — свидетельство уровня 10 графа (`kernel_reopen_patch`).
            "reopen": report.get("reopen") or {},
            "feature_operations": report.get("feature_operations") or [],
            "warnings": report.get("warnings") or [],
            # Ф3 нового CAD-редактора: edge_key candidates for a
            # fillet/chamfer form (_edge_descriptors — the SAME keys
            # _resolve_edge already accepts on the next add-feature call).
            "edges": report.get("edges") or [],
            # Stable face IDs + measured surface/area metadata back the
            # editor's topology picker.  The viewer still renders the
            # topology sidecar; this compact descriptor list is for finding
            # tiny/hidden faces without requiring a precise mouse hit.
            "faces": report.get("faces") or [],
            # Exact kernel truth: complete independent bodies and validated
            # operation-prefix checkpoints may be reused. The report retains
            # the exact rebuilt/reused indices and checkpoint topology proof.
            "incremental_build": report.get("incremental_build")
            or {
                "schema": "cad-kernel-incremental/1.1",
                "strategy": "unavailable_full_rebuild",
                "cache_enabled": False,
                "body_cache_enabled": False,
                "full_rebuild": True,
            },
        },
        "mass_kg": estimate_mass_kg(report.get("volume_mm3"), material),
        "projection": projection,
        "semantics": semantics,
        "properties": properties,
        "machining": machining,
        # The feature tree travels with the result so the editor can offer the
        # part AS READ for parametric editing. Without it the 3D panel proposed
        # candidates re-derived from 2D heuristics and the tree actually built
        # never reached the person editing it.
        "feature_tree": candidate.model_dump(mode="json"),
        "kernel_input": kernel_input,
        **(
            {"_engineering_model_graph": engineering_graph} if engineering_graph is not None else {}
        ),
    }
    if sheet is not None:
        result["sheet"] = {
            "part_class": sheet.plan.part_class,
            "views": [view["kind"] for view in sheet.plan.views],
            "view_reasons": sheet.plan.view_reasons,
            "scale": sheet.plan.scale_label,
            "sheet_format": sheet.plan.sheet_format,
            "geometry_only": sheet.plan.geometry_only,
            "dimensions": len(sheet.drawing.get("dimensions") or []),
            "verification": sheet.verification,
            "warnings": sheet.warnings,
        }
        # Popped by the caller: an IR is not JSON for gen.params.
        result["_sheet_ir"] = sheet.ir
        result["_dimensions"] = sheet.drawing.get("dimensions") or []
        await record_cad_process_event(
            "sheet.build",
            "completed",
            "2D-лист построен из проверяемой 3D-модели",
            {
                "views": [view["kind"] for view in sheet.plan.views],
                "dimensions": len(sheet.drawing.get("dimensions") or []),
                "geometry_only": sheet.plan.geometry_only,
                "warnings": sheet.warnings,
            },
        )
    return result


def _revalidated_spec(spec: dict) -> dict:
    """Re-derive ``unresolved`` after a follow-up filled a value in.

    The contract's own validator APPENDS its machine codes, so a length that a
    second look just recovered would keep its old "length-missing" entry and go
    on blocking the build. Those generated codes are dropped and recomputed;
    free-text reasons (a consensus disagreement, a refused bore) are kept —
    nothing about them changed.
    """
    from app.ai.cad_recognize.spec_vectorize import (
        EngineeringDrawingSpec,
        assign_stable_feature_ids,
    )

    candidate = dict(spec)
    candidate["unresolved"] = [
        item
        for item in (spec.get("unresolved") or [])
        if not str(item).startswith("body:") and not str(item).startswith("view:")
    ]
    try:
        revalidated = EngineeringDrawingSpec.model_validate(candidate).model_dump(mode="json")
    except Exception:  # noqa: BLE001 — keep the read rather than lose it to a re-check
        return spec
    # Fields the contract does not know about (provenance, consensus telemetry,
    # fragment stats) are dropped by validation — carry them across.
    for key, value in spec.items():
        if key not in revalidated:
            revalidated[key] = value
    # Idempotent: a rebuild/correction path can reach here without ever having
    # gone through read_spec_best_effort's own assignment — every feature
    # still needs a stable id for SpecView.features_shown / the native EMG
    # graph to reference, and re-running this never reassigns an existing one.
    return assign_stable_feature_ids(revalidated)


# Тип оцифровки → (домен, профиль ридера): строительные — план этажа
# (`construction_reader`), схемы — `system_reader` со своим профилем.
_DOMAIN_READERS: dict[str, tuple[str, str | None]] = {
    "construction_structure": ("construction", None),
    "architectural_drawing": ("construction", None),
    "mep_systems": ("system", "mep"),
    "electrical_scheme": ("system", "electrical"),
    "hydraulic_scheme": ("system", "hydraulic"),
    "pid_scheme": ("system", "pid"),
}


def _gray_sheet(content: bytes):
    """Серое изображение листа (numpy) для проверяльщиков."""
    import io

    import numpy as np
    from PIL import Image

    return np.asarray(Image.open(io.BytesIO(content)).convert("L"))


def _storey_height_mm(params: dict) -> float | None:
    """Высота этажа, указанная оператором на прогон: на плане её нет, а без
    неё модель здания не собирается ни на одном плане (`no_height`)."""
    value = params.get("storey_height_mm")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 1000.0 <= float(value) <= 20000.0 else None


async def _read_domain_model(
    content: bytes, reader: tuple[str, str | None], params: dict | None = None
):
    domain, profile = reader
    if domain == "construction":
        from app.ai.construction_reader import read_construction_drawing

        return await read_construction_drawing(
            content, storey_height_mm=_storey_height_mm(params or {})
        )
    from app.ai.system_reader import read_system_diagram

    return await read_system_diagram(content, profile=profile)


def _domain_summary(reader: tuple[str, str | None], model: Any, report: dict) -> str:
    """Итог чтения словами — что построено и что исключено (не угадано)."""
    if report.get("read_failed"):
        return "Лист не прочитан: " + str(report.get("read_failure") or "модель не вернула разбор")
    skipped = len(report.get("skipped") or [])
    if reader[0] == "construction":
        text = (
            f"План этажа: стен построено {report.get('walls_built', 0)} из "
            f"{report.get('walls_read', 0)}, проёмов {report.get('openings_built', 0)} из "
            f"{report.get('openings_read', 0)}"
        )
        if report.get("storey_height_source") == "operator":
            text += "; высота этажа — указана оператором"
    else:
        counts = {
            key: len(getattr(model, key, []) or [])
            for key in ("equipment", "connections")
            if model is not None
        }
        text = f"Схема: оборудования {counts.get('equipment', 0)}, связей {counts.get('connections', 0)}"
    if skipped:
        text += f"; исключено {skipped} (не угадывается)"
    if report.get("blocked"):
        reasons = {
            "no_thickness": "нет толщины",
            "no_height": "нет высоты",
            "not_orthogonal_or_zero_length": "стена не вдоль осей",
        }
        detail = report.get("blocked_detail") or {}
        why = (
            ", ".join(f"{reasons.get(k, k)} — {v}" for k, v in detail.items())
            if detail
            else report.get("blocked_reason")
        )
        text += f"; модель не собрана: {why}"
    return text


def _verdict_summary(verdicts: list[dict]) -> dict[str, int]:
    """Сводка вердиктов — как у механических проверяльщиков (панель её читает)."""
    summary = {"confirmed": 0, "refuted": 0, "unmeasurable": 0}
    for item in verdicts:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    return summary


async def _store_domain_reading(
    factory, gen_uuid, reading: dict, *, verification: dict | None = None
) -> None:
    """Модель здания или системы — в параметры прогона; прогон завершён."""
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import studio_queue

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return
        gen.params = {
            **(gen.params or {}),
            "domain_reading": reading,
            **({"spec_verification": verification} if verification else {}),
        }
        gen.status = ImageGenStatus.done
        gen.error = None
        job = await studio_queue.job_for_generation(db, gen_uuid)
        await studio_queue.mark_job_done(db, job)
        await db.commit()


def _json_sanitize(value: Any) -> Any:
    """Recursively convert NumPy scalars/arrays (e.g. ``np.bool_``) to plain JSON types.

    In NumPy 2.x, ``np.bool_`` prints its type name as ``bool`` and triggers
    ``TypeError: Object of type bool is not JSON serializable`` when SQLAlchemy
    writes a dict into a ``JSON`` column.
    """
    import numpy as np

    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, dict):
        return {str(k): _json_sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_sanitize(v) for v in value]
    return value


async def _store_views_result(factory, gen_uuid, result: dict, *, done: bool = True) -> None:
    """Метод `views`: тело и отчёт — в параметры прогона; ``done`` — прогон
    завершён (иначе дальше идёт пересборка общим путём спека)."""
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import studio_queue

    clean_result = _json_sanitize(result)
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return
        gen.params = _json_sanitize({**(gen.params or {}), **clean_result})
        if done:
            gen.status = ImageGenStatus.done
            gen.error = None
            job = await studio_queue.job_for_generation(db, gen_uuid)
            await studio_queue.mark_job_done(db, job)
        await db.commit()


def _normalize_bounds_mm_list(raw_bounds: Any) -> list[Any] | None:
    if isinstance(raw_bounds, dict):
        return [raw_bounds.get("x"), raw_bounds.get("y"), raw_bounds.get("z")]
    if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) >= 3:
        return [raw_bounds[0], raw_bounds[1], raw_bounds[2]]
    return None


async def _run_cad_api_method(
    content: bytes,
    generation_id: str,
    owner_sub: str | None,
    record,
    *,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    precomputed_reading: Any | None = None,
) -> dict:
    """Hermes-style parametric FreeCAD API constructor (`cad_api`).

    Reads the sheet in high-resolution zones without strict JSON-schema
    grammar constraints, synthesizes Python ``CadBuilder`` API calls, compiles
    on ``infra/cad-kernel`` (FreeCAD/OpenCascade) with automatic error repair,
    and visually self-audits against FreeCAD TechDraw orthographic views.
    """
    import json

    import numpy as np

    from app.ai.cad_api_constructor.pipeline import run_cad_api_pipeline
    from app.storage import upload_file

    gray = np.asarray(_gray_sheet(content))
    res = await run_cad_api_pipeline(
        gray,
        seed_passport=seed_passport,
        digitization_type=digitization_type,
        record=record,
        precomputed_reading=precomputed_reading,
    )
    report: dict[str, Any] = {
        "method": "cad_api",
        "ok": res.ok,
        "reason": res.reason,
        "profile": {
            "kind": "cad_api",
            "part_name": (res.part_info or {}).get("name") or "Деталь",
            "archetype": (res.part_info or {}).get("archetype") or "other",
            "bounds_mm": _normalize_bounds_mm_list(res.kernel_report.get("bounds_mm")),
        },
        "features": [
            f.model_dump(mode="json") for f in (res.candidate.features if res.candidate else [])
        ],
        "scales": {},
        "notes": res.notes,
        "regions": res.regions,
        "labels": res.labels,
        "label_registry": list(getattr(res, "label_registry", []) or []),
        "sheet_kind": res.sheet_kind,
        "coverage": res.coverage,
        "cad_api_code": res.code,
        "part_info": res.part_info,
        "pmi": res.pmi,
        "degraded": res.degraded,
        "build_status": str(
            getattr(res, "build_status", "")
            or ("preview_review_required" if res.degraded else "built_unverified")
        ),
        "review_reasons": res.review_reasons,
        "turns": res.turns,
    }
    if not res.ok or res.candidate is None or res.artifacts is None:
        return {
            "views_reading": report,
            "solid_3d": {
                "built": False,
                "build_status": "blocked",
                "error": res.reason or "CAD API (FreeCAD): тело не построено",
                "method": "cad_api",
            },
        }
    artifacts = res.artifacts
    candidate = res.candidate
    kernel_report = res.kernel_report or {}
    prefix = f"image-gen/{owner_sub or 'shared'}/{generation_id}_cad_api"
    paths: dict[str, str] = {}
    for suffix, extension, payload, content_type in (
        ("step", "step", artifacts.step, "application/step"),
        ("iges", "iges", artifacts.iges, "application/iges"),
        ("stl", "stl", artifacts.stl, "model/stl"),
        ("topology", "topology.json", getattr(artifacts, "topology", None), "application/json"),
    ):
        if payload:
            raw_bytes = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if isinstance(payload, (dict, list))
                else payload
            )
            path = f"{prefix}.{extension}"
            upload_file(raw_bytes, path, content_type)
            paths[suffix] = path
    if res.overlay_png:
        overlay_path = f"{prefix}_overlay.png"
        upload_file(res.overlay_png, overlay_path, "image/png")
        paths["overlay"] = overlay_path
        report["reprojection"] = {"status": "passed", "ok": True, "overlay_available": True}

    compat_spec = res.compatibility_spec
    if compat_spec and isinstance(seed_passport, dict):
        tb = dict(compat_spec.get("title_block") or {})
        part_name = str(seed_passport.get("part_name") or seed_passport.get("name") or "").strip()
        if part_name and not compat_spec.get("part"):
            compat_spec["part"] = part_name
            tb.setdefault("name", part_name)
        for src_k, dst_k in (
            ("designation", "designation"),
            ("material", "material"),
            ("scale", "scale"),
        ):
            val = str(seed_passport.get(src_k) or "").strip()
            if val and not tb.get(dst_k):
                tb[dst_k] = val
        if tb:
            compat_spec["title_block"] = tb

    return {
        "views_reading": report,
        **({"views_spec": compat_spec} if compat_spec else {}),
        "solid_3d": {
            "built": True,
            "build_status": str(
                getattr(res, "build_status", "")
                or ("preview_review_required" if res.degraded else "built_unverified")
            ),
            "complete": not res.degraded,
            "method": "cad_api",
            "label": candidate.label,
            "paths": paths,
            "volume_mm3": kernel_report.get("volume_mm3"),
            "bounds_mm": kernel_report.get("bounds_mm"),
            "kernel_report": {
                "bounds_mm": kernel_report.get("bounds_mm"),
                "volume_mm3": kernel_report.get("volume_mm3"),
                "surface_area_mm2": kernel_report.get("surface_area_mm2"),
                "solid_count": kernel_report.get("solid_count"),
                "bodies": kernel_report.get("bodies") or [],
                "edges": kernel_report.get("edges") or [],
                "faces": kernel_report.get("faces") or [],
                "feature_results": kernel_report.get("feature_results") or [],
                "cosmetic_threads": kernel_report.get("cosmetic_threads") or [],
            },
            "feature_tree": candidate.model_dump(mode="json"),
            "blockers": list(res.review_reasons),
        },
    }


async def _run_cad_native_method(
    content: bytes,
    generation_id: str,
    owner_sub: str | None,
    record,
    *,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    precomputed_reading: Any | None = None,
) -> dict:
    """Native FreeCAD Part Python 3D reconstruction engine (`cad_native`).

    Runs LLM-generated FreeCAD Part scripts inside `cad-freecad-runner`,
    stores raw BREP in MinIO (`<prefix>.brep`), and persists ONLY `brep_ref`
    (path + sha256) in `solid_3d.feature_tree` and EMG.
    """
    import hashlib
    import json

    import numpy as np

    from app.ai.cad_native.pipeline import run_cad_native_pipeline
    from app.storage import upload_file

    gray = np.asarray(_gray_sheet(content))
    res = await run_cad_native_pipeline(
        gray,
        seed_passport=seed_passport,
        digitization_type=digitization_type,
        record=record,
        precomputed_reading=precomputed_reading,
    )
    report: dict[str, Any] = {
        "method": "cad_native",
        "engine": "cad_native",
        "ok": res.ok,
        "reason": res.reason,
        "profile": {
            "kind": "cad_native",
            "part_name": (res.part_info or {}).get("name") or "Деталь",
            "archetype": (res.part_info or {}).get("archetype") or "other",
            "bounds_mm": _normalize_bounds_mm_list(res.kernel_report.get("bounds_mm")),
        },
        "features": [],
        "scales": {},
        "notes": res.notes,
        "regions": res.regions,
        "labels": res.labels,
        "label_registry": list(getattr(res, "label_registry", []) or []),
        "sheet_kind": res.sheet_kind,
        "coverage": res.coverage,
        "cad_api_code": res.code,
        "part_info": res.part_info,
        "pmi": res.pmi,
        "degraded": res.degraded,
        "build_status": str(
            getattr(res, "build_status", "")
            or ("preview_review_required" if res.degraded else "built_unverified")
        ),
        "review_reasons": res.review_reasons,
        "turns": res.turns,
    }
    if not res.ok or res.candidate is None or res.artifacts is None:
        return {
            "views_reading": report,
            "solid_3d": {
                "built": False,
                "build_status": "blocked",
                "error": res.reason or "FreeCAD Python (нативный): тело не построено",
                "method": "cad_native",
            },
        }
    if not res.brep_bytes:
        report["ok"] = False
        report["reason"] = "BREP не получен от cad-freecad-runner"
        return {
            "views_reading": report,
            "solid_3d": {
                "built": False,
                "build_status": "blocked",
                "error": "BREP не получен",
                "method": "cad_native",
            },
        }

    artifacts = res.artifacts
    candidate = res.candidate
    kernel_report = res.kernel_report or {}
    prefix = f"image-gen/{owner_sub or 'shared'}/{generation_id}_cad_native"
    paths: dict[str, str] = {}

    brep_path = f"{prefix}.brep"
    brep_sha256 = hashlib.sha256(res.brep_bytes).hexdigest()
    upload_file(res.brep_bytes, brep_path, "application/octet-stream")
    paths["brep"] = brep_path

    ft = candidate.model_dump(mode="json")
    for feat in ft.get("features") or []:
        if isinstance(feat, dict) and feat.get("kind") == "brep":
            f_params = feat.get("params")
            if isinstance(f_params, dict):
                f_params.pop("brep_zlib_b64", None)
                f_params["brep_ref"] = {"path": brep_path, "sha256": brep_sha256}
    assert "brep_zlib_b64" not in json.dumps(ft)
    report["features"] = list(ft.get("features") or [])

    for suffix, extension, payload, content_type in (
        ("step", "step", artifacts.step, "application/step"),
        ("iges", "iges", artifacts.iges, "application/iges"),
        ("stl", "stl", artifacts.stl, "model/stl"),
        ("topology", "topology.json", getattr(artifacts, "topology", None), "application/json"),
    ):
        if payload:
            raw_bytes = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if isinstance(payload, (dict, list))
                else payload
            )
            path = f"{prefix}.{extension}"
            upload_file(raw_bytes, path, content_type)
            paths[suffix] = path
    if res.overlay_png:
        overlay_path = f"{prefix}_overlay.png"
        upload_file(res.overlay_png, overlay_path, "image/png")
        paths["overlay"] = overlay_path
        report["reprojection"] = {"status": "passed", "ok": True, "overlay_available": True}

    compat_spec = res.compatibility_spec
    if compat_spec and isinstance(seed_passport, dict):
        tb = dict(compat_spec.get("title_block") or {})
        part_name = str(seed_passport.get("part_name") or seed_passport.get("name") or "").strip()
        if part_name and not compat_spec.get("part"):
            compat_spec["part"] = part_name
            tb.setdefault("name", part_name)
        for src_k, dst_k in (
            ("designation", "designation"),
            ("material", "material"),
            ("scale", "scale"),
        ):
            val = str(seed_passport.get(src_k) or "").strip()
            if val and not tb.get(dst_k):
                tb[dst_k] = val
        if tb:
            compat_spec["title_block"] = tb

    return {
        "views_reading": report,
        **({"views_spec": compat_spec} if compat_spec else {}),
        "solid_3d": {
            "built": True,
            "build_status": str(
                getattr(res, "build_status", "")
                or ("preview_review_required" if res.degraded else "built_unverified")
            ),
            "complete": not res.degraded,
            "method": "cad_native",
            "label": candidate.label,
            "paths": paths,
            "volume_mm3": kernel_report.get("volume_mm3"),
            "bounds_mm": kernel_report.get("bounds_mm"),
            "kernel_report": {
                "bounds_mm": kernel_report.get("bounds_mm"),
                "volume_mm3": kernel_report.get("volume_mm3"),
                "surface_area_mm2": kernel_report.get("surface_area_mm2"),
                "solid_count": kernel_report.get("solid_count"),
                "bodies": kernel_report.get("bodies") or [],
                "edges": kernel_report.get("edges") or [],
                "faces": kernel_report.get("faces") or [],
                "feature_results": kernel_report.get("feature_results") or [],
                "cosmetic_threads": kernel_report.get("cosmetic_threads") or [],
            },
            "feature_tree": ft,
            "blockers": list(res.review_reasons),
        },
    }


async def _run_cad_agent_method(
    content: bytes,
    generation_id: str,
    owner_sub: str | None,
    record,
    *,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    precomputed_reading: Any | None = None,
    saved_state: dict[str, Any] | None = None,
    on_checkpoint: Any | None = None,
    is_cancelled: Any | None = None,
    budget_s: float | None = None,
    router_override: Any | None = None,
    registry_override: Any | None = None,
) -> dict:
    """Agentic CAD digitization engine (`cad_agent`, P6.1).

    Reuses shared sheet preparation and optional Stage-1 reading cache, runs the
    multimodal tool-calling loop with per-step checkpoints and deterministic
    arbiter, uploads STEP/IGES/STL/topology/(BREP) to MinIO (never persisting
    ``brep_zlib_b64``), and returns the unified ``views_reading`` + ``solid_3d``
    payload for ``_persist_direct_views_emg_and_sheet``.
    """
    import base64
    import hashlib
    import json
    import zlib

    import numpy as np

    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.cad_agent.pipeline import run_cad_agent_pipeline
    from app.ai.cad_agent.trace import CadAgentTracer
    from app.ai.cad_agent.workspace import CadAgentWorkspace
    from app.ai.router import ai_router
    from app.storage import upload_file

    gray = np.asarray(_gray_sheet(content))
    resumed_ws: CadAgentWorkspace | None = None
    if isinstance(saved_state, dict) and saved_state.get("generation_id") == generation_id:
        resumed_ws = CadAgentWorkspace.from_state_dict(saved_state, prepared_png=content)

    stage1_reading = precomputed_reading
    if resumed_ws is None and stage1_reading is None and router_override is None:
        from app.ai.cad_api_constructor import pipeline as _cad_api_pmod

        try:
            stage1_reading = await _cad_api_pmod.read_drawing_sheet(
                gray,
                router=ai_router,
                confidential=True,
                stage_prefix="cad_agent",
                vlm_model_name=_cad_api_pmod._resolve_cad_vlm_model(),
            )
            await record(
                "cad_agent.stage1",
                "completed",
                f"Предварительное чтение листа: надписей={len(stage1_reading.extracted_labels or [])}",
                {
                    "labels": len(stage1_reading.extracted_labels or []),
                    "regions": len(stage1_reading.detected_regions or []),
                },
            )
        except Exception as s1_exc:  # noqa: BLE001 — agent can still read via tools
            logger.warning("cad_agent_stage1_failed", error=str(s1_exc)[:200])
            await record(
                "cad_agent.stage1",
                "warning",
                f"Предварительное чтение пропущено ({type(s1_exc).__name__}); агент читает лист сам",
                {"error": str(s1_exc)[:200]},
            )

    cfg = get_builtin_agent_config()
    if budget_s is not None:
        eff_budget_s = min(float(budget_s), 80000.0)
    elif int(cfg.cad_agent_budget_s or 0) > 0:
        eff_budget_s = min(float(cfg.cad_agent_budget_s), 80000.0)
    else:
        eff_budget_s = 80000.0

    tracer = CadAgentTracer(
        generation_id=generation_id,
        owner_sub=owner_sub,
        record_fn=record,
        upload_fn=upload_file,
    )
    res = await run_cad_agent_pipeline(
        content,
        router=router_override or ai_router,
        budget_s=eff_budget_s,
        precomputed_reading=stage1_reading,
        digitization_type=digitization_type,
        generation_id=generation_id,
        registry=registry_override,
        tracer=tracer,
        workspace=resumed_ws,
        on_checkpoint=on_checkpoint,
        is_cancelled=is_cancelled,
    )

    if seed_passport and res.workspace is not None:
        res.workspace.seed_passport = {**seed_passport, **(res.workspace.seed_passport or {})}

    verdict_dict = res.verdict.to_dict() if res.verdict is not None else None
    ws_state = res.workspace.to_state_dict() if res.workspace is not None else None

    await record(
        "cad_agent.synthesis",
        "completed" if res.ok else "warning",
        res.reason or ("3D-модель собрана агентом" if res.ok else "Агент завершил без 3D-модели"),
        {
            "engine": res.engine,
            "build_status": res.build_status,
            "turns": res.turns,
            "methods_read": res.methods_read,
            "_model_output": {
                "role": "cad_agent",
                "text": res.code or res.reason or "",
                "summary": res.reason or "",
                "engine": res.engine,
                "build_status": res.build_status,
            },
        },
    )

    selected_rec = (
        res.workspace.get_build(res.verdict.selected_build_id)
        if (res.workspace is not None and res.verdict and res.verdict.selected_build_id)
        else None
    )
    sel_ks = dict(selected_rec.kernel_summary or {}) if selected_rec is not None else {}
    lv = (
        sel_ks.get("label_verification")
        if isinstance(sel_ks.get("label_verification"), dict)
        else {}
    )
    coverage = {
        "explained": [
            m.get("text")
            for m in (lv.get("matched") or [])
            if isinstance(m, dict) and m.get("text")
        ],
        "missing": [
            m.get("text") for m in (lv.get("missed") or []) if isinstance(m, dict) and m.get("text")
        ],
        "share": lv.get("label_share"),
    }
    reproj_map = (
        sel_ks.get("reprojection_by_view")
        if isinstance(sel_ks.get("reprojection_by_view"), dict)
        else {}
    )
    reproj_summary: dict[str, Any] = {}
    valid_reprojs = [v for v in reproj_map.values() if isinstance(v, dict) and v.get("ok")]
    if valid_reprojs:
        best_r = max(valid_reprojs, key=lambda r: float(r.get("f1") or 0.0))
        reproj_summary = {
            "ok": True,
            "status": "passed",
            "body_supported": best_r.get("body_supported"),
            "sheet_explained": best_r.get("sheet_explained"),
            "f1": best_r.get("f1"),
        }

    part_name = (
        str(
            (seed_passport or {}).get("part_name")
            or (seed_passport or {}).get("name")
            or (res.candidate.label if res.candidate is not None else "")
            or "Деталь"
        ).strip()
        or "Деталь"
    )

    report: dict[str, Any] = {
        "method": "cad_agent",
        "engine": res.engine,
        "ok": res.ok,
        "reason": res.reason,
        "profile": {
            "kind": res.engine,
            "part_name": part_name,
            "bounds_mm": _normalize_bounds_mm_list(res.kernel_report.get("bounds_mm")),
        },
        "features": [],
        "scales": {},
        "notes": [f"Методики: {', '.join(res.methods_read)}"] if res.methods_read else [],
        "regions": res.regions,
        "labels": res.labels,
        "label_registry": list(res.label_registry or []),
        "label_verification": lv,
        "sheet_kind": res.sheet_kind,
        "coverage": coverage,
        **({"reprojection": reproj_summary} if reproj_summary else {}),
        "cad_api_code": res.code,
        "degraded": res.degraded,
        "build_status": res.build_status
        or ("preview_review_required" if res.degraded else "built_unverified"),
        "review_reasons": list(res.review_reasons),
        "turns": res.turns,
        "agent_trace": list(res.agent_trace),
        "methods_read": list(res.methods_read),
        "assumptions": list(res.assumptions),
        "operator_questions": list(res.operator_questions),
        "verdict": verdict_dict,
    }

    if not res.ok or res.candidate is None or res.artifacts is None:
        return {
            "views_reading": report,
            "cad_agent_trace": list(res.agent_trace),
            "cad_agent_verdict": verdict_dict,
            "cad_agent_state": ws_state,
            "solid_3d": {
                "built": False,
                "build_status": res.build_status or "blocked",
                "error": res.reason or "ИИ-агент CAD: тело не построено",
                "method": "cad_agent",
                "engine": res.engine,
            },
        }

    artifacts = res.artifacts
    candidate = res.candidate
    kernel_report = res.kernel_report or {}
    prefix = f"image-gen/{owner_sub or 'shared'}/{generation_id}_cad_agent"
    paths: dict[str, str] = {}

    ft = candidate.model_dump(mode="json")
    has_brep_feat = any(
        isinstance(f, dict) and f.get("kind") == "brep" for f in (ft.get("features") or [])
    )
    if has_brep_feat:
        rt_payload = (
            res.workspace.runtime_builds.get(res.verdict.selected_build_id)
            if (res.workspace is not None and res.verdict and res.verdict.selected_build_id)
            else None
        ) or {}
        brep_bytes: bytes | None = rt_payload.get("brep_bytes")
        for feat in ft.get("features") or []:
            if isinstance(feat, dict) and feat.get("kind") == "brep":
                f_params = feat.get("params")
                if isinstance(f_params, dict):
                    raw_b64 = f_params.pop("brep_zlib_b64", None)
                    if brep_bytes is None and isinstance(raw_b64, str) and raw_b64:
                        try:
                            brep_bytes = zlib.decompress(base64.b64decode(raw_b64))
                        except Exception:  # noqa: BLE001
                            brep_bytes = base64.b64decode(raw_b64)
        if brep_bytes:
            brep_path = f"{prefix}.brep"
            brep_sha256 = hashlib.sha256(brep_bytes).hexdigest()
            upload_file(brep_bytes, brep_path, "application/octet-stream")
            paths["brep"] = brep_path
            for feat in ft.get("features") or []:
                if isinstance(feat, dict) and feat.get("kind") == "brep":
                    f_params = feat.get("params")
                    if isinstance(f_params, dict):
                        f_params["brep_ref"] = {"path": brep_path, "sha256": brep_sha256}
        assert "brep_zlib_b64" not in json.dumps(ft)

    report["features"] = list(ft.get("features") or [])

    for suffix, extension, payload, content_type in (
        ("step", "step", getattr(artifacts, "step", None), "application/step"),
        ("iges", "iges", getattr(artifacts, "iges", None), "application/iges"),
        ("stl", "stl", getattr(artifacts, "stl", None), "model/stl"),
        ("topology", "topology.json", getattr(artifacts, "topology", None), "application/json"),
    ):
        if payload:
            raw_bytes = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if isinstance(payload, (dict, list))
                else payload
            )
            path = f"{prefix}.{extension}"
            upload_file(raw_bytes, path, content_type)
            paths[suffix] = path

    compat_spec: dict[str, Any] | None = None
    if has_brep_feat or res.engine == "cad_native":
        tb: dict[str, Any] = {"name": part_name}
        if isinstance(seed_passport, dict):
            for src_k, dst_k in (
                ("designation", "designation"),
                ("material", "material"),
                ("scale", "scale"),
            ):
                val = str(seed_passport.get(src_k) or "").strip()
                if val:
                    tb[dst_k] = val
        compat_spec = {
            "schema_version": 1,
            "engine": "cad_native",
            "part": part_name,
            "title_block": tb,
            "views": [
                {"kind": "front", "view_id": "views-front", "relation": "primary"},
                {"kind": "top", "view_id": "views-top"},
                {"kind": "side", "view_id": "views-side"},
            ],
            "unresolved": [],
        }

    return {
        "views_reading": report,
        **({"views_spec": compat_spec} if compat_spec else {}),
        "cad_agent_trace": list(res.agent_trace),
        "cad_agent_verdict": verdict_dict,
        "cad_agent_state": ws_state,
        "solid_3d": {
            "built": True,
            "build_status": res.build_status
            or ("preview_review_required" if res.degraded else "built_unverified"),
            "complete": not res.degraded,
            "method": "cad_agent",
            "engine": res.engine,
            "label": candidate.label,
            "paths": paths,
            "volume_mm3": kernel_report.get("volume_mm3"),
            "bounds_mm": kernel_report.get("bounds_mm"),
            "kernel_report": {
                "bounds_mm": kernel_report.get("bounds_mm"),
                "volume_mm3": kernel_report.get("volume_mm3"),
                "surface_area_mm2": kernel_report.get("surface_area_mm2"),
                "solid_count": kernel_report.get("solid_count"),
                "bodies": kernel_report.get("bodies") or [],
                "edges": kernel_report.get("edges") or [],
                "faces": kernel_report.get("faces") or [],
                "feature_results": kernel_report.get("feature_results") or [],
                "cosmetic_threads": kernel_report.get("cosmetic_threads") or [],
            },
            "feature_tree": ft,
            "blockers": list(res.review_reasons),
        },
    }


async def _run_views_method(
    content: bytes,
    generation_id: str,
    owner_sub: str | None,
    record,
    *,
    seed_passport: dict[str, Any] | None = None,
) -> dict:
    """Метод `views` (CAD_DIGITIZATION_AUDIT.md): лист как у инженера → тело.

    Первая стратегия — тело вращения: профиль по разрезу (материал по
    штриховке) или силуэту вида, масштабы по надписям, элементы по связанным
    видам. Не тело вращения — выдавливание контура вида в плане на толщину
    (надпись «sN» или второй вид). Ни то, ни другое — честный отказ с причиной.
    """
    import json

    import numpy as np

    from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
    from app.ai.cad_views.pipeline import digitize
    from app.services.cad_kernel import CadKernelError, compile_candidate
    from app.storage import upload_file

    gray = np.asarray(_gray_sheet(content))
    result, reading, labels = await digitize(gray)
    await record(
        "views.sheet",
        "completed",
        f"Лист: {reading.sheet_kind}; изображений {len(reading.views())}, главное — рамка {reading.main}",
        {"regions": [r.__dict__ for r in reading.regions], "main": reading.main, "labels": labels},
    )
    report = {
        "method": "views",
        "ok": result.ok,
        "reason": result.reason,
        "profile": result.profile,
        "features": result.features,
        "scales": result.scales,
        "notes": result.notes,
        "labels": labels,
        "sheet_kind": reading.sheet_kind,
        "coverage": result.coverage,
    }
    views_cache = {
        "sheet_kind": reading.sheet_kind,
        "main": reading.main,
        "regions": [
            {
                "n": r.n,
                "role": r.role,
                "name": r.name,
                "part": r.part,
                "box": list(r.box),
            }
            for r in (reading.regions or [])
        ],
        "sheet_labels": list(getattr(reading, "sheet_labels", None) or labels),
        "region_labels": {
            str(k): list(v) for k, v in (getattr(reading, "region_labels", None) or {}).items()
        },
        "direct_spans": [list(s) for s in (getattr(reading, "direct_spans", None) or [])],
    }
    if not result.ok:
        await record("views.body", "failed", result.reason, {})
        return {
            "views_reading": report,
            "views_cache": views_cache,
            "solid_3d": {
                "built": False,
                "build_status": "blocked",
                "error": result.reason,
                "method": "views",
            },
        }
    if result.profile.get("kind") == "extrude":
        body_message = (
            f"Выдавливание контура вида на {result.profile.get('thickness_mm'):g} мм; "
            f"отверстий: {len(result.features)}"
        )
    elif result.profile.get("kind") == "prismatic":
        bounds_vals = result.profile.get("bounds_mm") or []
        bounds_txt = " × ".join(f"{float(v):g}" for v in bounds_vals) if bounds_vals else "?"
        body_message = (
            f"Призматическая деталь по видам ({bounds_txt} мм); элементов: {len(result.features)}"
        )
    else:
        body_message = (
            f"Тело вращения по {result.profile.get('role')} «{result.profile.get('main_view')}»; "
            f"элементов по видам: {len(result.features)}"
        )
    await record(
        "views.body",
        "completed",
        body_message,
        {"scales": result.scales, "features": result.features},
    )
    coverage = result.coverage or {}
    if coverage.get("share") is not None:
        missing = coverage.get("missing") or []
        await record(
            "views.check",
            "completed" if not missing else "warning",
            f"Надписи листа на теле: {len(coverage.get('explained') or [])} из "
            f"{len(coverage.get('explained') or []) + len(missing)}"
            + (f"; нет на теле: {', '.join(missing[:12])}" if missing else ""),
            coverage,
        )
    candidate = FeatureTreeCandidate.model_validate(result.candidate["candidate"])
    try:
        try:
            artifacts = await compile_candidate(
                candidate, confirm_assumptions=True, metadata={"source": "cad_views"}
            )
        except CadKernelError as first:
            # Per-feature culprit isolation: keep base + intersect sculptors and
            # test secondary features one-by-one so one rejected feature never
            # wipes out all valid holes, pockets, keyways, or threads.
            if len(candidate.features) <= 1:
                raise
            base_end = 1
            while base_end < len(candidate.features) and candidate.features[base_end].kind in (
                "intersect",
                "cut_prism",
            ):
                base_end += 1
            kept = list(candidate.features[:base_end])
            kept_artifacts = await compile_candidate(
                candidate.model_copy(update={"features": kept}),
                confirm_assumptions=True,
                metadata={"source": "cad_views"},
            )
            dropped: list[str] = []
            for feat in candidate.features[base_end:]:
                trial = candidate.model_copy(update={"features": [*kept, feat]})
                try:
                    kept_artifacts = await compile_candidate(
                        trial, confirm_assumptions=True, metadata={"source": "cad_views"}
                    )
                    kept.append(feat)
                except CadKernelError:
                    dropped.append(feat.kind)
            artifacts = kept_artifacts
            candidate = candidate.model_copy(update={"features": kept})
            if dropped:
                report["notes"] = [
                    *(report.get("notes") or []),
                    f"ядро отклонило {len(dropped)} элементов ({', '.join(dropped[:6])}): "
                    f"{str(first)[:140]} — остальные {len(kept)} сохранены",
                ]
                await record(
                    "kernel.compile",
                    "warning",
                    f"Отброшены только некорректные элементы ({len(dropped)}), "
                    f"сохранено {len(kept)} операций",
                    {"error": str(first)[:300], "dropped": dropped},
                )
    except CadKernelError as exc:
        await record(
            "kernel.compile",
            "failed",
            "CAD-ядро отклонило тело метода views",
            {"error": str(exc)[:300]},
        )
        return {
            "views_reading": report,
            "views_cache": views_cache,
            "solid_3d": {
                "built": False,
                "build_status": "blocked",
                "error": str(exc)[:400],
                "method": "views",
                "feature_tree": candidate.model_dump(mode="json"),
            },
        }
    kernel_report = artifacts.report or {}
    prefix = f"image-gen/{owner_sub or 'shared'}/{generation_id}_views"
    paths: dict[str, str] = {}
    for suffix, extension, payload, content_type in (
        ("step", "step", artifacts.step, "application/step"),
        ("iges", "iges", artifacts.iges, "application/iges"),
        ("stl", "stl", artifacts.stl, "model/stl"),
        ("topology", "topology.json", getattr(artifacts, "topology", None), "application/json"),
    ):
        if payload:
            raw_bytes = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if isinstance(payload, (dict, list))
                else payload
            )
            path = f"{prefix}.{extension}"
            upload_file(raw_bytes, path, content_type)
            paths[suffix] = path
    # Этап E1: перепроекция построенного тела на исходный вид + наложение для оператора.
    try:
        from app.ai.cad_views.reprojection import evaluate_reprojection

        reproj = evaluate_reprojection(gray, result)
        overlay_png = reproj.pop("overlay_png", None)
        if overlay_png:
            overlay_path = f"{prefix}_overlay.png"
            upload_file(overlay_png, overlay_path, "image/png")
            paths["overlay"] = overlay_path
            reproj["overlay_available"] = True
        report["reprojection"] = reproj
        if reproj.get("status") in ("passed", "mismatch"):
            await record(
                "views.reprojection",
                "completed" if reproj.get("ok") else "warning",
                f"Перепроекция на лист: рёбра тела подтверждены {round(100 * (reproj.get('body_supported') or 0))}%, "
                f"линии листа объяснены {round(100 * (reproj.get('sheet_explained') or 0))}%",
                reproj,
            )
    except Exception:  # noqa: BLE001 — диагностика перепроекции не роняет прогон
        logger.warning("cad_views_reprojection_failed", generation_id=generation_id)
    await record(
        "kernel.compile",
        "completed",
        "CAD-ядро построило тело метода views",
        {
            "volume_mm3": kernel_report.get("volume_mm3"),
            "bounds_mm": kernel_report.get("bounds_mm"),
        },
    )
    # Спек в схеме ридера: общий путь `_rebuild_from_spec` даёт граф модели,
    # 3D-редактор и лист по ЕСКД из тела; прямое тело метода — запасное.
    from app.ai.cad_views.to_spec import views_to_spec

    views_spec = views_to_spec(
        result, labels, source_box=result.profile.get("source_box"), reading=reading
    )
    if views_spec and isinstance(seed_passport, dict):
        tb = dict(views_spec.get("title_block") or {})
        part_name = str(seed_passport.get("part_name") or seed_passport.get("name") or "").strip()
        if part_name and not views_spec.get("part"):
            views_spec["part"] = part_name
            tb.setdefault("name", part_name)
        for src_k, dst_k in (
            ("designation", "designation"),
            ("material", "material"),
            ("scale", "scale"),
        ):
            val = str(seed_passport.get(src_k) or "").strip()
            if val and not tb.get(dst_k):
                tb[dst_k] = val
        if tb:
            views_spec["title_block"] = tb
    return {
        "views_reading": report,
        "views_cache": views_cache,
        **({"views_spec": views_spec} if views_spec else {}),
        "solid_3d": {
            "built": True,
            # Масштаб и надписи сверены, но независимая проверка проекции тела
            # с листом ещё не встроена — черновик под проверку человеком.
            "build_status": "built_unverified",
            "complete": True,
            "method": "views",
            "label": candidate.label,
            "paths": paths,
            "volume_mm3": kernel_report.get("volume_mm3"),
            "bounds_mm": kernel_report.get("bounds_mm"),
            "kernel_report": {
                "bounds_mm": kernel_report.get("bounds_mm"),
                "volume_mm3": kernel_report.get("volume_mm3"),
                "surface_area_mm2": kernel_report.get("surface_area_mm2"),
                "solid_count": kernel_report.get("solid_count"),
                "bodies": kernel_report.get("bodies") or [],
                "edges": kernel_report.get("edges") or [],
                "faces": kernel_report.get("faces") or [],
                "feature_results": kernel_report.get("feature_results") or [],
            },
            "feature_tree": candidate.model_dump(mode="json"),
            "blockers": [],
        },
    }


async def _persist_direct_views_emg_and_sheet(
    factory,
    gen_uuid,
    candidate_payload: dict[str, Any],
    solid_summary: dict[str, Any],
    views_reading: dict[str, Any] | None,
    *,
    owner_sub: str | None,
    sheet_format: str | None = None,
    landscape: bool = True,
    seed_passport: dict[str, Any] | None = None,
    views_spec: dict[str, Any] | None = None,
    revision_origin: str = "auto",
) -> dict[str, Any]:
    """Persist an EngineeringModelGraph and 2D ESKD sheet directly from a
    compiled ``views`` FeatureTreeCandidate without discarding its verified 3D
    geometry through a lossy legacy spec rebuild.
    """
    import hashlib
    import json

    from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
    from app.ai.cad_ir.sheet_from_solid import build_sheet_from_solid
    from app.ai.cad_validate import validate_ir
    from app.config import settings as _settings
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import cad_ir_store

    if not candidate_payload:
        return {"ok": False, "error": "нет feature_tree для прямого построения листа"}
    candidate = FeatureTreeCandidate.model_validate(candidate_payload)
    bounds = solid_summary.get("bounds_mm") or {}
    if isinstance(bounds, list) and len(bounds) >= 3:
        bx, by, bz = float(bounds[0] or 50.0), float(bounds[1] or 50.0), float(bounds[2] or 20.0)
    elif isinstance(bounds, dict):
        bx = float(bounds.get("x") or 50.0)
        by = float(bounds.get("y") or 50.0)
        bz = float(bounds.get("z") or 20.0)
    else:
        bx, by, bz = 50.0, 50.0, 20.0

    part_name = str(
        (seed_passport or {}).get("part_name") or (seed_passport or {}).get("name") or ""
    ).strip() or str(solid_summary.get("label") or candidate.label or "деталь")
    tb: dict[str, Any] = {"name": part_name}
    if isinstance(seed_passport, dict):
        for k in ("designation", "material", "scale"):
            v = str(seed_passport.get(k) or "").strip()
            if v:
                tb[k] = v

    if isinstance(views_spec, dict) and (
        views_spec.get("main_view")
        or views_spec.get("views")
        or views_spec.get("engine") == "cad_native"
    ):
        active_spec: dict[str, Any] = dict(views_spec)
        merged_tb = {**tb, **(active_spec.get("title_block") or {})}
        if merged_tb:
            active_spec["title_block"] = merged_tb
        if not active_spec.get("part"):
            active_spec["part"] = part_name
    else:
        active_spec = {
            "schema_version": 1,
            "part": part_name,
            "title_block": tb,
            "main_view": {
                "type": "plate",
                "profile": {
                    "shape": "rectangle",
                    "width_mm": max(1.0, round(bx, 3)),
                    "height_mm": max(1.0, round(by, 3)),
                    "thickness_mm": max(1.0, round(bz, 3)),
                },
            },
            "views": [
                {"kind": "front", "view_id": "views-front", "relation": "primary"},
                {"kind": "top", "view_id": "views-top"},
                {"kind": "side", "view_id": "views-side"},
            ],
            "unresolved": [],
        }
    if isinstance(views_reading, dict):
        if views_reading.get("label_registry") and not active_spec.get("label_registry"):
            active_spec["label_registry"] = list(views_reading["label_registry"])
        if views_reading.get("label_verification") and not active_spec.get("label_verification"):
            active_spec["label_verification"] = dict(views_reading["label_verification"])
        if views_reading.get("regions") and not active_spec.get("regions"):
            active_spec["regions"] = list(views_reading["regions"])
    kernel_report = {
        "bounds_mm": {"x": bx, "y": by, "z": bz},
        "volume_mm3": solid_summary.get("volume_mm3"),
        **(
            solid_summary.get("kernel_report")
            if isinstance(solid_summary.get("kernel_report"), dict)
            else {}
        ),
    }

    engineering_graph_row = None
    engineering_graph_ref = None
    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"ok": False, "error": "not found"}
        gen_params = dict(gen.params or {})
        if _settings.emg_enabled_for("mechanical"):
            from app.services.engineering_model_graph import persist_feature_tree_revision

            patch_digest = hashlib.sha256(
                json.dumps(
                    candidate.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            engineering_graph_row = await persist_feature_tree_revision(
                db,
                graph_id=f"image-generation:{gen_uuid}",
                spec=active_spec,
                candidate=candidate,
                producer="system",
                pass_id=f"views-direct:{gen_uuid}",
                idempotency_key=f"views-direct:{gen_uuid}:{patch_digest}",
                source_sha256=gen_params.get("normalized_source_sha256"),
                source_uri=gen_params.get("normalized_source_path"),
                views_reading=views_reading,
            )
            engineering_graph_ref = {
                "revision_id": str(engineering_graph_row.id),
                "graph_id": engineering_graph_row.graph_id,
                "revision": engineering_graph_row.revision,
                "canonical_sha256": engineering_graph_row.canonical_sha256,
            }
            await db.commit()

    sheet = None
    sheet_error = None
    try:
        sheet = await build_sheet_from_solid(
            candidate,
            active_spec,
            kernel_report,
            sheet_format=sheet_format,
            landscape=landscape,
            geometry_only=False,
            true_orientation=True,
        )
    except Exception as exc:  # noqa: BLE001 — keep direct 3D solid & EMG even if sheet fails
        sheet_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning(
            "cad_views_direct_sheet_failed", generation_id=str(gen_uuid), error=sheet_error
        )

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"ok": False, "error": "not found"}
        updated_solid = dict((gen.params or {}).get("solid_3d") or solid_summary)
        paths = dict(updated_solid.get("paths") or solid_summary.get("paths") or {})
        artifact_path_fields = {
            f"{kind}_path": paths[kind]
            for kind in ("step", "iges", "stl", "topology")
            if paths.get(kind)
        }
        if sheet is not None:
            from app.ai.cad_agent.verify_tools import compare_generated_sheet_to_source

            sheet.ir.source.generation_id = str(gen_uuid)
            validate_ir(sheet.ir)
            sheet.ir.digitization_status = "review_required"
            sheet_compare = compare_generated_sheet_to_source(
                sheet.ir,
                label_registry=active_spec.get("label_registry")
                or (
                    (views_reading or {}).get("label_registry")
                    if isinstance(views_reading, dict)
                    else []
                )
                or [],
                source_views=active_spec.get("regions")
                or ((views_reading or {}).get("regions") if isinstance(views_reading, dict) else [])
                or [],
                built_views=list(sheet.plan.views or []),
            )
            updated_solid["sheet_compare"] = sheet_compare
            if isinstance(views_reading, dict):
                views_reading["sheet_compare"] = sheet_compare
            updated_solid["sheet"] = {
                "part_class": sheet.plan.part_class,
                "views": [v["kind"] for v in sheet.plan.views],
                "view_reasons": sheet.plan.view_reasons,
                "scale": sheet.plan.scale_label,
                "sheet_format": sheet.plan.sheet_format,
                "geometry_only": sheet.plan.geometry_only,
                "dimensions": len(sheet.drawing.get("dimensions") or []),
                "verification": sheet.verification,
                "warnings": sheet.warnings,
            }
        protected_paths = {p for p in paths.values() if isinstance(p, str) and p}
        cad_revision = None
        if sheet is not None:
            cad_revision = await cad_ir_store.save_revision(
                db,
                gen,
                sheet.ir,
                origin=revision_origin,
                created_by=owner_sub,
                keep_raster=None,
                thin_px=2,
                thick_px=4,
                draw_text=True,
                preserve_paths=protected_paths,
            )
            if engineering_graph_row is not None:
                cad_revision.engineering_graph_revision_id = engineering_graph_row.id
        gen.params = _json_sanitize(
            {
                **(gen.params or {}),
                "spec": active_spec,
                "spec_source": "views",
                "solid_3d": updated_solid,
                **artifact_path_fields,
                **(
                    {"cad_artifact_revision": cad_revision.revision}
                    if cad_revision is not None
                    else {}
                ),
                **(
                    {"engineering_model_graph": engineering_graph_ref}
                    if engineering_graph_ref is not None
                    else {}
                ),
                **({"rebuilt_from_spec": True} if sheet is not None else {}),
            }
        )
        gen.status = ImageGenStatus.done
        await db.commit()

    return {
        "ok": sheet is not None,
        "emg": engineering_graph_ref is not None,
        "entities": len(sheet.ir.entities) if sheet is not None else 0,
        **({"error": sheet_error} if sheet_error else {}),
    }


async def _store_assembly_reading(
    factory, gen_uuid, assembly: dict, *, verification: dict | None = None
) -> None:
    """Состав сборки — в параметры прогона; прогон завершён, не провален."""
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import studio_queue

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return
        gen.params = {
            **(gen.params or {}),
            "assembly": assembly,
            **({"spec_verification": verification} if verification else {}),
        }
        gen.status = ImageGenStatus.done
        gen.error = None
        job = await studio_queue.job_for_generation(db, gen_uuid)
        await studio_queue.mark_job_done(db, job)
        await db.commit()


async def _store_failed_reading(
    factory,
    gen_uuid,
    spec: dict,
    crosscheck: dict,
    followup_log: list,
    unresolved: list[str],
    solid_result: dict | None,
    pipeline_manifest: dict,
    *,
    build_note: str | None = None,
    fallback_ir: Any | None = None,
    owner_sub: str | None = None,
    verification: dict | None = None,
) -> bool:
    """Keep what was read when the part could not be built.

    Reading the sheet is the expensive, fallible half; building from a complete
    reading is the cheap, deterministic one. Throwing the reading away because
    the second half failed means paying for it again — and the reading is often
    nearly right, one missing length short of a part. Stored here, the editor
    can show it, a person can complete it, and the rebuild costs nothing.
    A part that could not be built is not a failure of the run — it is a
    review-required draft: the generation lands as ``done`` (mirroring the
    post-build unresolved-dimension path below), never ``failed``. Landing
    here as ``failed`` made the saved reading practically undiscoverable
    (buried behind a red error banner, no CadIrRevision for the editor to
    open) even though it was captured specifically so a person could finish
    it and rebuild.

    ``fallback_ir`` — when the 3D solid did not build but the deterministic or
    generative Model-2 drafter still managed a 2D sheet from the same spec —
    is persisted as a normal CadIrRevision, so the editor opens on real,
    patchable geometry instead of a text-only params dump. Returns whether a
    revision was actually created.
    """
    from app.ai.cad_dimension_graph import build_dimension_graph
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.services import studio_queue

    revision_created = False
    try:
        async with factory() as db:
            gen = await db.get(ImageGeneration, gen_uuid)
            if gen is None:
                return False
            stored_solid = dict(solid_result or {"built": False})
            engineering_graph = stored_solid.pop("_engineering_model_graph", None)
            # Деталь не собралась — проверка по листу всё равно сделана, и её
            # вердикты нужнее всего именно здесь: человек дочитывает черновик.
            # Без этого отчёт терялся на каждом прогоне с блокером гейта.
            if engineering_graph is not None and verification and verification.get("items"):
                from app.ai.cad_recognize.verifiers.stage import apply_verification

                try:
                    engineering_graph, _written = apply_verification(
                        engineering_graph, verification, pass_id=f"verify-{gen_uuid}"
                    )
                except Exception as exc:  # noqa: BLE001 — the graph without verdicts still stands
                    logger.warning(
                        "cad_verify_graph_failed", generation_id=str(gen_uuid), error=str(exc)[:200]
                    )
            graph_ref = None
            if engineering_graph is not None:
                from app.services.engineering_model_graph import persist_pipeline_graph

                graph_row = await persist_pipeline_graph(db, engineering_graph)
                graph_ref = {
                    "revision_id": str(graph_row.id),
                    "graph_id": graph_row.graph_id,
                    "revision": graph_row.revision,
                    "canonical_sha256": graph_row.canonical_sha256,
                }
            review_warnings = list(dict.fromkeys(unresolved))
            if build_note:
                review_warnings.append(build_note)
            gen.params = {
                **(gen.params or {}),
                "vectorize_method": "spec",
                "spec": spec,
                "spec_crosscheck": crosscheck,
                **({"spec_verification": verification} if verification else {}),
                "dimension_graph": build_dimension_graph(spec),
                "spec_followup": followup_log,
                "spec_review_warnings": review_warnings,
                "solid_3d": stored_solid,
                "sheet_without_geometry": fallback_ir is None,
                "digitization_status": "review_required",
                "cad_reading": {
                    "spec": spec,
                    "attempts": spec.get("reader_attempts") or [],
                    "reader_models": (
                        pipeline_manifest.get("components", {})
                        .get("spec_reader", {})
                        .get("models", [])
                    ),
                    "followup": followup_log,
                    "crosscheck": crosscheck,
                    "dimension_graph": build_dimension_graph(spec),
                    "unresolved": list(dict.fromkeys(unresolved)),
                },
                "solid_input": (solid_result or {}).get("kernel_input"),
                "cad_pipeline_manifest": pipeline_manifest,
                **({"engineering_model_graph": graph_ref} if graph_ref is not None else {}),
            }
            if fallback_ir is not None:
                from app.ai.cad_ir.schema import ValidationIssueIR
                from app.services import cad_ir_store

                fallback_ir.source.generation_id = str(gen_uuid)
                fallback_ir.digitization_status = "review_required"
                if unresolved:
                    fallback_ir.validation.issues.append(
                        ValidationIssueIR(
                            code="SPEC_READER_UNRESOLVED",
                            severity="warn",
                            level=3,
                            message_ru=(
                                "Геометрия черновика требует решения пользователя: "
                                + "; ".join(dict.fromkeys(unresolved))
                            ),
                        )
                    )
                await cad_ir_store.save_revision(
                    db,
                    gen,
                    fallback_ir,
                    origin="auto",
                    created_by=owner_sub,
                    keep_raster=None,
                    thin_px=2,
                    thick_px=4,
                )
                revision_created = True
            gen.status = ImageGenStatus.done
            gen.error = None
            job = await studio_queue.job_for_generation(db, gen_uuid)
            await studio_queue.mark_job_done(db, job)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — the failure message matters more
        logger.warning("cad_spec_reading_not_stored", error=str(exc)[:200])
        from app.config import settings as _settings

        if _settings.emg_enabled_for("mechanical"):
            raise
    return revision_created


def _unplaced_callouts(solid_result: dict, spec: dict) -> dict:
    """Which read dimensions the drawing does NOT show.

    The old check asked whether the drafted geometry measures the numbers it was
    drafted FROM — which it cannot help but do, so it could only ever cry wolf
    or say nothing. Now that dimensions are measured off the solid, the question
    that carries information is the reverse: the sheet stated these sizes, which
    of them is missing from the drawing?

    A missing callout is not an error. A chamfer note, a roughness symbol and a
    thread designation are all read values that no linear dimension will match,
    and the answer is a review list rather than a gate.
    """
    placed = [
        float(item["value_mm"])
        for item in (solid_result.get("_dimensions") or [])
        if isinstance(item.get("value_mm"), (int, float))
    ]
    from app.ai.cad_recognize.spec_vectorize import _callout_kind

    stated: list[tuple[float, str]] = []
    for dimension in spec.get("dimensions") or []:
        if not isinstance(dimension, dict):
            continue
        text = str(dimension.get("value") or "").strip()
        if _callout_kind(text) is None:
            continue
        value = _spec_num(text)
        if value and value > 0:
            stated.append((value, text))

    def _shown(value: float) -> bool:
        window = max(0.05, value * 0.005)
        return any(abs(value - drawn) <= window for drawn in placed)

    unplaced = sorted({text for value, text in stated if not _shown(value)})
    return {
        "status": "ok" if not unplaced else "partial",
        "read": len(stated),
        "placed": len(placed),
        "unplaced": unplaced[:16],
    }


def _spec_num(text: str) -> float | None:
    from app.ai.cad_recognize.spec_vectorize import _num

    return _num(text)


def _verify_spec_dimensions(ir, spec: dict) -> dict:
    """Advisory reuse of the graph verifier's dimension-vs-geometry idea.

    A from-spec redraw builds its geometry FROM the stated numbers, so this is
    a guard against drafter bugs (a dropped section, a wrong scale) rather than
    a pixel gate: for every dimension the spec stated, does SOME drafted feature
    actually measure that value? Kinds are pooled together deliberately — a
    shaft diameter renders as a vertical step segment, not a circle, so keying
    the check on entity type would cry wolf. Non-blocking; surfaced for review.
    """
    import math

    from app.ai.cad_ir.schema import Arc, Circle, Segment

    scale = ir.scale
    if not scale or scale <= 0:
        return {"status": "scale_unknown", "checked": 0, "matched": 0, "unmatched": []}

    measured: list[float] = []
    for entity in ir.entities:
        if isinstance(entity, Segment):
            measured.append(
                math.hypot(entity.p2.x - entity.p1.x, entity.p2.y - entity.p1.y) * scale
            )
        elif isinstance(entity, (Circle, Arc)):
            measured.append(2.0 * entity.radius * scale)

    stated: list[float] = []
    for body in [spec.get("main_view"), *(spec.get("parts") or [])]:
        if not isinstance(body, dict):
            continue
        for group in ("outer", "bore"):
            for section in body.get(group) or []:
                for key in ("diameter_mm", "length_mm"):
                    value = section.get(key) if isinstance(section, dict) else None
                    if isinstance(value, (int, float)) and value > 0:
                        stated.append(float(value))
        profile = body.get("profile")
        if isinstance(profile, dict):
            for key in ("width_mm", "height_mm", "diameter_mm", "thickness_mm"):
                value = profile.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    stated.append(float(value))

    def _match(value: float) -> bool:
        # 0.5% — the same window the graph verifier uses. The drafter builds
        # geometry FROM these numbers, so anything looser would hide a real
        # drafter bug (a dropped section, a wrong scale) instead of catching it.
        tol = max(0.05, abs(value) * 0.005)
        return any(abs(m - value) <= tol for m in measured)

    unique = sorted({round(value, 2) for value in stated})
    unmatched = [value for value in unique if not _match(value)]
    return {
        "status": "ok" if not unmatched else "mismatch",
        "checked": len(unique),
        "matched": len(unique) - len(unmatched),
        "unmatched": [f"{value:g} мм" for value in unmatched[:12]],
    }


def _drop_in_glyph_segments(entities: list, text_entities: list) -> list:
    """Remove glyph-stroke segments that lie inside a text box.

    Text is deliberately not pre-excluded from tracing (blanking text boxes
    deletes the geometry the dimension text sits on), so glyph strokes arrive
    as tiny segments and are dropped here. Two guards keep this from ever
    eating real geometry when a text box is wrong:

    * a box far taller than the sheet's typical text height is a mis-snapped
      label that swallowed geometry — it is ignored, never used to delete; and
    * only a stroke SHORTER than the box's own text height is removed, so a
      long line (a shaft body edge, a dimension line) that merely passes
      through a label survives even when the box is oversized.
    """
    import math

    boxes = [t.source_region for t in text_entities if getattr(t, "source_region", None)]
    if not boxes:
        return list(entities)
    heights = sorted(box.y1 - box.y0 for box in boxes)
    median_h = heights[len(heights) // 2] if heights else 0.0
    usable = [box for box in boxes if median_h <= 0 or (box.y1 - box.y0) <= 3.0 * median_h]

    def _is_glyph_stroke(seg) -> bool:
        length = math.hypot(seg.p2.x - seg.p1.x, seg.p2.y - seg.p1.y)
        for box in usable:
            if (
                box.x0 - 1.0 <= seg.p1.x <= box.x1 + 1.0
                and box.y0 - 1.0 <= seg.p1.y <= box.y1 + 1.0
                and box.x0 - 1.0 <= seg.p2.x <= box.x1 + 1.0
                and box.y0 - 1.0 <= seg.p2.y <= box.y1 + 1.0
                and length <= 1.5 * (box.y1 - box.y0)
            ):
                return True
        return False

    return [e for e in entities if not (e.type == "segment" and _is_glyph_stroke(e))]


def _ocr_text_entities(image_bytes: bytes, lenient: bool = False):
    """OCR → (TextEntity list, exclusion boxes for the recognizer). Only
    confident, text-shaped reads become entities; geometry misread as glyphs
    is left for the recognizer to trace; unreadable smudges are excluded from
    tracing but never shipped as garbage text. ``lenient`` keeps low-conf
    text-shaped reads (VLM enrichment will re-read them)."""
    from app.ai.cad_ir.schema import Point, SourceRegion, TextEntity
    from app.ai.text_preserve import detect_text_regions

    # glyphs_only: this caller ships region.text as a TextEntity, so the
    # string has to be right, and on a full technical sheet tesseract's
    # layout analysis competes with the linework and loses.
    classified = [
        (region, _classify_ocr_region(region, lenient=lenient))
        for region in detect_text_regions(image_bytes, glyphs_only=True)
    ]
    # Height sanity (2026-07-17, user report "огромный текст"): tesseract
    # sometimes merges hatching/dimension strokes into one tall region, and
    # rendering that box height verbatim paints giant labels over the
    # drawing. Judge every text box against the sheet's own median text
    # height: an outlier ≥2.5× the median is a merged region → demote to
    # smudge (excluded, not drawn); survivors get their render height clamped
    # to 2× the median. ЕСКД text on one sheet simply doesn't vary 3×.
    text_heights = sorted(r.h for r, kind in classified if kind == "text")
    median_h = text_heights[len(text_heights) // 2] if text_heights else 0

    entities = []
    boxes: list[tuple[int, int, int, int]] = []
    for region, kind in classified:
        if kind == "geometry":
            continue  # trace it as linework, don't exclude
        boxes.append((region.x, region.y, region.x + region.w, region.y + region.h))
        if kind != "text":
            continue  # exclude the box, but ship no garbage TextEntity
        if median_h and region.h >= 2.5 * median_h and len(text_heights) >= 5:
            continue  # merged-region outlier: keep the exclusion, drop the label
        height = float(max(region.h, 4))
        if median_h:
            height = min(height, 2.0 * median_h)
        entities.append(
            TextEntity(
                position=Point(x=float(region.x), y=float(region.y + region.h)),
                text=region.text.strip(),
                height=height,
                confidence=max(0.0, min(1.0, region.conf / 100.0)),
                origin="cv",
                source_region=SourceRegion(
                    x0=float(region.x),
                    y0=float(region.y),
                    x1=float(region.x + region.w),
                    y1=float(region.y + region.h),
                ),
                evidence=[f"ocr:conf={region.conf:.0f}"],
            )
        )
    return entities, boxes


_VLM_ENRICH_CONFIDENCE_THRESHOLD = 0.75


async def _enrich_text_with_vlm(text_entities: list, source_bytes: bytes) -> None:
    """Escalate low-confidence OCR text to a VLM crop read (Ф4.1), attaching
    ranked alternatives in place. Bounded by MAX_CROP_READS_PER_RUN; a VLM
    failure on one crop never aborts the batch (read_crop_hypotheses already
    degrades to []) or the pipeline."""
    from app.ai.cad_hypothesis import apply_vlm_readings
    from app.ai.vlm_dimensions import (
        MAX_CROP_READS_PER_RUN,
        crop_bytes_for_region,
        read_crop_hypotheses,
    )

    candidates = [
        e
        for e in text_entities
        if e.confidence < _VLM_ENRICH_CONFIDENCE_THRESHOLD and e.source_region is not None
    ][:MAX_CROP_READS_PER_RUN]
    for entity in candidates:
        crop = crop_bytes_for_region(source_bytes, entity.source_region)
        if crop is None:
            continue
        readings = await read_crop_hypotheses(crop, confidential=True)
        if readings:
            apply_vlm_readings(entity, readings)


_VLM_LINE_BUDGET = 15


async def _enrich_lines_with_vlm(ir, source_bytes: bytes) -> None:
    """Escalate ambiguous thin-stroke Segments to a VLM line classification
    (Ф4.3), attaching geometric alternatives in place. Bounded budget; one
    failed crop never aborts the rest."""
    from app.ai.cad_hypothesis import apply_line_hypotheses
    from app.ai.cad_ir.schema import Segment
    from app.ai.vlm_dimensions import classify_line_hypotheses, crop_bytes_for_bbox

    candidates = [
        e
        for e in ir.entities
        if isinstance(e, Segment) and e.width_class == "thin" and e.assurance != "human_approved"
    ][:_VLM_LINE_BUDGET]
    for entity in candidates:
        x0, y0 = min(entity.p1.x, entity.p2.x), min(entity.p1.y, entity.p2.y)
        x1, y1 = max(entity.p1.x, entity.p2.x), max(entity.p1.y, entity.p2.y)
        crop = crop_bytes_for_bbox(source_bytes, x0, y0, x1, y1)
        if crop is None:
            continue
        result = await classify_line_hypotheses(crop, confidential=True)
        if result.get("line_readings"):
            apply_line_hypotheses(entity, result)


def _assess_export_fidelity(
    ir, ink, keep_raster, thin_px: int, thick_px: int, *, draw_text: bool = False
) -> None:
    """Measure only geometry that will actually reach DXF.

    Text source boxes represented by structured text/dimension entities are
    evaluated semantically by confidence/review rules, not by font-pixel
    identity. Every other source-ink component missed by the vector render
    becomes an explicit unresolved region and blocks exactness.
    """
    import io

    import cv2
    import ezdxf
    import numpy as np

    from app.ai.cad_ir.dxf_render import render_ir_to_dxf
    from app.ai.cad_ir.png_render import rasterize_entities
    from app.ai.cad_ir.schema import SourceRegion, UnresolvedRegion
    from app.ai.cad_recognize.verify import score_coverage
    from app.ai.drawing_vectorize import _coverage_dilate_px

    ink_bool = np.asarray(ink) > 0
    h, w = ink_bool.shape[:2]
    geometry_ink = ink_bool.copy()
    vector_entities = []
    for entity in ir.entities:
        if entity.type in ("text", "annotation"):
            region = entity.source_region
            if region is not None:
                x0, y0 = max(0, int(region.x0)), max(0, int(region.y0))
                x1, y1 = min(w, int(region.x1)), min(h, int(region.y1))
                geometry_ink[y0:y1, x0:x1] = False
            continue
        vector_entities.append(entity)

    score = score_coverage(
        vector_entities,
        geometry_ink,
        keep_raster=None,
        thin_px=thin_px,
        thick_px=thick_px,
    )
    ir.validation.coverage_recall = score.recall
    ir.validation.coverage_precision = score.precision
    ir.validation.vector_recall = score.recall
    ir.validation.vector_precision = score.precision
    ir.validation.raster_passthrough_fraction = (
        round(
            float((ink_bool & np.asarray(keep_raster).astype(bool)).sum())
            / max(int(ink_bool.sum()), 1),
            4,
        )
        if keep_raster is not None
        else 0.0
    )

    if draw_text:
        from app.ai.cad_ir.png_render import render_ir_to_png

        rendered = render_ir_to_png(
            ir, keep_raster=None, thin_px=thin_px, thick_px=thick_px, draw_text=True
        )
        arr = np.frombuffer(rendered, dtype=np.uint8)
        decoded_ren = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        drawn = (
            (decoded_ren < 128)
            if decoded_ren is not None
            else (rasterize_entities(vector_entities, w, h, thin_px, thick_px) < 128)
        )
    else:
        drawn = rasterize_entities(vector_entities, w, h, thin_px, thick_px) < 128
    radius = _coverage_dilate_px(h, w)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    drawn_grown = cv2.dilate(drawn.astype(np.uint8), kernel) > 0
    missed = (geometry_ink & ~drawn_grown).astype(np.uint8)
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(missed, connectivity=8)
    min_pixels = max(8, round(w * h * 0.000002))
    unresolved = []
    for index in range(1, count):
        x, y, width, height, area = [int(v) for v in stats[index]]
        if area < min_pixels:
            continue
        unresolved.append(
            UnresolvedRegion(
                region=SourceRegion(
                    x0=float(x), y0=float(y), x1=float(x + width), y1=float(y + height)
                ),
                reason="unvectorized_ink",
                ink_pixels=area,
            )
        )
    ir.unresolved_regions = unresolved

    try:
        data = render_ir_to_dxf(ir)
        ezdxf.read(io.StringIO(data.decode("utf-8")))
        ir.validation.dxf_reopens = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_trace_dxf_reopen_failed", error=str(exc)[:160])
        ir.validation.dxf_reopens = False


async def _run(generation_id: str, task_id: str | None) -> dict:
    from app.ai.cad_ir import CadIR, SourceInfo
    from app.ai.cad_ir.schema import SheetInfo
    from app.ai.cad_recognize import CvRecognizer
    from app.ai.cad_recognize.dimensions import reconstruct_dimensions
    from app.ai.cad_recognize.technical_vectorizer import TechnicalVectorizerRecognizer
    from app.ai.cad_recognize.verify import apply_to_ir, arbitrate_recognition, score_coverage
    from app.ai.cad_validate import validate_ir
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import cad_ir_store, studio_queue
    from app.storage import download_file, upload_file

    factory = _get_session_factory()
    gen_uuid = uuid.UUID(generation_id)

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if not gen:
            return {"error": "generation not found"}
        job = await studio_queue.job_for_generation(db, gen_uuid)
        if gen.status == ImageGenStatus.cancelled:
            return {"cancelled": True}
        gen.status = ImageGenStatus.running
        gen.celery_task_id = task_id
        await studio_queue.mark_job_running(db, job, task_id=task_id)
        await db.commit()
        owner_sub = gen.owner_sub
        description = (gen.prompt or "").strip()
        params = dict(gen.params or {})
        source_paths = list(gen.source_image_paths or [])
        # Ancestry for pixel provenance: when the source is a previous
        # diffusion result, remember what THAT generation was made from.
        parent_operation: str | None = None
        parent_source_path: str | None = None
        if params.get("source_generation_id"):
            try:
                parent = await db.get(
                    ImageGeneration, uuid.UUID(str(params["source_generation_id"]))
                )
                if parent:
                    parent_operation = parent.operation
                    parent_source_path = (parent.source_image_paths or [None])[0]
            except Exception as _exc:  # noqa: BLE001 — best-effort ancestry
                logger.warning("parent_lookup_failed", error=str(_exc))

    from app.ai.cad_process_log import (
        install_cad_process_recorder,
        reset_cad_process_recorder,
    )

    async def _record(
        stage: str,
        status: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        await _append_cad_process_event(gen_uuid, stage, status, message, details)

    recorder_token = install_cad_process_recorder(_record)

    async def _summary(spec: dict[str, Any] | None) -> dict[str, Any]:
        """Одной записью: что прочитано, что под ревью, что потеряно и почему.

        Журнал прогона — это 141 событие; понять по нему, чем кончилось дело,
        можно было только прочитав всё подряд. Итог должен читаться сразу, а не
        собираться глазами.
        """
        body = (spec or {}).get("main_view") or {}
        outer = [item for item in (body.get("outer") or []) if isinstance(item, dict)]
        return {
            "outer_sections": len(outer),
            "bore_sections": len(body.get("bore") or []),
            "dimensions": len((spec or {}).get("dimensions") or []),
            "annotations": len((spec or {}).get("annotations") or []),
            "review_required": [
                index + 1 for index, item in enumerate(outer) if item.get("review_required")
            ],
            "dropped": list((spec or {}).get("geometry_validation_errors") or [])[:6],
            "unresolved": list((spec or {}).get("unresolved") or [])[:6],
            "observation_only": bool((spec or {}).get("observation_only")),
        }

    async def _fail(message: str, spec: dict[str, Any] | None = None) -> dict:
        from app.tasks.image_generation import _mark_failed

        await _record("pipeline.summary", "failed", "Итог прогона", await _summary(spec))
        await _record("pipeline", "failed", message, {"terminal": True})
        await _mark_failed(gen_uuid, message, owner_sub)
        return {"error": message}

    try:
        import hashlib

        from app.ai.cad_digitization_type import resolve_digitization_type

        requested_vectorize_method = str(
            params.get("requested_vectorize_method") or params.get("vectorize_method") or "trace"
        )
        vectorize_method = str(params.get("vectorize_method") or "trace")
        digitization_type = resolve_digitization_type(
            str(params.get("digitization_type") or "auto")
        )
        requested_profile = (
            digitization_type.profile
            if digitization_type.explicit
            else str(params.get("digitization_profile") or "auto")
        )
        await _record(
            "pipeline",
            "started",
            "Оцифровка запущена",
            {
                "task_id": task_id,
                "method": vectorize_method,
                "digitization_type": digitization_type.normalized,
                "domain_profile": requested_profile,
                "read_passes": int(params.get("read_passes") or 5),
            },
        )
        description_mode = vectorize_method == "text_spec" and bool(description)
        if not source_paths and not description_mode:
            return await _fail("Для оцифровки нужен исходный скан/фото.")
        content = download_file(source_paths[0]) if source_paths else b""
        raw_source = content
        source_sha256 = hashlib.sha256(
            content if content else description.encode("utf-8")
        ).hexdigest()
        await _record(
            "source.load",
            "completed",
            "Исходник загружен",
            {
                "bytes": len(content),
                "sha256": source_sha256,
                "kind": "description" if description_mode else "image",
            },
        )

        async def _sync_vectorize_result_to_document(
            resolved_method: str,
            summary_payload: dict[str, Any],
        ) -> None:
            """Back-sync finished CAD vectorization links/specs to source Document & Drawing."""
            from app.db.models import Document as _DocModel
            from app.db.models import Drawing as _DrwModel

            async with factory() as _sdb:
                _gen_row = await _sdb.get(ImageGeneration, gen_uuid)
                if _gen_row is None:
                    return
                _gparams = _gen_row.params or {}
                _dxf_ready = bool(_gparams.get("dxf_path"))
                _solid_built = bool((_gparams.get("solid_3d") or {}).get("built"))
                _meta_update = {
                    "status": "done" if (_dxf_ready or _solid_built) else "blocked",
                    "generation_id": str(gen_uuid),
                    "resolved_method": resolved_method,
                    "dxf_ready": _dxf_ready,
                    "solid_3d_built": _solid_built,
                    **{
                        k: v
                        for k, v in summary_payload.items()
                        if k
                        in (
                            "entities_total",
                            "sheet_format",
                            "solid_3d_built",
                            "stamp_hints",
                            "source_mode",
                        )
                    },
                }
                if _gen_row.source_document_id is not None:
                    _doc_row = await _sdb.get(_DocModel, _gen_row.source_document_id)
                    if _doc_row is not None:
                        _doc_row.metadata_ = _json_sanitize(
                            {
                                **(_doc_row.metadata_ or {}),
                                "cad_generation_id": str(gen_uuid),
                                "cad_vectorization": _meta_update,
                            }
                        )
                _drw_id_raw = (_gen_row.params or {}).get("drawing_id")
                if _drw_id_raw:
                    try:
                        _drw_row = await _sdb.get(_DrwModel, uuid.UUID(str(_drw_id_raw)))
                        if _drw_row is not None:
                            _drw_meta = dict(_drw_row.metadata_ or {})
                            _drw_meta["cad_generation_id"] = str(gen_uuid)
                            _drw_meta["cad_vectorization"] = _meta_update
                            if summary_payload.get("views_spec"):
                                _drw_meta["views_spec"] = summary_payload["views_spec"]
                            _drw_row.metadata_ = _json_sanitize(_drw_meta)
                    except Exception as _sync_exc:  # noqa: BLE001
                        logger.debug("vectorize_drawing_sync_failed", error=str(_sync_exc))
                await _sdb.commit()

        # Adaptive `auto` mode:
        #   Variant 1: native vector PDF -> lossless direct PDF -> CadIR / DXF / SVG (<0.3s CPU)
        #   Variant 2: raster image or scanned PDF -> `views` (full part/assembly params + 2D/3D)
        if vectorize_method == "auto":
            if raw_source.startswith(b"%PDF"):
                from app.ai.cad_recognize.pdf_vector_extractor import (
                    extract_cad_ir_from_vector_pdf,
                    inspect_pdf_vector_page,
                )

                _page_idx = int(params.get("pdf_page", 0))
                _pdf_dpi = int(params.get("pdf_dpi", 300))
                _inspection = inspect_pdf_vector_page(raw_source, page_index=_page_idx)
                if _inspection.is_vector_drawing:
                    await _record(
                        "pipeline.route",
                        "completed",
                        (
                            f"Обнаружен векторный PDF ({_inspection.primitive_count} примитивов, "
                            f"{_inspection.text_span_count} надписей) — прямой экспорт в CAD IR / DXF"
                        ),
                        {"from_method": "auto", "to_method": "pdf_vector"},
                    )
                    vec_ir, rendered_png, pdf_vec_report = extract_cad_ir_from_vector_pdf(
                        raw_source,
                        page_index=_page_idx,
                        dpi=_pdf_dpi,
                        source_sha256=source_sha256,
                        sheet_format_hint=params.get("sheet_format") or None,
                    )
                    norm_src_path = f"studio/{owner_sub}/cad/{generation_id}/source_pdf_page.png"
                    try:
                        upload_file(rendered_png, norm_src_path, content_type="image/png")
                    except Exception as _up_exc:  # noqa: BLE001
                        logger.warning("pdf_vector_source_png_upload_failed", error=str(_up_exc))
                        norm_src_path = ""
                    async with factory() as db:
                        gen = await db.get(ImageGeneration, gen_uuid)
                        if gen is None:
                            return await _fail("Запись прогона не найдена")
                        gen.params = _json_sanitize(
                            {
                                **(gen.params or {}),
                                "vectorize_method": "pdf_vector",
                                "requested_vectorize_method": "auto",
                                "pdf_vector_report": pdf_vec_report,
                                **(
                                    {"normalized_source_path": norm_src_path}
                                    if norm_src_path
                                    else {}
                                ),
                            }
                        )
                        await cad_ir_store.save_revision(
                            db,
                            gen,
                            vec_ir,
                            origin="auto",
                            created_by=owner_sub,
                            keep_raster=None,
                            draw_text=True,
                        )
                        gen.status = ImageGenStatus.done
                        job = await studio_queue.job_for_generation(db, gen_uuid)
                        await studio_queue.mark_job_done(db, job)
                        await db.commit()
                    await _sync_vectorize_result_to_document("pdf_vector", pdf_vec_report)
                    await _record(
                        "pipeline",
                        "completed",
                        (
                            f"Векторный PDF конвертирован в CAD: {pdf_vec_report['entities_total']} сущностей "
                            f"(отрезков: {pdf_vec_report['segments']}, текстов: {pdf_vec_report['texts']})"
                        ),
                        {"terminal": True, **pdf_vec_report},
                    )
                    return {"pdf_vector": True, **pdf_vec_report}
                await _record(
                    "pipeline.route",
                    "completed",
                    "PDF является сканом без векторных примитивов — переключено на построение 3D через CAD API (FreeCAD)",
                    {"from_method": "auto", "to_method": "cad_api"},
                )
                vectorize_method = "cad_api"
            else:
                await _record(
                    "pipeline.route",
                    "completed",
                    "Растровый чертёж — переключено на построение 3D через CAD API (FreeCAD)",
                    {"from_method": "auto", "to_method": "cad_api"},
                )
                vectorize_method = "cad_api"

        _precomputed_vector_reading: Any | None = None
        _pdf_vec_report_for_3d: dict[str, Any] | None = None
        _skip_vector_raster_prep = False
        if vectorize_method in ("cad_api", "cad_native", "cad_agent") and raw_source.startswith(
            b"%PDF"
        ):
            from app.ai.cad_api_constructor.vector_context import reading_from_cad_ir
            from app.ai.cad_recognize.pdf_vector_extractor import (
                extract_cad_ir_from_vector_pdf,
                inspect_pdf_vector_page,
            )

            _page_idx = int(params.get("pdf_page", 0))
            _pdf_dpi = int(params.get("pdf_dpi", 300))
            _inspection = inspect_pdf_vector_page(raw_source, page_index=_page_idx)
            if _inspection.is_vector_drawing:
                vec_ir, rendered_png, _pdf_vec_report_for_3d = extract_cad_ir_from_vector_pdf(
                    raw_source,
                    page_index=_page_idx,
                    dpi=_pdf_dpi,
                    source_sha256=source_sha256,
                    sheet_format_hint=params.get("sheet_format") or None,
                )
                _precomputed_vector_reading = reading_from_cad_ir(vec_ir, rendered_png=rendered_png)
                content = rendered_png
                _skip_vector_raster_prep = True
                await _record(
                    "pipeline.route",
                    "completed",
                    (
                        f"Векторный PDF ({_inspection.primitive_count} примитивов, "
                        f"{_inspection.text_span_count} надписей) → точный экстракт векторного контекста для {vectorize_method}"
                    ),
                    {
                        "from_method": "pdf_vector",
                        "to_method": vectorize_method,
                        **_pdf_vec_report_for_3d,
                    },
                )

        if content.startswith(b"%PDF"):
            try:
                content = _pdf_page_to_png(
                    content,
                    page_index=int(params.get("pdf_page", 0)),
                    dpi=int(params.get("pdf_dpi", 300)),
                )
            except Exception as exc:  # noqa: BLE001
                return await _fail(f"Не удалось подготовить страницу PDF: {exc}")

        # Stage 0.9: dewarp a phone photo to a straight-on sheet view, dropping
        # the desk/binding background before anything is traced. No-op for a
        # clean scan (no confident paper quad).
        if content and not _skip_vector_raster_prep:
            content = _dewarp_photo(content)
            await _record(
                "source.normalize",
                "completed",
                "Нормализация и dewarp исходника завершены",
                {"bytes": len(content)},
            )
        # Stage 0.95: грубый лист (основная линия тоньше, чем нужно
        # проверяльщикам) увеличивается SeedVR2 в локальном ComfyUI перед
        # чтением (план, E17): ридер читает не хуже, проверка по листу из «не
        # измеримо» становится почти как на 300 dpi и ловит выдумки ридера.
        # Любой отказ — исходник, как без апскейла; исходник хранится рядом.
        upscale_report: dict[str, Any] | None = None
        # Метод `views` меряет контуры и надписи по тому же листу: на грубом
        # (планка 600 px, линия 2 px) замкнутого контура не находилось вовсе.
        if _skip_vector_raster_prep:
            await _record(
                "source.upscale",
                "skipped",
                "Исходник рендерится напрямую из векторного PDF — апскейл не требуется",
                {"vector_pdf": True},
            )
        elif content and vectorize_method in (
            "spec",
            "views",
            "cad_api",
            "cad_native",
            "cad_agent",
        ):
            import asyncio as _asyncio

            from app.ai.cad_recognize.sheet_upscale import upscale_options, upscale_sheet
            from app.api.ai_settings import get_ai_config
            from app.config import settings as _upscale_settings

            # Галочка прогона → настройки оператора (Настройки → Данные) →
            # CAD_AUTO_UPSCALE; числа — из настроек в пределах LIMITS.
            options = upscale_options(
                params,
                get_ai_config(),
                env_enabled=_upscale_settings.cad_auto_upscale,
                env_timeout_s=_upscale_settings.cad_upscale_timeout_s,
            )
            if not options.enabled:
                await _record(
                    "source.upscale",
                    "skipped",
                    "Улучшение листа выключено"
                    + (
                        " для этого прогона" if options.enabled_source == "run" else " в настройках"
                    ),
                    {"options": options.as_event()},
                )
            else:
                _skip_cad_api_highres = False
                _src_w, _src_h = 0, 0
                if vectorize_method in ("cad_api", "cad_native", "cad_agent"):
                    try:
                        import io as _io

                        from PIL import Image as _PILImage

                        with _PILImage.open(_io.BytesIO(content)) as _im:
                            _src_w, _src_h = _im.size
                        if max(_src_w, _src_h) >= 1400:
                            _skip_cad_api_highres = True
                    except Exception:  # noqa: BLE001
                        _skip_cad_api_highres = False
                if _skip_cad_api_highres:
                    await _record(
                        "source.upscale",
                        "skipped",
                        f"Исходник уже достаточного разрешения для CAD API ({_src_w}×{_src_h} px) — диффузионный апскейл пропущен",
                        {
                            "width_px": _src_w,
                            "height_px": _src_h,
                            "options": options.as_event(),
                        },
                    )
                else:
                    upscaled = await _asyncio.to_thread(
                        upscale_sheet,
                        content,
                        comfy_url=_upscale_settings.comfyui_url,
                        timeout_s=options.timeout_s,
                        min_line_px=options.min_line_px,
                        max_factor=options.max_factor,
                        min_agreement=options.min_agreement,
                    )
                    upscale_report = {**upscaled.as_event(), "options": options.as_event()}
                    if upscaled.applied:
                        original_path = f"image-gen/{owner_sub or 'shared'}/{generation_id}_normalized_original.png"
                        upload_file(content, original_path, "image/png")
                        upscale_report["original_path"] = original_path
                        content = upscaled.content
                    await _record(
                        "source.upscale",
                        "completed",
                        (
                            f"Лист улучшен перед чтением: {upscaled.reason}"
                            if upscaled.applied
                            else f"Лист не увеличивался: {upscaled.reason}"
                        ),
                        upscale_report,
                    )
        normalized_source_path = None
        normalized_source_sha256 = source_sha256
        if content:
            normalized_source_path = (
                f"image-gen/{owner_sub or 'shared'}/{generation_id}_normalized.png"
            )
            normalized_source_sha256 = hashlib.sha256(content).hexdigest()
            upload_file(content, normalized_source_path, "image/png")
        from app.ai.cad_pipeline_manifest import build_cad_pipeline_manifest

        pipeline_manifest = build_cad_pipeline_manifest(
            profile=requested_profile,
            method=str(params.get("vectorize_method") or "trace"),
            source_sha256=source_sha256,
            input_kind="description" if description_mode else "source_image",
            digitization_type=digitization_type.normalized,
        )
        # Persist the exact component/model snapshot before inference starts so
        # failed and interrupted attempts remain reproducible in the UI too.
        async with factory() as db:
            manifest_gen = await db.get(ImageGeneration, gen_uuid)
            if manifest_gen:
                manifest_gen.params = {
                    **(manifest_gen.params or {}),
                    "cad_pipeline_manifest": pipeline_manifest,
                    **(
                        {"pdf_vector_report": _pdf_vec_report_for_3d}
                        if _pdf_vec_report_for_3d
                        else {}
                    ),
                    # Улучшен ли лист перед чтением и почему (E17) — рядом
                    # путь исходника, если на чтение ушёл увеличенный лист.
                    **({"source_upscale": upscale_report} if upscale_report else {}),
                    **(
                        {
                            "normalized_source_path": normalized_source_path,
                            "normalized_source_sha256": normalized_source_sha256,
                        }
                        if normalized_source_path
                        else {}
                    ),
                }
                await db.commit()
        await _record(
            "pipeline.manifest",
            "completed",
            "Снимок маршрута и версий компонентов сохранён",
            {
                "config_sha256": pipeline_manifest.get("config_sha256"),
                "spec_reader": (pipeline_manifest.get("components", {}).get("spec_reader", {})),
            },
        )

        # Three non-trace drafting workflows, kept explicitly separate:
        #   "spec"      — the production «По описанию» path: Model 1 (VLM)
        #                 READS the source image into a structured spec,
        #                 Model 2 (deterministic-first) DRAFTS clean geometry.
        #                 A redraw, not a pixel copy — no image-domain gap.
        #   "graph"     — API-ONLY experiment (2026-07-25: removed from both
        #                 UIs). A whole-sheet VLM coordinate reader emits a
        #                 full EngineeringDrawingGraph, gated fail-closed by
        #                 independent verifiers. Every live run on a real sheet
        #                 has failed (see CAD_DRAWING_GRAPH_PLAN.md): universal
        #                 VLMs do not emit accurate whole-sheet coordinates.
        #                 Kept only until its view/relation contract has been
        #                 harvested into EngineeringDrawingSpec.
        #   "text_spec" — draft from a free-text ТЗ (no source image). NOT a
        #                 digitizing method; the UI offers it as its own
        #                 workflow, shown only when no sheet is attached.
        # "trace" is the auxiliary pixel path below: it is kept for classes the
        # spec drafter cannot express yet and as a verification surface, not as
        # the way to reach an exact ЕСКД redraw.
        if (
            vectorize_method in ("spec", "views", "cad_api", "cad_native")
            and digitization_type.normalized == "mechanical_assembly"
        ):
            # Сборка (план, X5/Ф6): по сборочному чертежу 3D сборки не
            # восстановить, но состав — позиции и их строки спецификации —
            # читается. Раньше такой прогон отказывал целиком.
            from app.ai.cad_recognize.assembly_positions import read_assembly

            specification = download_file(source_paths[1]) if len(source_paths) > 1 else None
            try:
                assembly = await read_assembly(content, specification)
            except Exception as exc:  # noqa: BLE001 — чтение сборки не валит прогон
                return await _fail(f"Сборку прочитать не удалось: {str(exc)[:200]}")
            # Позиции по полкам выносок листа (Ф2 `leader_label`): модель
            # выписывает номера со всего листа, лист их подтверждает.
            from app.ai.cad_recognize.verifiers.leader_label import (
                position_verdicts,
                read_sheet_positions,
            )

            try:
                on_sheet = await read_sheet_positions(content)
            except Exception as exc:  # noqa: BLE001 — проверка не валит прогон
                on_sheet = {"positions": [], "shelves": 0, "error": str(exc)[:200]}
            position_checks = position_verdicts(
                assembly["positions"],
                on_sheet["positions"],
                assembly.get("rows_without_position") or [],
            )
            assembly["sheet_positions"] = {
                "shelves": on_sheet.get("shelves", 0),
                "read": sorted({item["position"] for item in on_sheet["positions"]}),
                **({"error": on_sheet["error"]} if on_sheet.get("error") else {}),
            }
            await _record(
                "assembly.shelves",
                "completed" if not on_sheet.get("error") else "failed",
                (
                    f"Полок выносок на листе {on_sheet.get('shelves', 0)}; "
                    f"подтверждено позиций "
                    f"{sum(1 for item in position_checks if item['status'] == 'confirmed' and item['kind'] == 'assembly_position')}"
                    f" из {len(assembly['positions'])}"
                ),
                assembly["sheet_positions"],
            )
            await _record(
                "assembly.positions",
                "completed",
                (
                    f"Позиций на чертеже {len(assembly['positions'])}, строк спецификации "
                    f"{assembly['rows']}; связано {len(assembly['linked'])}"
                ),
                {
                    key: assembly[key]
                    for key in (
                        "positions_without_row",
                        "rows_without_position",
                        "duplicated_rows",
                        "link_rate",
                        "specification_source",
                    )
                },
            )
            await _store_assembly_reading(
                factory,
                gen_uuid,
                assembly,
                verification={
                    "items": position_checks,
                    "summary": _verdict_summary(position_checks),
                    "frame": None,
                    "notes": [],
                }
                if position_checks
                else None,
            )
            await _record(
                "pipeline",
                "completed",
                "Сборка: состав прочитан, 3D сборки по чертежу не строится",
                {"terminal": True},
            )
            return {"assembly": assembly}
        domain_reader = _DOMAIN_READERS.get(digitization_type.normalized)
        # Non-3D schematic types (P&ID, electrical, hydraulic) requested with
        # `views` cannot form a 3D solid: route them cleanly to flat 2D drafting
        # instead of failing with "rotation body not found".
        if vectorize_method in (
            "views",
            "cad_api",
            "cad_native",
        ) and digitization_type.normalized in (
            "electrical_scheme",
            "hydraulic_scheme",
            "pid_scheme",
        ):
            await _record(
                "pipeline.route",
                "completed",
                f"Тип «{digitization_type.normalized}» является 2D-схемой — переключено на плоскую 2D-векторизацию",
                {"from_method": vectorize_method, "to_method": "flat_svg"},
            )
            vectorize_method = "flat_svg"

        async def _execute_flat_svg() -> dict:
            import asyncio as _asyncio

            from app.ai.cad_flat import run_flat_svg_pipeline
            from app.ai.cad_flat.pipeline import _clean_sheet_for_svg
            from app.ai.cad_flat.raster_guard import apply_raster_guard
            from app.ai.cad_ir.svg_render import render_ir_to_svg
            from app.ai.gpu_auto_switch import precision_task_session
            from app.ai.schemas import AITask as _AITask
            from app.config import settings as _flat_settings
            from app.services import cad_ir_store

            await _record(
                "flat_svg",
                "started",
                "Плоская 2D-векторизация листа через Unlimited-SVG (ComfyUI)",
                {"checkpoint": _flat_settings.unlimited_svg_checkpoint},
            )
            try:
                flat_result = await _asyncio.to_thread(
                    run_flat_svg_pipeline,
                    content,
                    generation_id=generation_id,
                    comfy_url=_flat_settings.comfyui_url,
                    checkpoint=_flat_settings.unlimited_svg_checkpoint,
                    timeout_s=_flat_settings.unlimited_svg_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 — fail explicitly without silent fallback
                logger.exception("cad_flat_svg_failed", generation_id=generation_id)
                return await _fail(f"Плоский режим (2D): {type(exc).__name__}: {str(exc)[:240]}")

            raw_svg_path = f"image-gen/{owner_sub or 'shared'}/{generation_id}_unlimited_raw.svg"
            upload_file(flat_result.raw_svg_bytes, raw_svg_path, "image/svg+xml")

            import cv2 as _cv2
            import numpy as _np

            _dec = _cv2.imdecode(_np.frombuffer(content, dtype=_np.uint8), _cv2.IMREAD_COLOR)
            _cleaned = (_clean_sheet_for_svg(_dec) if _dec is not None else content) or content

            # Single precision GPU session for the Main Technical Model ("Инженер-Конструктор"):
            # 1) whole-sheet engineering passport (sheet_class, stamp fields, critical labels),
            # 2) batch VLM crop OCR + stamp cleansing,
            # 3) deterministic geometry refinement + Engineer-Constructor coordination,
            # 4) 2x zoomed recovery on missed zones,
            # 5) side-by-side constructor audit on the complete rendered 2D sheet.
            vlm_text_count = 0
            text_source = "unlimited_svg"
            vlm_text_error: str | None = None
            refine_stats: dict[str, int] = {}
            zone_stats: dict[str, int] = {}
            blueprint_dict: dict[str, Any] = {}
            audit_dict: dict[str, Any] = {}
            _img_h, _img_w = (_dec.shape[0], _dec.shape[1]) if _dec is not None else (1000, 1400)
            _flat_thin_px = 1 if max(_img_w, _img_h) < 2000 else 2
            _flat_thick_px = 2 if max(_img_w, _img_h) < 2000 else 3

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
            from app.ai.cad_ir.png_render import render_ir_to_png

            blueprint = SheetBlueprint()
            try:
                from app.ai.cad_flat.layer_separation import detect_raster_text_regions
                from app.ai.cad_flat.text_refine import refine_flat_texts_with_vlm
                from app.ai.cad_ir.schema import TextEntity as _TextEntity

                existing_texts = [e for e in flat_result.ir.entities if isinstance(e, _TextEntity)]
                raster_candidates = detect_raster_text_regions(_cleaned, existing_texts)
                if raster_candidates:
                    flat_result.ir.entities.extend(raster_candidates)

                await _record(
                    "flat_svg.blueprint",
                    "started",
                    "Инженер-конструктор (основная техническая модель): анализ листа, надписей и согласование 2D-геометрии",
                    {"raster_text_candidates": len(raster_candidates)},
                )
                async with precision_task_session(
                    _AITask.DRAWING_ANALYSIS_VLM, reason="flat_svg.engineer"
                ):
                    blueprint = await read_sheet_blueprint(_cleaned)
                    blueprint_dict = blueprint.as_dict()
                    vlm_text_count = await refine_flat_texts_with_vlm(flat_result.ir, _cleaned)
                    if vlm_text_count > 0:
                        text_source = "unlimited_svg+vlm_engineer"

                    # Run deterministic geometry refinement + Engineer-Constructor coordination
                    _ref = refine_geometry_against_raster(
                        flat_result.ir, _cleaned, sheet_class=blueprint.sheet_class
                    )
                    stamp_cleaned = cleanse_and_populate_title_block(flat_result.ir, blueprint)
                    refine_stats = {
                        "vertices_snapped": _ref.vertices_snapped,
                        "added_segments": _ref.added_segments,
                        "added_circles": _ref.added_circles,
                        "purged_scribbles": _ref.purged_scribbles,
                        "dash_lines": _ref.dash_lines,
                        "snapped_junctions": _ref.snapped_junctions,
                        "hatch_lines": _ref.hatch_lines,
                        "dim_lines": _ref.dim_lines,
                        "blocks_defined": _ref.blocks_defined,
                        "symmetric_steps": _ref.symmetric_steps,
                        "shoulders_coordinated": _ref.shoulders_coordinated,
                        "dimensions_promoted": _ref.dimensions_promoted,
                        "extension_lines_trimmed": _ref.extension_lines_trimmed,
                        "arrows_emitted": _ref.arrows_emitted,
                        "collinear_pipes_bridged": _ref.collinear_pipes_bridged,
                        "circles_regularized": _ref.circles_regularized,
                        "stamp_cleaned": stamp_cleaned,
                    }

                    # 2x zoomed recovery on large missed ink clusters + critical label check
                    zone_stats = await recover_missed_zones_and_labels(
                        flat_result.ir, _cleaned, blueprint
                    )
                    if zone_stats.get("zone_entities_added", 0) > 0:
                        coord2 = coordinate_engineering_geometry(
                            flat_result.ir, _cleaned, sheet_class=blueprint.sheet_class
                        )
                        refine_stats["dimensions_promoted"] += coord2.dimensions_promoted
                        refine_stats["arrows_emitted"] += coord2.arrows_emitted
                        refine_stats["collinear_pipes_bridged"] += coord2.collinear_pipes_bridged

                    # Visual constructor audit comparing source vs complete redrawn 2D PNG
                    preview_png = render_ir_to_png(
                        flat_result.ir,
                        keep_raster=None,
                        thin_px=_flat_thin_px,
                        thick_px=_flat_thick_px,
                        draw_text=True,
                    )
                    audit_dict = await audit_redrawn_sheet(_cleaned, preview_png, blueprint)
                    audit_recovery = await run_audit_driven_recovery_if_needed(
                        flat_result.ir, _cleaned, blueprint, audit_dict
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
                        coord_extra = audit_recovery.get("coord") or {}
                        refine_stats["dimensions_promoted"] += int(
                            coord_extra.get("dimensions_promoted", 0)
                        )
                        refine_stats["arrows_emitted"] += int(coord_extra.get("arrows_emitted", 0))
                        refine_stats["collinear_pipes_bridged"] += int(
                            coord_extra.get("collinear_pipes_bridged", 0)
                        )

                await _record(
                    "flat_svg.blueprint",
                    "completed",
                    (
                        f"Инженер-конструктор: класс {blueprint.sheet_class}, уточнено надписей {vlm_text_count}, "
                        f"размеров {refine_stats.get('dimensions_promoted', 0)}, "
                        f"стрелок {refine_stats.get('arrows_emitted', 0)}, "
                        f"симметричных ступеней {refine_stats.get('symmetric_steps', 0)}"
                        + (
                            f", оценка {audit_dict['quality_score']}/10"
                            if audit_dict.get("quality_score")
                            else ""
                        )
                    ),
                    {
                        "blueprint": blueprint_dict,
                        "vlm_texts": vlm_text_count,
                        "zones": zone_stats,
                        "audit": audit_dict,
                    },
                )
            except Exception as exc:  # noqa: BLE001 — fallback to deterministic refinement
                vlm_text_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                logger.warning(
                    "cad_flat_vlm_text_failed",
                    generation_id=generation_id,
                    error=vlm_text_error,
                )
                await _record(
                    "flat_svg.blueprint",
                    "warning",
                    f"Инженер-конструктор (VLM) пропущен: {vlm_text_error}",
                    {"error": vlm_text_error},
                )
                if not refine_stats:
                    try:
                        _ref = refine_geometry_against_raster(flat_result.ir, _cleaned)
                        refine_stats = {
                            "vertices_snapped": _ref.vertices_snapped,
                            "added_segments": _ref.added_segments,
                            "added_circles": _ref.added_circles,
                            "purged_scribbles": _ref.purged_scribbles,
                            "dash_lines": _ref.dash_lines,
                            "snapped_junctions": _ref.snapped_junctions,
                            "hatch_lines": _ref.hatch_lines,
                            "dim_lines": _ref.dim_lines,
                            "blocks_defined": _ref.blocks_defined,
                            "symmetric_steps": _ref.symmetric_steps,
                            "shoulders_coordinated": _ref.shoulders_coordinated,
                            "dimensions_promoted": _ref.dimensions_promoted,
                            "extension_lines_trimmed": _ref.extension_lines_trimmed,
                            "arrows_emitted": _ref.arrows_emitted,
                            "collinear_pipes_bridged": _ref.collinear_pipes_bridged,
                            "circles_regularized": _ref.circles_regularized,
                        }
                    except Exception as ref_exc:  # noqa: BLE001
                        logger.warning(
                            "cad_flat_geometry_refine_failed",
                            generation_id=generation_id,
                            error=str(ref_exc)[:200],
                        )

            # Re-evaluate raster guard AFTER text + geometry refinement so coverage
            # metrics, drift, and unresolved_regions reflect the final 2D CadIR.
            try:
                refined_svg = render_ir_to_svg(flat_result.ir)
                flat_result.guard = apply_raster_guard(flat_result.ir, _cleaned, refined_svg)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "cad_flat_guard_recompute_failed",
                    generation_id=generation_id,
                    error=str(exc)[:200],
                )

            flat_summary = _json_sanitize(
                {
                    **flat_result.summary_dict(),
                    "text_source": text_source,
                    "vlm_texts": vlm_text_count,
                    **({"vlm_text_error": vlm_text_error} if vlm_text_error else {}),
                    **refine_stats,
                    **zone_stats,
                    **({"engineer_blueprint": blueprint_dict} if blueprint_dict else {}),
                    **({"engineer_audit": audit_dict} if audit_dict else {}),
                }
            )

            async with factory() as db:
                gen = await db.get(ImageGeneration, gen_uuid)
                if gen is None:
                    return await _fail("Запись прогона не найдена")
                gen.params = _json_sanitize(
                    {
                        **(gen.params or {}),
                        "vectorize_method": "flat_svg",
                        "flat_svg_report": flat_summary,
                        "unlimited_raw_svg_path": raw_svg_path,
                        "digitization_type": digitization_type.normalized,
                        "cad_pipeline_manifest": pipeline_manifest,
                        **(
                            {"normalized_source_path": normalized_source_path}
                            if normalized_source_path
                            else {}
                        ),
                    }
                )
                await cad_ir_store.save_revision(
                    db,
                    gen,
                    flat_result.ir,
                    origin="auto",
                    created_by=owner_sub,
                    keep_raster=None,
                    thin_px=_flat_thin_px,
                    thick_px=_flat_thick_px,
                    draw_text=True,
                )
                gen.status = ImageGenStatus.done
                job = await studio_queue.job_for_generation(db, gen_uuid)
                await studio_queue.mark_job_done(db, job)
                await db.commit()

            await _record(
                "flat_svg",
                "completed",
                (
                    f"Плоский 2D-чертёж собран: {flat_summary['entities_total']} сущностей, "
                    f"покрытие {flat_summary['recall_4px'] * 100:.0f}% (дрейф {flat_summary['drift_med_px']} px), "
                    f"зон к проверке: {len(flat_result.ir.unresolved_regions)}"
                ),
                flat_summary,
            )
            await _record(
                "pipeline",
                "completed",
                "Плоская 2D-векторизация завершена — проверьте чертёж в редакторе",
                {"terminal": True},
            )
            return {"flat_svg": True, **flat_summary}

        if vectorize_method == "flat_svg":
            res_flat = await _execute_flat_svg()
            await _sync_vectorize_result_to_document("flat_svg", res_flat)
            return res_flat

        if vectorize_method == "cad_agent_2d":
            import asyncio as _asyncio

            import cv2 as _cv2
            import numpy as _np

            from app.ai.cad_agent.cancel import is_cad_agent_cancelled
            from app.ai.cad_agent.pipeline import run_cad_agent_2d_pipeline
            from app.ai.cad_agent.trace import CadAgentTracer
            from app.ai.cad_agent.workspace import CadAgentWorkspace
            from app.ai.cad_flat import run_flat_svg_pipeline
            from app.ai.gpu_auto_switch import precision_task_session
            from app.ai.router import ai_router
            from app.ai.schemas import AITask as _AITask
            from app.config import settings as _flat_settings
            from app.services import cad_ir_store

            # Step 1 (GPU-clean): Unlimited-SVG (ComfyUI) BEFORE entering Strata VLM session
            raw_svg_bytes: bytes | None = None
            raw_svg_path: str | None = None
            saved_2d_state = (params or {}).get("cad_agent_state")
            resumed_2d_ws: CadAgentWorkspace | None = None
            if (
                isinstance(saved_2d_state, dict)
                and saved_2d_state.get("generation_id") == generation_id
            ):
                resumed_2d_ws = CadAgentWorkspace.from_state_dict(
                    saved_2d_state, prepared_png=content
                )

            if resumed_2d_ws is None:
                await _record(
                    "cad_agent_2d",
                    "started",
                    "Подготовка 2D-кандидатов через Unlimited-SVG (ComfyUI) перед сессией агента",
                    {"checkpoint": _flat_settings.unlimited_svg_checkpoint},
                )
                try:
                    flat_seed = await _asyncio.to_thread(
                        run_flat_svg_pipeline,
                        content,
                        generation_id=generation_id,
                        comfy_url=_flat_settings.comfyui_url,
                        checkpoint=_flat_settings.unlimited_svg_checkpoint,
                        timeout_s=_flat_settings.unlimited_svg_timeout_s,
                    )
                    raw_svg_bytes = flat_seed.raw_svg_bytes
                    raw_svg_path = (
                        f"image-gen/{owner_sub or 'shared'}/{generation_id}_unlimited_raw.svg"
                    )
                    upload_file(raw_svg_bytes, raw_svg_path, "image/svg+xml")
                except Exception as exc:  # noqa: BLE001 — fail explicitly
                    logger.exception("cad_agent_2d_comfy_failed", generation_id=generation_id)
                    return await _fail(
                        f"2D-агент (кандидаты ComfyUI): {type(exc).__name__}: {str(exc)[:240]}"
                    )

            async def _checkpoint_2d(
                ws_obj: CadAgentWorkspace, trace_list: list[dict[str, Any]]
            ) -> None:
                async with factory() as _db:
                    _g = await _db.get(ImageGeneration, gen_uuid)
                    if _g is not None:
                        _g.params = _json_sanitize(
                            {
                                **(_g.params or {}),
                                "cad_agent_state": ws_obj.to_state_dict(),
                                "cad_agent_trace": list(trace_list),
                            }
                        )
                        await _db.commit()

            tracer_2d = CadAgentTracer(
                generation_id=generation_id,
                owner_sub=owner_sub,
                record_fn=_record,
                upload_fn=upload_file,
            )
            async with precision_task_session(_AITask.DRAWING_ANALYSIS_VLM, reason="cad_agent_2d"):
                res_2d = await run_cad_agent_2d_pipeline(
                    content,
                    raw_svg_bytes=raw_svg_bytes,
                    router=ai_router,
                    generation_id=generation_id,
                    digitization_type=digitization_type.normalized,
                    tracer=tracer_2d,
                    workspace=resumed_2d_ws,
                    on_checkpoint=_checkpoint_2d,
                    is_cancelled=lambda: is_cad_agent_cancelled(generation_id),
                )

            _dec2 = _cv2.imdecode(_np.frombuffer(content, dtype=_np.uint8), _cv2.IMREAD_COLOR)
            _ih2, _iw2 = (_dec2.shape[0], _dec2.shape[1]) if _dec2 is not None else (1000, 1400)
            _thin2 = 1 if max(_iw2, _ih2) < 2000 else 2
            _thick2 = 2 if max(_iw2, _ih2) < 2000 else 3
            summary_2d = _json_sanitize(res_2d.summary_dict())
            views_reading_2d = _json_sanitize(
                {
                    "method": "cad_agent_2d",
                    "engine": "cad_agent_2d",
                    "ok": res_2d.ok,
                    "reason": res_2d.reason,
                    "degraded": res_2d.degraded,
                    "build_status": res_2d.build_status,
                    "review_reasons": list(res_2d.review_reasons),
                    "turns": res_2d.turns,
                    "agent_trace": list(res_2d.agent_trace),
                    "methods_read": list(res_2d.methods_read),
                    "assumptions": list(res_2d.assumptions),
                    "operator_questions": list(res_2d.operator_questions),
                    "verdict": res_2d.verdict.to_dict() if res_2d.verdict else None,
                }
            )

            async with factory() as db:
                gen = await db.get(ImageGeneration, gen_uuid)
                if gen is None:
                    return await _fail("Запись прогона не найдена")
                gen.params = _json_sanitize(
                    {
                        **(gen.params or {}),
                        "vectorize_method": "cad_agent_2d",
                        "flat_svg_report": summary_2d,
                        "cad_agent_2d_report": summary_2d,
                        "views_reading": views_reading_2d,
                        "cad_agent_trace": list(res_2d.agent_trace),
                        **({"unlimited_raw_svg_path": raw_svg_path} if raw_svg_path else {}),
                        "digitization_type": digitization_type.normalized,
                        "cad_pipeline_manifest": pipeline_manifest,
                        **(
                            {"normalized_source_path": normalized_source_path}
                            if normalized_source_path
                            else {}
                        ),
                    }
                )
                await cad_ir_store.save_revision(
                    db,
                    gen,
                    res_2d.ir,
                    origin="auto",
                    created_by=owner_sub,
                    keep_raster=None,
                    thin_px=_thin2,
                    thick_px=_thick2,
                    draw_text=True,
                )
                gen.status = ImageGenStatus.done
                job = await studio_queue.job_for_generation(db, gen_uuid)
                await studio_queue.mark_job_done(db, job)
                await db.commit()

            await _record(
                "pipeline",
                "completed",
                f"2D-агент завершил перечерчивание: {summary_2d.get('entities_total', 0)} сущностей, "
                f"статус={res_2d.build_status}",
                {"terminal": True, **summary_2d},
            )
            res_2d_payload = {"cad_agent_2d": True, **summary_2d}
            await _sync_vectorize_result_to_document("cad_agent_2d", res_2d_payload)
            return res_2d_payload
        if (
            vectorize_method in ("spec", "views", "cad_api", "cad_native")
            and domain_reader is not None
        ):
            # Строительные и схемы (план, X5/Ф7): у них не B-Rep, а модель
            # здания или системы (EMG). Ридеры `construction_reader` и
            # `system_reader` были, но в /cad не подключены — прогон отказывал.
            try:
                model, report = await _read_domain_model(content, domain_reader, params)
            except Exception as exc:  # noqa: BLE001 — чтение не валит прогон
                return await _fail(f"Чтение листа не удалось: {str(exc)[:200]}")
            summary = _domain_summary(domain_reader, model, report)
            sheet_levels = None
            if domain_reader[0] == "construction":
                # Отметки уровня — по знакам на листе (E10), а не чтением
                # листа целиком: оно выдаёт размеры за отметки.
                from app.ai.construction_levels import read_sheet_levels

                try:
                    sheet_levels = await read_sheet_levels(content)
                except Exception as exc:  # noqa: BLE001 — отметки не валят прогон
                    sheet_levels = {"levels": [], "values": [], "error": str(exc)[:200]}
                values = sheet_levels.get("values") or []
                summary += (
                    "; отметки уровня: " + ", ".join(values)
                    if values
                    else "; знаков отметок уровня на листе не найдено"
                )
                await _record(
                    "construction.levels",
                    "completed" if not sheet_levels.get("error") else "failed",
                    f"Отметок по знакам листа: {len(values)}",
                    {key: value for key, value in sheet_levels.items() if key != "levels"},
                )
            if domain_reader[0] == "construction":
                # Стены — замером по листу (Ф7.2): вердикты идут туда же, куда
                # вердикты механических проверяльщиков, и вырез листа (Ф9)
                # открывается по тем же рамкам находок.
                measurement = report.get("measurement") or {}
                await _record(
                    "construction.walls",
                    "completed" if measurement.get("mm_per_px") else "failed",
                    (
                        f"Масштаб плана {measurement['mm_per_px']} мм/px по "
                        f"{measurement.get('spans', 0)} звеньям цепочки; "
                        f"стен измерено: {measurement.get('walls_measured', 0)}"
                    )
                    if measurement.get("mm_per_px")
                    else f"Стены не измерены: {measurement.get('reason') or measurement.get('error')}",
                    measurement,
                )
            await _record(
                f"{domain_reader[0]}.read",
                "failed" if report.get("read_failed") or report.get("blocked") else "completed",
                summary,
                {key: value for key, value in report.items() if key != "skipped"}
                | {"skipped": (report.get("skipped") or [])[:50]},
            )
            verdicts = report.get("verifications") or []
            await _store_domain_reading(
                factory,
                gen_uuid,
                {
                    "domain": domain_reader[0],
                    "profile": domain_reader[1],
                    "model": model.model_dump(mode="json") if model is not None else None,
                    "report": report,
                    "summary": summary,
                    "levels": sheet_levels,
                },
                verification={
                    "items": verdicts,
                    "summary": _verdict_summary(verdicts),
                    "frame": None,
                    "notes": [],
                }
                if verdicts
                else None,
            )
            await _record("pipeline", "completed", summary, {"terminal": True})
            return {"domain_model": domain_reader[0]}
        if vectorize_method in ("views", "cad_api", "cad_native", "cad_agent"):
            from app.ai.gpu_auto_switch import precision_task_session
            from app.ai.gpu_runtime import GpuRuntimeUnavailable
            from app.ai.router import AIConfidentialityPolicyError, AIGpuBusyError
            from app.ai.schemas import AITask as _AITask
            from app.ai.task_routing import get_routing_for as _get_routing_for

            _views_task = (
                _AITask.CAD_SPEC_READ
                if _get_routing_for(_AITask.CAD_SPEC_READ).primary
                else _AITask.DRAWING_ANALYSIS_VLM
            )
            _seed_passport = (
                params.get("seed_cad_3d_spec")
                if isinstance(params.get("seed_cad_3d_spec"), dict)
                else None
            )
            _method_label = (
                "Агент CAD (экспериментально)"
                if vectorize_method == "cad_agent"
                else (
                    "FreeCAD Python (нативный)"
                    if vectorize_method == "cad_native"
                    else (
                        "CAD API (FreeCAD)" if vectorize_method == "cad_api" else "Метод «по видам»"
                    )
                )
            )
            try:
                async with precision_task_session(_views_task, reason=f"cad_{vectorize_method}"):
                    if vectorize_method == "cad_api":
                        views_result = await _run_cad_api_method(
                            content,
                            generation_id,
                            owner_sub,
                            _record,
                            seed_passport=_seed_passport,
                            digitization_type=digitization_type.normalized,
                            precomputed_reading=_precomputed_vector_reading,
                        )
                    elif vectorize_method == "cad_native":
                        views_result = await _run_cad_native_method(
                            content,
                            generation_id,
                            owner_sub,
                            _record,
                            seed_passport=_seed_passport,
                            digitization_type=digitization_type.normalized,
                            precomputed_reading=_precomputed_vector_reading,
                        )
                    elif vectorize_method == "cad_agent":
                        from app.ai.cad_agent.cancel import is_cad_agent_cancelled

                        async def _agent_ckpt(ws_obj: Any, trace_entry: dict[str, Any]) -> None:
                            async with factory() as _cdb:
                                _crow = await _cdb.get(ImageGeneration, gen_uuid)
                                if _crow is None:
                                    return
                                _cp = dict(_crow.params or {})
                                _cp["cad_agent_state"] = ws_obj.to_state_dict()
                                _tl = list(_cp.get("cad_agent_trace") or [])
                                _tl.append(trace_entry)
                                _cp["cad_agent_trace"] = _tl[-300:]
                                _crow.params = _json_sanitize(_cp)
                                await _cdb.commit()

                        async def _agent_is_cancelled() -> bool:
                            return is_cad_agent_cancelled(generation_id)

                        views_result = await _run_cad_agent_method(
                            content,
                            generation_id,
                            owner_sub,
                            _record,
                            seed_passport=_seed_passport,
                            digitization_type=digitization_type.normalized,
                            precomputed_reading=_precomputed_vector_reading,
                            saved_state=(
                                params.get("cad_agent_state")
                                if isinstance(params.get("cad_agent_state"), dict)
                                else None
                            ),
                            on_checkpoint=_agent_ckpt,
                            is_cancelled=_agent_is_cancelled,
                        )
                    else:
                        views_result = await _run_views_method(
                            content,
                            generation_id,
                            owner_sub,
                            _record,
                            seed_passport=_seed_passport,
                        )
            except (
                GpuRuntimeUnavailable,
                AIGpuBusyError,
                AIConfidentialityPolicyError,
            ) as exc:
                logger.warning(
                    "cad_views_model_unavailable", generation_id=generation_id, error=str(exc)[:240]
                )
                if requested_vectorize_method == "auto":
                    await _record(
                        "pipeline.route",
                        "completed",
                        f"Модель 3D недоступна ({exc}) — резервная плоская 2D-векторизация (flat_svg)",
                        {"from_method": vectorize_method, "to_method": "flat_svg"},
                    )
                    res_flat = await _execute_flat_svg()
                    await _sync_vectorize_result_to_document("flat_svg", res_flat)
                    return res_flat
                return await _fail(f"{_method_label}: модель чтения чертежа недоступна — {exc}")
            except Exception as exc:  # noqa: BLE001 — новый метод не валит прогон молча
                logger.exception("cad_views_failed", generation_id=generation_id)
                return await _fail(f"{_method_label}: {type(exc).__name__}: {str(exc)[:200]}")

            # Auto-fallback to 2D drafting when `auto` mode discovers a 2D scheme
            # OR when launched via `requested_vectorize_method == "auto"` (e.g.
            # document/drawing ingest) and no 3D solid could be built.
            _views_built = bool((views_result.get("solid_3d") or {}).get("built"))
            _is_scheme = (views_result.get("views_reading") or {}).get("sheet_kind") == "scheme"
            if not _views_built and (
                requested_vectorize_method == "auto"
                or (digitization_type.normalized == "auto" and _is_scheme)
            ):
                await _store_views_result(factory, gen_uuid, views_result, done=False)
                await _record(
                    "pipeline.route",
                    "completed",
                    (
                        "Обнаружена 2D-схема (sheet_kind=scheme) — переключено на плоскую 2D-векторизацию"
                        if _is_scheme
                        else "3D-модель не собрана в авто-режиме — резервная плоская 2D-векторизация (flat_svg)"
                    ),
                    {"from_method": vectorize_method, "to_method": "flat_svg"},
                )
                res_flat = await _execute_flat_svg()
                await _sync_vectorize_result_to_document("flat_svg", res_flat)
                return res_flat

            views_spec = views_result.pop("views_spec", None)
            solid = views_result["solid_3d"]
            has_solid = bool(solid.get("built"))
            if not has_solid:
                views_result["digitization_status"] = "blocked"
            await _store_views_result(
                factory,
                gen_uuid,
                views_result,
                done=not has_solid,
            )
            if has_solid:
                # Graph-Native single source of truth: preserve the exact
                # verified FeatureTreeCandidate and B-Rep artifacts, persist
                # the connected EMG + compatibility spec, and build the ESKD
                # sheet directly from this 3D solid.
                direct_res = await _persist_direct_views_emg_and_sheet(
                    factory,
                    gen_uuid,
                    solid.get("feature_tree") or {},
                    solid,
                    views_result.get("views_reading"),
                    owner_sub=owner_sub,
                    sheet_format=str(params.get("sheet_format") or "").upper() or None,
                    landscape=str(params.get("sheet_orientation") or "landscape").lower()
                    != "portrait",
                    seed_passport=_seed_passport,
                    views_spec=views_spec,
                    revision_origin="auto",
                )
                _body_status_label = (
                    "из верифицированного 3D-тела"
                    if solid.get("build_status") == "verified"
                    else "из построенного 3D-тела (требует проверки)"
                )
                await _record(
                    "views.sheet_direct",
                    "completed" if direct_res.get("ok") else "warning",
                    (
                        f"Граф 3D-модели (EMG) и 2D-лист ЕСКД построены {_body_status_label} "
                        f"(сущностей: {direct_res.get('entities', 0)})"
                        if direct_res.get("ok")
                        else f"Построение 2D-листа ЕСКД не удалось: {direct_res.get('error', '')}"
                    ),
                    direct_res,
                )
                await _store_views_result(factory, gen_uuid, {}, done=True)
            await _sync_vectorize_result_to_document(
                vectorize_method,
                {
                    "solid_3d_built": bool(solid.get("built")),
                    **({"views_spec": views_spec} if views_spec else {}),
                },
            )
            message = (
                f"{_method_label}: тело построено — проверьте по листу"
                if solid.get("built")
                else f"{_method_label}: тело не построено — {solid.get('error')}"
            )
            await _record("pipeline", "completed", message, {"terminal": True})
            return {vectorize_method: solid.get("built", False)}
        if vectorize_method in ("spec", "graph", "text_spec"):
            if vectorize_method == "spec" and not digitization_type.spec_redraw_supported:
                return await _fail(
                    "Выбранный тип оцифровки пока не имеет валидного "
                    "параметрического 3D/BIM-генератора. Используйте "
                    "вспомогательную трассировку либо выберите механическую "
                    "деталь; запуск неподходящего генератора запрещён."
                )
            if vectorize_method == "graph":
                from app.ai.cad_drawing_graph import (
                    DrawingGraphDraftError,
                    draft_drawing_graph,
                    read_drawing_graph_staged_attempt,
                    verify_drawing_graph,
                    verify_graph_evidence_with_vlm,
                )

                graph_attempt = await read_drawing_graph_staged_attempt(content)
                graph = graph_attempt.graph
                if graph is None:
                    async with factory() as db:
                        failed_gen = await db.get(ImageGeneration, gen_uuid)
                        if failed_gen:
                            failed_gen.params = {
                                **(failed_gen.params or {}),
                                "drawing_graph_read_attempt": graph_attempt.model_dump(
                                    mode="json", exclude={"graph"}
                                ),
                            }
                            await db.commit()
                    return await _fail(
                        "Метод «по описанию»: координатный reader не вернул "
                        "полный валидный EngineeringDrawingGraph. Частичный "
                        "чертёж не создан; проверьте graph-reader и исходный лист."
                    )
                try:
                    graph_ir = draft_drawing_graph(graph)
                except DrawingGraphDraftError as exc:
                    return await _fail("Метод «по описанию»: graph drafter остановлен: " + str(exc))
                graph_ir.source.generation_id = generation_id
                graph_ink, graph_width, graph_height = _binarize(content)
                if (
                    graph_width != graph.source.image_width
                    or graph_height != graph.source.image_height
                ):
                    return await _fail(
                        "Метод «по описанию»: размер graph не совпадает с "
                        "нормализованным исходным листом."
                    )
                _assess_export_fidelity(graph_ir, graph_ink, None, 2, 4)
                vlm_evidence = await verify_graph_evidence_with_vlm(content, graph)
                graph_verification = verify_drawing_graph(
                    graph,
                    pixel_recall=graph_ir.validation.vector_recall,
                    pixel_precision=graph_ir.validation.vector_precision,
                    vlm_evidence=vlm_evidence,
                    require_vlm_evidence=True,
                )
                if graph_verification.blocking:
                    async with factory() as db:
                        blocked_gen = await db.get(ImageGeneration, gen_uuid)
                        if blocked_gen:
                            blocked_gen.params = {
                                **(blocked_gen.params or {}),
                                "drawing_graph": graph.model_dump(mode="json"),
                                "drawing_graph_read_attempt": graph_attempt.model_dump(
                                    mode="json", exclude={"graph"}
                                ),
                                "drawing_graph_sha256": graph.content_sha256(),
                                "drawing_graph_vlm_evidence": vlm_evidence.model_dump(mode="json"),
                                "drawing_graph_verification": (
                                    graph_verification.model_dump(mode="json")
                                ),
                            }
                            await db.commit()
                    return await _fail(
                        "Метод «по описанию»: graph не прошёл независимую проверку: "
                        + "; ".join(issue.message for issue in graph_verification.blocking[:5])
                    )
                validate_ir(graph_ir)
                if graph_ir.validation.blocking:
                    return await _fail(
                        "Метод «по описанию»: CadIR validation заблокировала "
                        "построение: "
                        + "; ".join(issue.message_ru for issue in graph_ir.validation.blocking[:5])
                    )
                async with factory() as db:
                    gen = await db.get(ImageGeneration, gen_uuid)
                    if not gen or gen.status == ImageGenStatus.cancelled:
                        return {"cancelled": True}
                    normalized_path = (
                        f"image-gen/{gen.owner_sub or 'shared'}/{gen.id}_normalized.png"
                    )
                    upload_file(content, normalized_path, "image/png")
                    emg_row = None
                    emg_ref = None
                    from app.config import settings as _settings

                    requested_emg_profile = str(requested_profile or "auto")
                    if _settings.emg_enabled_for(requested_emg_profile):
                        from app.ai.cad_emg_compat import (
                            drawing_graph_as_observations,
                        )
                        from app.services.engineering_model_graph import (
                            persist_pipeline_graph,
                        )

                        emg = drawing_graph_as_observations(
                            graph,
                            graph_id=f"image-generation:{generation_id}",
                            profile=(
                                "mechanical"
                                if requested_emg_profile == "mechanical_eskd"
                                else requested_emg_profile
                            ),
                        )
                        emg_row = await persist_pipeline_graph(db, emg)
                        emg_ref = {
                            "revision_id": str(emg_row.id),
                            "graph_id": emg_row.graph_id,
                            "revision": emg_row.revision,
                            "canonical_sha256": emg_row.canonical_sha256,
                        }
                    gen.params = {
                        **(gen.params or {}),
                        "vectorize_method": "graph",
                        "description_mode": False,
                        "drawing_graph": graph.model_dump(mode="json"),
                        "drawing_graph_read_attempt": graph_attempt.model_dump(
                            mode="json", exclude={"graph", "parsed_payload"}
                        ),
                        "drawing_graph_sha256": graph.content_sha256(),
                        "drawing_graph_vlm_evidence": vlm_evidence.model_dump(mode="json"),
                        "drawing_graph_verification": graph_verification.model_dump(mode="json"),
                        "cad_pipeline_manifest": pipeline_manifest,
                        "normalized_source_path": normalized_path,
                        **({"engineering_model_graph": emg_ref} if emg_ref is not None else {}),
                    }
                    cad_revision = await cad_ir_store.save_revision(
                        db,
                        gen,
                        graph_ir,
                        origin="auto",
                        created_by=owner_sub,
                        keep_raster=None,
                        thin_px=2,
                        thick_px=4,
                    )
                    if emg_row is not None:
                        cad_revision.engineering_graph_revision_id = emg_row.id
                    gen.status = ImageGenStatus.done
                    job = await studio_queue.job_for_generation(db, gen_uuid)
                    await studio_queue.mark_job_done(db, job)
                    await db.commit()
                return {
                    "ok": True,
                    "generation_id": generation_id,
                    "entities": len(graph_ir.entities),
                    "relations": len(graph_ir.relations),
                    "method": "drawing_graph",
                }

            # Production «По описанию»: Model 1 (VLM) reads the source IMAGE
            # into a structured spec; Model 2 (deterministic-first) drafts
            # clean parametric geometry from it. Understanding, not pixel
            # localisation — this is the path that produced a clean redraw of
            # detal_126 where raster tracing gave a mess. It is a redraw, so it
            # is honestly a review_required draft, not a pixel-exact copy.
            if vectorize_method == "spec":
                if not content:
                    return await _fail("Метод «по описанию»: нужен исходный скан/фото.")
                from app.ai.cad_recognize.spec_fragments import (
                    read_spec_best_effort,
                    spec_has_geometry,
                )
                from app.ai.cad_recognize.spec_vectorize import (
                    SpecReaderNotVisionError,
                    SpecReadMalformedError,
                    SpecReadTruncatedError,
                )

                try:
                    import asyncio

                    # Reading once is a bet on a stochastic model; reading a few
                    # times and intersecting turns its inconsistency into an
                    # explicit review item instead of a silent wrong number.
                    # Timeout/budget scale with passes (5/3 of the old 3-pass
                    # numbers) so a higher pass count doesn't just trade
                    # "wrong answer" for "task killed mid-read" — see
                    # run_cad_trace's soft_time_limit/time_limit below, raised
                    # to match.
                    passes = int(params.get("read_passes") or 5)
                    await _record(
                        "reader",
                        "started",
                        "Начато многоэтапное чтение чертежа",
                        {"passes": passes, "timeout_seconds": _READER_TIMEOUT_SECONDS},
                    )
                    from app.ai.gpu_auto_switch import precision_task_session
                    from app.ai.schemas import AITask as _SpecAITask

                    async with precision_task_session(
                        _SpecAITask.CAD_SPEC_READ, reason="cad_spec_read"
                    ):
                        async with asyncio.timeout(_READER_TIMEOUT_SECONDS):
                            spec = await read_spec_best_effort(
                                content,
                                passes=passes,
                                budget_seconds=_READER_BUDGET_SECONDS,
                                digitization_type=digitization_type.normalized,
                            )
                    await _record(
                        "reader",
                        "completed" if spec else "failed",
                        (
                            "Чтение завершено, спецификация получена"
                            if spec
                            else "Чтение завершено без валидной спецификации"
                        ),
                        {
                            "attempts": len(spec.get("reader_attempts") or []) if spec else 0,
                            "has_geometry": spec_has_geometry(spec),
                        },
                    )
                except TimeoutError:
                    spec = await _load_cad_partial_spec(gen_uuid)
                    if not spec:
                        return await _fail(
                            f"Метод «по описанию»: чтение остановлено через "
                            f"{_READER_TIMEOUT_SECONDS} с.; ни один проход не успел "
                            f"сформировать валидную геометрию."
                        )
                    spec.setdefault("optional_unresolved", []).append(
                        f"чтение достигло лимита {_READER_TIMEOUT_SECONDS} с.; "
                        f"использован последний сохранённый consensus"
                    )
                    await _record(
                        "reader.timeout_recovery",
                        "warning",
                        "Лимит чтения достигнут; работа продолжена с последнего "
                        "сохранённого consensus",
                        {
                            "timeout_seconds": _READER_TIMEOUT_SECONDS,
                            "has_geometry": spec_has_geometry(spec),
                            "partial_spec_sequence": "latest",
                            "_partial_spec": spec,
                            "_progress_pct": 60,
                        },
                    )
                except (
                    SpecReaderNotVisionError,
                    SpecReadTruncatedError,
                    SpecReadMalformedError,
                ) as exc:
                    # A misconfigured slot and a cut-off answer are both
                    # actionable, and neither means "unreadable drawing".
                    return await _fail(f"Метод «по описанию»: {exc}")
                if not spec_has_geometry(spec):
                    # Частичный consensus сохраняется по ходу чтения и лежит в
                    # params.cad_partial_spec. Раньше его подхватывала ТОЛЬКО
                    # ветка таймаута, поэтому при «чтение закончилось, а
                    # геометрии нет» работа выбрасывалась при том, что данные
                    # лежали в БД. Ветка восстановления одна на оба случая.
                    recovered = await _load_cad_partial_spec(gen_uuid)
                    if spec_has_geometry(recovered):
                        recovered.setdefault("optional_unresolved", []).append(
                            "итоговое чтение не дало геометрии; использован последний "
                            "сохранённый consensus"
                        )
                        await _record(
                            "reader.recovered",
                            "warning",
                            "Итог чтения без геометрии; работа продолжена с последнего "
                            "сохранённого consensus",
                            {
                                "source": "cad_partial_spec",
                                "has_geometry": True,
                                "_partial_spec": recovered,
                                "_progress_pct": 60,
                            },
                        )
                        spec = recovered
                if not spec:
                    return await _fail(
                        "Метод «по описанию»: модель чтения чертежа не вернула "
                        "валидный спек. Проверьте назначение CAD reader (Настройки → "
                        "Модели → Оцифровка) и исходный лист."
                    )
                # A value the whole-sheet read missed is not the end of the
                # sheet: asking for that ONE dimension, with its neighbours
                # named, is a far easier question than the one that failed. An
                # answer is accepted only if the sheet's own callouts carry it.
                #
                # This runs BEFORE the type gate on purpose. It used to sit
                # after it, so the gate killed the run before the stage whose
                # entire job is to fill in what the read did not establish —
                # the repair was placed behind the check it exists to satisfy.
                from app.ai.cad_recognize.spec_followup import (
                    resolve_missing_dimensions,
                )

                try:
                    await _record(
                        "reader.followup",
                        "started",
                        "Начато уточнение недостающих размеров",
                        None,
                    )
                    spec, followup_log = await resolve_missing_dimensions(content, spec)
                except Exception as exc:  # noqa: BLE001 — a follow-up must never cost the read
                    logger.warning(
                        "cad_spec_followup_failed",
                        generation_id=generation_id,
                        error=str(exc)[:200],
                    )
                    followup_log = []
                await _record(
                    "reader.followup",
                    "completed",
                    "Уточнение недостающих размеров завершено",
                    {"questions": len(followup_log)},
                )
                if followup_log:
                    # The spec was re-completed, so the contract has to re-derive
                    # what is still missing — otherwise a value just recovered
                    # would keep blocking the build.
                    spec = _revalidated_spec(spec)
                # What neither the read nor the follow-up could establish is
                # completed from principle — the sheet's own arithmetic where it
                # forces a value, a standard where one fixes it — and marked as
                # assumed. A part with one labelled dimension beats no part:
                # the model is parametric, so the person fixes that dimension
                # in the editor and rebuilds.
                from app.ai.cad_recognize.spec_assumptions import apply_assumptions

                spec, assumptions = apply_assumptions(spec)
                if assumptions:
                    spec = _revalidated_spec(spec)

                # The type gate runs here, once the follow-up and the
                # assumptions have had their turn: it decides whether what was
                # read can be built as the type the operator picked, and that
                # question is only answerable on the finished spec.
                from app.ai.cad_digitization_type import (
                    validate_spec_for_digitization_type,
                )

                type_blockers = validate_spec_for_digitization_type(
                    spec, digitization_type.normalized
                )
                await _record(
                    "reader.type_gate",
                    "failed" if type_blockers else "completed",
                    (
                        "Прочитанная геометрия не соответствует выбранному типу"
                        if type_blockers
                        else "Тип прочитанной геометрии подтверждён"
                    ),
                    {
                        "requested_type": digitization_type.normalized,
                        "blockers": type_blockers,
                    },
                )
                if type_blockers:
                    return await _fail("; ".join(type_blockers), spec)

                # Cross-check before anything is built: the sheet's own
                # arithmetic and the proportions of the traced ink can
                # contradict a read that all passes agreed on.
                from app.ai.cad_recognize.spec_crosscheck import cross_check_spec

                try:
                    check_ink, _cw, _ch = _binarize(content)
                except Exception:  # noqa: BLE001 — a check must not break the run
                    check_ink = None
                crosscheck = cross_check_spec(spec, check_ink)
                blocking_checks = [
                    finding["message"]
                    for finding in crosscheck["findings"]
                    if finding["severity"] == "error"
                ]
                from app.ai.cad_dimension_graph import build_dimension_graph

                dimension_graph = build_dimension_graph(spec)
                blocking_checks.extend(dimension_graph["errors"])
                await _record(
                    "normalize.verify",
                    "completed",
                    "Нормализация, cross-check и граф размеров завершены",
                    {
                        "assumptions": len(assumptions),
                        "crosscheck_findings": len(crosscheck.get("findings") or []),
                        "dimension_errors": len(dimension_graph.get("errors") or []),
                    },
                )

                # Проверка прочитанного по самому листу (план, Ф1): модель
                # предлагает — проверяльщик меряет в окрестности. Прочитанное
                # НЕ заменяется: опровергнутое уходит замечанием с замером,
                # выбор — за оператором (plate-1: модель верно дала все x, а y
                # переставила парами — замер по плану их различает).
                from app.ai.cad_recognize.verifiers.stage import (
                    verify_spec_against_sheet,
                )
                from app.config import settings as _redraw_settings

                try:
                    verification = verify_spec_against_sheet(content, spec)
                except Exception as exc:  # noqa: BLE001 — a check must not break the run
                    logger.warning(
                        "cad_verify_failed",
                        generation_id=generation_id,
                        error=str(exc)[:200],
                    )
                    verification = None
                # Лист для проверок: спорные места (фигура найдена, но слиплась
                # или закрыта размерами) перерисовываются FLUX.2 по вырезу и
                # вклеиваются, только если проверка принимает перерисовку (план,
                # E30b). Ридер и показ — по исходнику.
                checked_content = content
                redraw_log: list[dict[str, Any]] = []

                def _verify_checked(for_spec: dict[str, Any] | None = None) -> dict[str, Any]:
                    """Проверка по листу с заплатками; принятое перерисовкой помечено."""
                    report = verify_spec_against_sheet(
                        checked_content, spec if for_spec is None else for_spec
                    )
                    done = {path for entry in redraw_log for path in entry.get("accepted") or []}
                    for item in report.get("items") or []:
                        if item.get("path") in done:
                            item["measured_on"] = "redraw"
                    if redraw_log:
                        report["redraw"] = redraw_log
                    return report

                if (
                    verification
                    and params.get("redraw_disputed", True)
                    and _redraw_settings.cad_redraw_disputed
                    and any(
                        item.get("redraw_box") and item.get("status") == "unmeasurable"
                        for item in verification.get("items") or []
                    )
                ):
                    import asyncio as _redraw_asyncio

                    from app.ai.cad_recognize.verifiers.redraw import patch_disputed

                    try:
                        checked_content, redraw_log = await _redraw_asyncio.to_thread(
                            patch_disputed,
                            content,
                            spec,
                            verification,
                            comfy_url=_redraw_settings.comfyui_url,
                        )
                    except Exception as exc:  # noqa: BLE001 — перерисовка не роняет прогон
                        checked_content, redraw_log = content, [{"outcome": str(exc)[:200]}]
                    accepted = [
                        path for entry in redraw_log for path in entry.get("accepted") or []
                    ]
                    if accepted:
                        verification = _verify_checked()
                    else:
                        verification["redraw"] = redraw_log
                    await _record(
                        "verify.redraw",
                        "completed",
                        f"Спорные места перерисованы: принято {len(accepted)} "
                        f"из {sum(len(entry.get('paths') or []) for entry in redraw_log)}",
                        {"entries": redraw_log},
                    )
                # Профиль по листу (план, Ф3/Ф8): прочитанный профиль не
                # подтвердился, а уступы вида и надписи, выписанные ридером,
                # строго дают другой — он принимается целиком, до сборки
                # (живой z4-r4: у ридера 12 расхождений из 13, профиль по
                # листу точный, с обеими резьбами). Сверка, граф размеров и
                # проверка считаются заново — уже по принятому профилю.
                from app.ai.cad_recognize.verifiers.reconcile import (
                    apply_profile,
                    profile_decision,
                )

                adoption = profile_decision(spec, verification) if verification else None
                if adoption:
                    spec = _revalidated_spec(apply_profile(spec, adoption))
                    crosscheck = cross_check_spec(spec, check_ink)
                    blocking_checks = [
                        finding["message"]
                        for finding in crosscheck["findings"]
                        if finding["severity"] == "error"
                    ]
                    dimension_graph = build_dimension_graph(spec)
                    blocking_checks.extend(dimension_graph["errors"])
                    await _record(
                        "reconcile.profile",
                        "completed",
                        "Профиль вала собран по листу",
                        {"decision": adoption},
                    )
                    try:
                        verification = _verify_checked()
                    except Exception as exc:  # noqa: BLE001 — a check must not break the run
                        logger.warning(
                            "cad_verify_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                        verification = None
                    if verification is not None:
                        verification["profile_adoption"] = adoption
                # Контур пластины по листу (Ф4/X1): прочитанные отверстия не
                # подтвердились, а стороны, сопряжения и отверстия по листу
                # строго объясняются надписями — принимается целиком (живая
                # планка part_04: Г-образная деталь прочитана прямоугольником).
                from app.ai.cad_recognize.verifiers.reconcile import (
                    apply_cavity,
                    apply_contour,
                    apply_housing,
                    apply_pattern_drops,
                    apply_sleeve,
                    cavity_addition,
                    contour_decision,
                    contradicting_patterns,
                    housing_decision,
                    sleeve_decision,
                )

                # Втулка по листу: разрез (профиль, расточка, грани фланца), вид
                # с торца (контур фланца, отверстия) и надписи — принимается
                # целиком, если прочитанный профиль не подтвердился (живая
                # втулка part_03: вид вала вставал на штамп).
                sleeve = sleeve_decision(spec, verification) if verification else None
                if sleeve:
                    spec = _revalidated_spec(apply_sleeve(spec, sleeve))
                    crosscheck = cross_check_spec(spec, check_ink)
                    blocking_checks = [
                        finding["message"]
                        for finding in crosscheck["findings"]
                        if finding["severity"] == "error"
                    ]
                    dimension_graph = build_dimension_graph(spec)
                    blocking_checks.extend(dimension_graph["errors"])
                    await _record(
                        "reconcile.sleeve",
                        "completed",
                        "Втулка собрана по разрезу и виду с торца",
                        {"decision": sleeve},
                    )
                    try:
                        verification = _verify_checked()
                    except Exception as exc:  # noqa: BLE001 — a check must not break the run
                        logger.warning(
                            "cad_verify_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                        verification = None
                    if verification is not None:
                        verification["sleeve_adoption"] = sleeve

                # Габарит корпуса по листу (Ф5): три вида в проекционной связи,
                # размеры — по надписям. Живой корпус читался «пластиной»
                # 50 × 80 × 16 при 80 × 80 × 50.
                # Массив отверстий, противоречащий отверстиям, подтверждённым листом,
                # — ошибка чтения (живой корпус: «окружность болтов Ø69» поверх
                # четырёх подтверждённых угловых отверстий блокировала сборку).
                # Гнутая деталь (X4): форма сечения — по листу, если ридер
                # перепутал только направления гибов (швеллер ↔ Z-профиль).
                from app.ai.cad_recognize.verifiers.reconcile import (
                    apply_bent_section,
                    bent_section_decision,
                )

                bent = bent_section_decision(spec, verification) if verification else None
                if bent and bent.get("action") == "ask_human":
                    # Другое число гибов — ридер потерял полку. Форма видна на
                    # листе: переспрос о полках по вырезу сечения, принятый
                    # только при согласии с листом.
                    from app.ai.cad_recognize.verifiers.reask import reask_bent_section

                    try:
                        asked = await reask_bent_section(content, spec, verification)
                    except Exception as exc:  # noqa: BLE001 — переспрос не валит прогон
                        asked = None
                        await _record(
                            "reconcile.bent_section", "failed", f"Переспрос о полках: {exc}"[:200]
                        )
                    if asked is not None:
                        bent = asked
                if bent:
                    spec = _revalidated_spec(apply_bent_section(spec, bent))
                    if bent.get("action") == "adopt":
                        # Вердикт — уже исправленному спеку: иначе в отчёте
                        # оставалось «опровергнуто» для формы, взятой с листа.
                        from app.ai.cad_recognize.verifiers.bent_section import (
                            bent_section_verdict,
                        )

                        adopted = ((spec.get("main_view") or {}).get("sheet_metal")) or {}
                        for entry in verification.get("items") or []:
                            if entry.get("kind") == "bent_section" and adopted:
                                again = bent_section_verdict(adopted, entry.get("measured"))
                                entry["read"] = {
                                    "bends": len(adopted.get("turns") or []),
                                    "turns": list(adopted.get("turns") or []),
                                    "angles_deg": list(adopted.get("bend_angles_deg") or []),
                                }
                                entry["status"] = again["status"]
                                entry["reason"] = again["reason"]
                                entry["adopted"] = True
                        counts = {"confirmed": 0, "refuted": 0, "unmeasurable": 0}
                        for entry in verification.get("items") or []:
                            counts[entry["status"]] = counts.get(entry["status"], 0) + 1
                        verification.setdefault("summary", {}).update(counts)
                    await _record(
                        "reconcile.bent_section",
                        "completed",
                        (
                            "Форма сечения принята по листу"
                            if bent["action"] == "adopt"
                            else "Форма сечения расходится с листом — решение человеку"
                        ),
                        {"decision": bent},
                    )
                # Толщина листа — по ширине сечения (после того, как форма
                # согласована: масштаб берётся по полкам спека).
                sheet_metal = ((spec.get("main_view") or {}).get("sheet_metal")) or {}
                bent_item = next(
                    (
                        i
                        for i in (verification or {}).get("items") or []
                        if i.get("kind") == "bent_section"
                    ),
                    None,
                )
                if sheet_metal and bent_item is not None:
                    from app.ai.cad_recognize.verifiers.bent_section import sheet_thickness_check
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        apply_sheet_thickness,
                        sheet_thickness_decision,
                    )

                    thickness_item = sheet_thickness_check(sheet_metal, bent_item)
                    verification["items"].append(thickness_item)
                    summary_counts = verification.setdefault("summary", {})
                    summary_counts["checked"] = len(verification["items"])
                    summary_counts[thickness_item["status"]] = (
                        summary_counts.get(thickness_item["status"], 0) + 1
                    )
                    thickness = sheet_thickness_decision(spec, thickness_item)
                    if thickness:
                        spec = _revalidated_spec(apply_sheet_thickness(spec, thickness))
                        if thickness.get("action") == "adopt":
                            thickness_item["adopted"] = True
                        await _record(
                            "reconcile.sheet_thickness",
                            "completed",
                            (
                                "Толщина листа принята по сечению"
                                if thickness["action"] == "adopt"
                                else "Толщина листа расходится с сечением — решение человеку"
                            ),
                            {"decision": thickness},
                        )
                if verification is not None and spec.get("parts"):
                    # Сварной узел (X3): пластины против перечня на листе.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        apply_weldment_listing,
                        weldment_listing_check,
                    )

                    listing_items = weldment_listing_check(spec)
                    if listing_items:
                        spec = _revalidated_spec(apply_weldment_listing(spec, listing_items))
                        verification.setdefault("items", []).extend(listing_items)
                        counts = {"confirmed": 0, "refuted": 0, "unmeasurable": 0}
                        for entry in verification["items"]:
                            counts[entry["status"]] = counts.get(entry["status"], 0) + 1
                        verification.setdefault("summary", {}).update(
                            {"checked": len(verification["items"]), **counts}
                        )
                        adopted = [i for i in listing_items if i.get("adopted")]
                        await _record(
                            "reconcile.weldment_listing",
                            "completed",
                            (
                                f"Пластины сверены с перечнем: {len(listing_items)}, "
                                f"исправлено по перечню {len(adopted)}"
                            ),
                            {"items": listing_items},
                        )
                if verification is not None and len(spec.get("parts") or []) > 1:
                    # Размещение приваренных деталей — по плану узла (X3): ребро в
                    # любом месте основания габарита не меняет, и сверка тела его
                    # не ловит.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        apply_weldment_placement,
                        weldment_placement_decision,
                    )
                    from app.ai.cad_recognize.verifiers.weldment_placement import (
                        verify_weldment_placement,
                    )

                    try:
                        placement_items = verify_weldment_placement(_gray_sheet(content), spec)
                    except Exception as exc:  # noqa: BLE001 — проверка не валит прогон
                        placement_items = []
                        await _record(
                            "verify.weldment_placement", "failed", f"Размещение: {exc}"[:200]
                        )
                    for placement_item in placement_items:
                        decision = weldment_placement_decision(spec, placement_item)
                        if decision:
                            spec = _revalidated_spec(apply_weldment_placement(spec, decision))
                            if decision["action"] == "adopt":
                                placement_item["adopted"] = True
                    if placement_items:
                        verification.setdefault("items", []).extend(placement_items)
                        counts = {"confirmed": 0, "refuted": 0, "unmeasurable": 0}
                        for entry in verification["items"]:
                            counts[entry["status"]] = counts.get(entry["status"], 0) + 1
                        verification.setdefault("summary", {}).update(
                            {"checked": len(verification["items"]), **counts}
                        )
                        await _record(
                            "verify.weldment_placement",
                            "completed",
                            "Размещение деталей узла по плану: "
                            + ", ".join(i["status"] for i in placement_items),
                            {"items": placement_items},
                        )
                if verification is not None and (
                    (spec.get("main_view") or {}).get("circular_hole_patterns")
                ):
                    # Массив на окружности тела вращения: фаза, торец и
                    # «насквозь» — по листу, повтор массива снимается.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        complete_rotation_patterns,
                    )

                    spec, pattern_notes = complete_rotation_patterns(spec, verification)
                    if pattern_notes:
                        spec = _revalidated_spec(spec)
                        await _record(
                            "reconcile.circular_patterns",
                            "completed",
                            "; ".join(pattern_notes)[:300],
                            {"notes": pattern_notes},
                        )
                if verification:
                    # Предварительно принятые форма и толщина сечения — только
                    # после подтверждения листом перестают блокировать сборку.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        settle_provisional_sheet_metal,
                    )

                    spec = settle_provisional_sheet_metal(spec, verification)
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        settle_phantom_wall_features,
                    )

                    spec = settle_phantom_wall_features(spec, verification)
                drops = contradicting_patterns(spec, verification) if verification else []
                if drops:
                    spec = _revalidated_spec(apply_pattern_drops(spec, drops))
                    await _record(
                        "reconcile.patterns",
                        "completed",
                        f"Снято массивов, противоречащих листу: {len(drops)}",
                        {"decisions": drops},
                    )
                housing = housing_decision(spec, verification) if verification else None
                if housing and housing.get("action") == "adopt":
                    spec = _revalidated_spec(apply_housing(spec, housing))
                    crosscheck = cross_check_spec(spec, check_ink)
                    blocking_checks = [
                        finding["message"]
                        for finding in crosscheck["findings"]
                        if finding["severity"] == "error"
                    ]
                    dimension_graph = build_dimension_graph(spec)
                    blocking_checks.extend(dimension_graph["errors"])
                    await _record(
                        "reconcile.housing",
                        "completed",
                        f"Габарит корпуса собран по листу: {housing['reason']}",
                        {"decision": housing},
                    )
                    try:
                        verification = _verify_checked()
                    except Exception as exc:  # noqa: BLE001 — проверка не ломает прогон
                        logger.warning(
                            "cad_verify_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                        verification = None
                elif housing:
                    (verification or {}).setdefault("notes", []).append(housing["reason"])

                # Полость корпуса, которую ридер не выписал (Ф5): ширина и
                # глубина — из разреза, высота и положение — по штриховым
                # кромкам плана; каждое число обязано стоять надписью.
                cavity = cavity_addition(spec, verification) if verification else None
                if cavity:
                    spec = _revalidated_spec(apply_cavity(spec, cavity))
                    await _record(
                        "reconcile.cavity",
                        "completed",
                        f"Полость корпуса найдена по листу: {cavity['reason']}",
                        {"addition": cavity},
                    )
                    try:
                        verification = _verify_checked()
                    except Exception as exc:  # noqa: BLE001 — проверка не ломает прогон
                        logger.warning(
                            "cad_verify_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                        verification = None

                contour = contour_decision(spec, verification) if verification else None
                if contour:
                    spec = _revalidated_spec(apply_contour(spec, contour))
                    crosscheck = cross_check_spec(spec, check_ink)
                    blocking_checks = [
                        finding["message"]
                        for finding in crosscheck["findings"]
                        if finding["severity"] == "error"
                    ]
                    dimension_graph = build_dimension_graph(spec)
                    blocking_checks.extend(dimension_graph["errors"])
                    await _record(
                        "reconcile.contour",
                        "completed",
                        "Контур пластины собран по листу",
                        {"decision": contour},
                    )
                    try:
                        verification = _verify_checked()
                    except Exception as exc:  # noqa: BLE001 — a check must not break the run
                        logger.warning(
                            "cad_verify_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                        verification = None
                    if verification is not None:
                        verification["contour_adoption"] = contour
                # Полость по штриховке — только штриховка внутри главного вида,
                # когда проверка его нашла: сечения через пазы (сплошной круг)
                # и выносные виды на том же листе полостью не являются.
                main_view_box = ((verification or {}).get("frame") or {}).get("bbox_px")
                if main_view_box and any(
                    finding["code"] == "axial_hatching_bore_mismatch"
                    for finding in crosscheck["findings"]
                ):
                    crosscheck = cross_check_spec(
                        spec, check_ink, main_view_bbox_px=tuple(main_view_box)
                    )
                    blocking_checks = [
                        finding["message"]
                        for finding in crosscheck["findings"]
                        if finding["severity"] == "error"
                    ]
                    blocking_checks.extend(dimension_graph["errors"])
                if verification and verification["items"]:
                    # Событие на каждый вид проверки: verify.plate_hole,
                    # verify.bolt_circle — со сводкой и вердиктами.
                    for verify_kind in sorted({i["kind"] for i in verification["items"]}):
                        kind_items = [i for i in verification["items"] if i["kind"] == verify_kind]
                        await _record(
                            f"verify.{verify_kind}",
                            "completed",
                            "Прочитанное проверено по листу",
                            {
                                "checked": len(kind_items),
                                **{
                                    status: sum(1 for i in kind_items if i["status"] == status)
                                    for status in ("confirmed", "refuted", "unmeasurable")
                                },
                                "frame": verification["frame"],
                                "items": kind_items,
                            },
                        )
                    # Согласование (план, Ф8): опровергнутое надписанное поле
                    # принимает замер сам, только если замер совпал с числом,
                    # которое ридер выписал с листа, а прочитанного на листе
                    # нет (живой shaft-1: длина 98 → 80); остальное — решение
                    # человеку с обоими вариантами. Принятое — в спек до сборки.
                    # Резьбовое отверстие, прочитанное гладким (X1): замер = Ø
                    # впадин резьбы с обозначением на листе — резьба принимается
                    # до общего согласования (иначе оно отдало бы Ø человеку).
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        apply_reconciliation,
                        apply_threads,
                        reconcile,
                        threads_from_sheet,
                    )

                    # Координаты отверстий пластины — первыми: резьба и глубина
                    # сверяют положение прочитанного с замером, и отверстие с
                    # переставленным ридером y (живой plate-1: M5 на 1 при
                    # прочитанных −6) иначе не получало ни резьбы, ни глубины.
                    positions = [
                        d
                        for d in reconcile(spec, verification)
                        if d.get("kind") == "plate_hole"
                        and d.get("field") in ("center_x_mm", "center_y_mm")
                        and d.get("action") == "adopt"
                    ]
                    if positions:
                        spec, verification = apply_reconciliation(spec, verification, positions)
                        spec = _revalidated_spec(spec)
                        await _record(
                            "reconcile.hole_positions",
                            "completed",
                            f"Координат отверстий по листу: {len(positions)}",
                            {"decisions": positions},
                        )
                    thread_decisions = threads_from_sheet(spec, verification)
                    # Надпись ридер прочёл не ту («M6» вместо M8) — переспрос по
                    # вырезу у отверстия, ответ сверяется с замером.
                    from app.ai.cad_recognize.verifiers.reask import reask_hole_threads

                    try:
                        asked_threads = await reask_hole_threads(content, spec, verification)
                    except Exception as exc:  # noqa: BLE001 — переспрос не валит прогон
                        asked_threads = []
                        await _record(
                            "reconcile.threads", "failed", f"Переспрос резьбы: {exc}"[:200]
                        )
                    known = {d["path"] for d in thread_decisions}
                    thread_decisions += [d for d in asked_threads if d["path"] not in known]
                    if thread_decisions:
                        spec = _revalidated_spec(apply_threads(spec, thread_decisions))
                        adopted_paths = {d["path"] for d in thread_decisions}
                        for entry in verification.get("items") or []:
                            # У вердикта глубины тот же путь отверстия — его
                            # резьба не подтверждает.
                            if (
                                entry.get("path") in adopted_paths
                                and entry.get("kind") == "plate_hole"
                            ):
                                entry["status"] = "confirmed"
                                entry["adopted"] = True
                                entry["reason"] = "резьбовое — по замеру и обозначению на листе"
                        await _record(
                            "reconcile.threads",
                            "completed",
                            f"Резьбовых отверстий по листу: {len(thread_decisions)}",
                            {"decisions": thread_decisions},
                        )
                    # Глухое отверстие, прочитанное сквозным (ридер «гл.» не
                    # читает): вид на толщину дал глубину, надпись у отверстия
                    # переспрашивается по вырезу и принимается при совпадении.
                    from app.ai.cad_recognize.verifiers.reask import reask_hole_depths
                    from app.ai.cad_recognize.verifiers.reconcile import apply_hole_depths

                    try:
                        depth_decisions = await reask_hole_depths(content, spec, verification)
                    except Exception as exc:  # noqa: BLE001 — переспрос не валит прогон
                        depth_decisions = []
                        await _record(
                            "reconcile.hole_depth", "failed", f"Переспрос глубины: {exc}"[:200]
                        )
                    if depth_decisions:
                        spec = _revalidated_spec(apply_hole_depths(spec, depth_decisions))
                        adopted_depths = {d["path"] for d in depth_decisions}
                        for entry in verification.get("items") or []:
                            if (
                                entry.get("kind") == "hole_depth"
                                and entry.get("path") in adopted_depths
                            ):
                                entry["status"] = "confirmed"
                                entry["adopted"] = True
                                entry["reason"] = "глухое — по виду на толщину и надписи на листе"
                        await _record(
                            "reconcile.hole_depth",
                            "completed",
                            f"Глубин глухих отверстий по листу: {len(depth_decisions)}",
                            {"decisions": depth_decisions},
                        )
                    # Пометка «отверстия ØN: положение не проставлено» — снимается,
                    # когда отверстие поставлено по листу (координаты, резьба).
                    from app.ai.cad_recognize.verifiers.reconcile import settle_placed_hole_notes

                    spec = settle_placed_hole_notes(spec, verification)
                    decisions = reconcile(spec, verification)
                    if decisions:
                        spec, verification = apply_reconciliation(spec, verification, decisions)
                        # Точечный переспрос (E7): спорный Ø/длину ступени модель
                        # читает заново по вырезу вокруг ступени, не видя ни
                        # прочитанного, ни замера; принимается только ответ,
                        # совпавший с замером (живой shaft-1: 3 из 3 спорных Ø).
                        if any(d["action"] == "ask_human" for d in decisions):
                            from app.ai.cad_recognize.verifiers.reask import (
                                reask_until_settled,
                            )

                            reask_stop = ""
                            try:
                                (
                                    spec,
                                    verification,
                                    decisions,
                                    reask_log,
                                    reask_stop,
                                ) = await reask_until_settled(
                                    content, spec, verification, decisions
                                )
                            except Exception as exc:  # noqa: BLE001 — переспрос не ломает прогон
                                logger.warning(
                                    "cad_reask_failed",
                                    generation_id=generation_id,
                                    error=str(exc)[:200],
                                )
                                reask_log = []
                            if reask_log:
                                verification["reask"] = reask_log
                                await _record(
                                    "reask.sheet",
                                    "completed",
                                    (
                                        "Переспрос по фрагменту: принято "
                                        f"{sum(1 for e in reask_log if e['outcome'].startswith('принято'))}"
                                        f" из {len(reask_log)}; {reask_stop}"
                                    ),
                                    {"questions": reask_log, "stop": reask_stop},
                                )
                        verification["reconciliation"] = decisions
                        adopted = [d for d in decisions if d["action"] == "adopt"]
                        await _record(
                            "reconcile.sheet",
                            "completed",
                            (
                                f"Согласование: принято {len(adopted)}, "
                                f"решение за человеком {len(decisions) - len(adopted)}"
                            ),
                            {"decisions": decisions},
                        )
                        for decision in adopted:
                            how = "переспросом" if decision.get("source") == "reask" else "по листу"
                            verification["notes"].append(
                                f"принято {how}: {decision['path']}.{decision['field']} "
                                f"{decision['read']:g} → {decision['value']:g}"
                            )
                        # Снятое (нет на листе) — проверка заново: индексы
                        # сдвинулись, а опровергнутое снятое держало бы «лист
                        # подтвердил всё» (живой turned_multiaxis-1: паз 33…48).
                        if any(d.get("action") == "drop" for d in decisions):
                            kept = {
                                key: verification[key]
                                for key in ("reconciliation", "notes", "reask")
                                if key in verification
                            }
                            spec = _revalidated_spec(spec)
                            verification = _verify_checked()
                            verification.update(kept)
                    # Пазы, которые проверка нашла на листе, а ридер не выписал
                    # (живой z4-r4: второй паз на Ø22), — по надписям листа.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        apply_keyway_additions,
                        keyway_additions,
                    )

                    additions = keyway_additions(spec, verification)
                    if additions:
                        spec = apply_keyway_additions(spec, additions)
                        verification["keyway_additions"] = additions
                        await _record(
                            "reconcile.keyway",
                            "completed",
                            f"Пазов найдено по листу: {len(additions)}",
                            {"additions": additions},
                        )
                    # Лыски и радиальные отверстия на сечениях, которых ридер не
                    # выписал (дорожка У): след секущей + сечение + надписи.
                    from app.ai.cad_recognize.verifiers.reconcile import (
                        placed_additions,
                        settle_placed_additions,
                    )

                    placed_notes: list[str] = []
                    placed_found = placed_additions(spec, verification, placed_notes)
                    if placed_notes:
                        # Нужных надписей ридер не выписал — переспрос по вырезам
                        # сечения и главного вида у следа; числа принимает то же
                        # правило (совпадение с замером).
                        from app.ai.cad_recognize.verifiers.reask import reask_placed_labels

                        try:
                            extra = await reask_placed_labels(checked_content, verification)
                        except Exception as exc:  # noqa: BLE001 — переспрос не роняет прогон
                            logger.warning("cad_placed_reask_failed", error=str(exc)[:200])
                            extra = []
                        if extra:
                            spec = {
                                **spec,
                                "dimensions": [
                                    *(spec.get("dimensions") or []),
                                    *({"value": text, "source": "reask_placed"} for text in extra),
                                ],
                            }
                            placed_notes = []
                            placed_found = placed_additions(spec, verification, placed_notes)
                    placed_drops: list[dict[str, Any]] = []
                    if placed_found:
                        # Находка занимает свой след — элемент ридера без следа
                        # снимается уже после неё (см. settle_placed_additions).
                        spec, verification, placed_drops = settle_placed_additions(
                            spec,
                            placed_found,
                            lambda candidate: _verify_checked(_revalidated_spec(candidate)),
                        )
                        spec = _revalidated_spec(spec)
                    if placed_found or placed_notes:
                        await _record(
                            "reconcile.placed",
                            "completed",
                            f"Элементов на сечениях найдено по листу: {len(placed_found)}",
                            {
                                "additions": placed_found,
                                "notes": placed_notes,
                                "dropped": placed_drops,
                            },
                        )
                    # Замечания, чей предмет решён листом (висячие коды, Ø
                    # поставленных отверстий, сечения, занятые подтверждённым).
                    from app.ai.cad_recognize.verifiers.reconcile import settle_stale_notes

                    spec = settle_stale_notes(spec, verification)
                    # Сечения на листе — сплошные круги (живой z4-r4: А-А и Б-Б
                    # через пазы): вал сплошной доказан, «разрез не прочитан»
                    # становится предупреждением (`cad_solid.solid_build_gate`).
                    # Вся геометрия подтверждена листом: каждая ступень, паз и
                    # поперечное отверстие — «подтверждено», опровергнутого нет
                    # (фаски и канавки не в счёт: их размер на листе условен).
                    checked = [
                        item
                        for item in verification["items"]
                        if item["kind"] in {"shaft_step", "keyway", "cross_hole"}
                    ]
                    steps_confirmed = [
                        item
                        for item in checked
                        if item["kind"] == "shaft_step" and item["status"] == "confirmed"
                    ]
                    if (
                        len(steps_confirmed) >= 2
                        and all(item["status"] == "confirmed" for item in checked)
                        and not any(i["status"] == "refuted" for i in verification["items"])
                    ):
                        spec = {
                            **spec,
                            "sheet_verified": {
                                "all_confirmed": True,
                                "confirmed": len(checked),
                            },
                        }
                    sections = verification.get("sections") or {}
                    if sections.get("solid"):
                        spec = {
                            **spec,
                            "sections_solid": {"solid": True, "reason": sections.get("reason")},
                        }
                    # Найденное проверкой на листе — со свидетельством места
                    # находки: иначе гейт держит паз и фаски «без evidence».
                    from app.ai.cad_recognize.verifiers.stage import (
                        attach_scale_evidence,
                        attach_sheet_evidence,
                        attach_verified_views,
                    )

                    spec = attach_sheet_evidence(spec, verification)
                    # Подтверждённое листом — на своём виде: рёбра графа
                    # `represented_by` строятся только из features_shown.
                    spec = attach_verified_views(spec, verification)
                    # Сечение на листе ↔ паз ↔ вид спека: круг — к пазу по Ø ступени,
                    # к виду — по обозначению, которое модель читает над кругом.
                    # Паз на двух видах — ребро same_object_across_views (z4-r4).
                    from app.ai.cad_recognize.verifiers.section_link import (
                        attach_section_views,
                        label_links,
                        link_disks_to_keyways,
                    )

                    section_links = link_disks_to_keyways(
                        spec, (verification.get("sections") or {}).get("disks") or []
                    )
                    if section_links:
                        try:
                            section_links, link_log = await label_links(
                                content, spec, section_links
                            )
                        except Exception as exc:  # noqa: BLE001 — связь не ломает прогон
                            logger.warning(
                                "cad_section_link_failed",
                                generation_id=generation_id,
                                error=str(exc)[:200],
                            )
                            section_links, link_log = [], []
                        spec = attach_section_views(spec, section_links)
                        verification["section_links"] = section_links
                        await _record(
                            "verify.section_link",
                            "completed",
                            (
                                "Сечения связаны с пазами: "
                                f"{sum(1 for link in section_links if link.get('view_id'))}"
                                f" из {len(section_links)}"
                            ),
                            {"links": section_links, "questions": link_log},
                        )
                    # Масштаб штампа, подтверждённый отношением вида к штампу.
                    spec = attach_scale_evidence(spec, verification)
                    if verification["notes"]:
                        spec = {
                            **spec,
                            "optional_unresolved": list(
                                dict.fromkeys(
                                    [
                                        *(spec.get("optional_unresolved") or []),
                                        *verification["notes"],
                                    ]
                                )
                            ),
                        }

                unresolved = [str(i) for i in spec.get("unresolved", []) if str(i)]
                unresolved.extend(blocking_checks)
                if unresolved:
                    spec = {
                        **spec,
                        "unresolved": list(dict.fromkeys(unresolved)),
                    }
                spec_sheet = str(params.get("sheet_format") or "").upper() or None
                spec_landscape = (
                    str(params.get("sheet_orientation") or "landscape").lower() != "portrait"
                )

                # 3D-first: the part is built, and the sheet is what that part
                # looks like. Not a drawing that happens to have a model beside
                # it — the model IS the drawing's source, so two views cannot
                # disagree and a dimension cannot contradict what it labels.
                solid_result = await _build_spec_solid(
                    spec,
                    generation_id,
                    owner_sub,
                    sheet_format=spec_sheet,
                    landscape=spec_landscape,
                    require_source_evidence=True,
                    source_sha256=normalized_source_sha256,
                    source_uri=normalized_source_path,
                )
                if not solid_result or not solid_result.get("built"):
                    # The part could not be built, but the READING is not lost:
                    # it is the expensive half, it is often nearly right, and a
                    # person can finish it in the editor and rebuild. This is a
                    # review-required draft, not a terminal failure — the same
                    # ``done`` outcome as the post-build unresolved-dimension
                    # path further down, just without a solid to draw from.
                    reason = (solid_result or {}).get("error") or (
                        "по прочитанному не удалось собрать деталь"
                    )
                    blockers = [
                        str(item)
                        for item in (solid_result or {}).get("blockers") or []
                        if str(item)
                    ]
                    if blockers:
                        reason += ": " + "; ".join(blockers[:3])
                        if len(blockers) > 3:
                            reason += f"; и ещё {len(blockers) - 3} — см. журнал"
                    build_note = "3D-тело не построено: " + str(reason)[:700]
                    # The solid did not build, but a 2D draft from the SAME
                    # spec often still can (deterministic for rotation
                    # bodies; generative when one is assigned and the part is
                    # prismatic/complex) — best-effort, never raises past
                    # here, since a missing fallback must not sink the run.
                    fallback_ir = None
                    try:
                        from app.ai.cad_recognize.spec_vectorize import (
                            draft_from_spec_async,
                        )
                        from app.ai.schemas import AITask as _AITask
                        from app.ai.task_routing import get_routing_for as _get_routing_for

                        fallback_ir = await draft_from_spec_async(
                            spec,
                            draft_model=_get_routing_for(_AITask.CAD_SPEC_DRAFT).primary,
                            sheet_format=spec_sheet,
                            landscape=spec_landscape,
                        )
                    except Exception:  # noqa: BLE001 — best-effort fallback only
                        fallback_ir = None
                    revision_created = await _store_failed_reading(
                        factory,
                        gen_uuid,
                        spec,
                        crosscheck,
                        followup_log,
                        unresolved,
                        solid_result,
                        pipeline_manifest,
                        build_note=build_note,
                        fallback_ir=fallback_ir,
                        owner_sub=owner_sub,
                        verification=verification,
                    )
                    await _record(
                        "pipeline",
                        "completed",
                        (
                            "Оцифровка завершена без 3D-тела; сохранён 2D-черновик для правки — "
                            if revision_created
                            else "Оцифровка завершена без геометрии; чтение сохранено — "
                        )
                        + "откройте спецификацию, уточните недостающие размеры "
                        "и пересоберите.",
                        {
                            "solid_built": False,
                            "sheet_built": revision_created,
                            "warnings": len(unresolved),
                        },
                    )
                    return {
                        "ok": True,
                        "generation_id": generation_id,
                        "method": "spec",
                        "review_required": True,
                        "warnings": len(unresolved),
                        "solid_3d": False,
                        "entities": len(fallback_ir.entities) if fallback_ir is not None else 0,
                        "reason": reason,
                    }
                from app.ai.cad_source_projection import evaluate_source_projection

                solid_result["source_projection_verification"] = evaluate_source_projection(
                    spec, crosscheck, solid_result
                )
                engineering_graph = solid_result.pop("_engineering_model_graph", None)
                if engineering_graph is not None and verification and verification["items"]:
                    # Вердикты проверки — свидетельствами в граф: подтверждённое
                    # становится corroborated, опровергнутое — contradicted с
                    # измеренным вариантом рядом (выбор — за согласованием).
                    from app.ai.cad_recognize.verifiers.stage import apply_verification

                    try:
                        engineering_graph, _verdicts_written = apply_verification(
                            engineering_graph, verification, pass_id=f"verify-{generation_id}"
                        )
                    except Exception as exc:  # noqa: BLE001 — the graph without verdicts still stands
                        logger.warning(
                            "cad_verify_graph_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                if engineering_graph is not None and (solid_result.get("verification") or {}).get(
                    "ok"
                ):
                    # Переоткрытый ядром STEP совпал с построенным телом —
                    # свидетельство уровня 10 (brep_ifc_reopen).
                    from app.ai.cad_emg_compat import kernel_reopen_patch
                    from app.domain.engineering_model_graph import apply_graph_patch

                    try:
                        patch = kernel_reopen_patch(
                            engineering_graph,
                            solid_result.get("kernel_report") or {},
                            pass_id=f"kernel-{generation_id}",
                        )
                        if patch is not None:
                            engineering_graph = apply_graph_patch(engineering_graph, patch)
                    except Exception as exc:  # noqa: BLE001 — the graph without it still stands
                        logger.warning(
                            "cad_kernel_reopen_graph_failed",
                            generation_id=generation_id,
                            error=str(exc)[:200],
                        )
                    # Огибающая и уступы собранного тела вращения против вида,
                    # проверенного по листу, — свидетельство уровня 11
                    # (projection_comparison). Лист не в масштабе или грубый —
                    # свидетельства нет, код допуска остаётся.
                    front_view = ((solid_result.get("projection") or {}).get("views") or {}).get(
                        "front"
                    )
                    sheet_frame = (verification or {}).get("frame")
                    if (
                        content
                        and front_view
                        and sheet_frame
                        and (spec.get("main_view") or {}).get("outer")
                    ):
                        import io as _io

                        import numpy as _np
                        from PIL import Image as _Image

                        from app.ai.cad_emg_compat import projection_comparison_patch
                        from app.ai.cad_recognize.verifiers.projection_compare import (
                            compare_turned_projection,
                        )

                        try:
                            comparison = compare_turned_projection(
                                _np.asarray(_Image.open(_io.BytesIO(content)).convert("L")),
                                sheet_frame,
                                front_view,
                                spec,
                            )
                            solid_result["sheet_projection_comparison"] = comparison
                            await _record(
                                "verify.projection",
                                "completed",
                                f"Проекция тела против листа: {comparison['reason']}",
                                comparison,
                            )
                            patch = projection_comparison_patch(
                                engineering_graph, comparison, pass_id=f"projection-{generation_id}"
                            )
                            if patch is not None:
                                engineering_graph = apply_graph_patch(engineering_graph, patch)
                        except Exception as exc:  # noqa: BLE001 — сравнение не ломает сборку
                            logger.warning(
                                "cad_projection_compare_failed",
                                generation_id=generation_id,
                                error=str(exc)[:200],
                            )
                spec_ir = solid_result.pop("_sheet_ir", None)
                if spec_ir is None:
                    return await _fail(
                        "Оцифровка: деталь собрана, но CAD-ядро не смогло построить "
                        "по ней лист. Проверьте доступность cad-kernel.",
                        spec,
                    )
                spec_ir.source.generation_id = generation_id
                sheet_without_geometry = False
                _overlay_spec_annotations(spec_ir, spec)
                # Which of the read callouts made it onto the sheet. The old
                # check asked whether the drawn geometry measures the numbers it
                # was drawn FROM, which it cannot help but do; the question that
                # carries information is the opposite one — what did the sheet
                # say that the drawing does not show?
                spec_dim_check = _unplaced_callouts(solid_result, spec)
                solid_result.pop("_dimensions", None)
                validate_ir(spec_ir)
                from app.ai.cad_ir.dxf_render import verify_dxf_roundtrip
                from app.ai.cad_ir.schema import ValidationIssueIR

                dxf_roundtrip = verify_dxf_roundtrip(spec_ir)
                spec_ir.validation.dxf_reopens = bool(dxf_roundtrip.get("ok"))
                solid_result["dxf_roundtrip"] = dxf_roundtrip
                if not dxf_roundtrip.get("ok"):
                    spec_ir.validation.issues.append(
                        ValidationIssueIR(
                            code="DXF_SEMANTIC_ROUNDTRIP_FAILED",
                            severity="error",
                            level=2,
                            message_ru="DXF не прошёл повторное открытие и сверку сущностей/слоёв с CadIR",
                            fix_hint="Исправьте DXF-экспорт до выдачи результата",
                        )
                    )

                if spec_dim_check.get("status") != "ok":
                    spec_ir.validation.issues.append(
                        ValidationIssueIR(
                            code="SPEC_CALLOUTS_UNPLACED",
                            severity="error",
                            level=2,
                            message_ru=(
                                "Не все геометрические размеры исходника размещены: "
                                + ", ".join(spec_dim_check.get("unplaced") or [])
                            ),
                            fix_hint="Добавьте нужный вид/сечение или исправьте связь размера с feature",
                        )
                    )

                if unresolved:
                    spec_ir.validation.issues.append(
                        ValidationIssueIR(
                            code="SPEC_READER_UNRESOLVED",
                            severity="warn",
                            level=3,
                            message_ru=(
                                "Геометрия черновика требует решения пользователя: "
                                + "; ".join(dict.fromkeys(unresolved))
                            ),
                        )
                    )
                # An assumed dimension must be impossible to mistake for a read
                # one. It does not block — the whole point is that the part gets
                # built — but it is stated, per value, with the rule behind it.
                for assumption in assumptions:
                    spec_ir.validation.issues.append(
                        ValidationIssueIR(
                            code=(
                                "SPEC_VALUE_DERIVED"
                                if assumption.origin == "derived"
                                else "SPEC_VALUE_ASSUMED"
                            ),
                            severity="warn",
                            level=3,
                            message_ru=(
                                f"{assumption.path}.{assumption.field} = "
                                f"{assumption.value:g} мм — {assumption.rule}"
                            ),
                            fix_hint="Проверьте по исходному листу и поправьте в редакторе",
                        )
                    )
                # Even a dimensionally consistent redraw is only a proposal:
                # the person comparing it with the source decides whether it is
                # correct, needs editing, or should be rejected.
                spec_ir.digitization_status = "review_required"
                async with factory() as db:
                    gen = await db.get(ImageGeneration, gen_uuid)
                    if not gen or gen.status == ImageGenStatus.cancelled:
                        return {"cancelled": True}
                    normalized_path = (
                        f"image-gen/{gen.owner_sub or 'shared'}/{gen.id}_normalized.png"
                    )
                    upload_file(content, normalized_path, "image/png")
                    graph_row = None
                    graph_ref = None
                    if engineering_graph is not None:
                        from app.services.engineering_model_graph import (
                            persist_pipeline_graph,
                        )

                        graph_row = await persist_pipeline_graph(db, engineering_graph)
                        graph_ref = {
                            "revision_id": str(graph_row.id),
                            "graph_id": graph_row.graph_id,
                            "revision": graph_row.revision,
                            "canonical_sha256": graph_row.canonical_sha256,
                        }
                    gen.params = {
                        **(gen.params or {}),
                        "vectorize_method": "spec",
                        "description_mode": False,
                        "spec": spec,
                        "spec_dimension_check": spec_dim_check,
                        "spec_crosscheck": crosscheck,
                        # Прочитанное против самого листа — вердикт на элемент
                        # (панель «что проверено» показывает его оператору).
                        **({"spec_verification": verification} if verification else {}),
                        "dimension_graph": dimension_graph,
                        # Which values a second look recovered, which it failed
                        # to, and which answers were refused for having no
                        # callout behind them.
                        "spec_followup": followup_log,
                        "cad_reading": {
                            "spec": spec,
                            "attempts": spec.get("reader_attempts") or [],
                            "reader_models": (
                                pipeline_manifest.get("components", {})
                                .get("spec_reader", {})
                                .get("models", [])
                            ),
                            "followup": followup_log,
                            "crosscheck": crosscheck,
                            "dimension_graph": dimension_graph,
                            "unresolved": list(dict.fromkeys(unresolved)),
                            "assumptions": [item.as_dict() for item in assumptions],
                        },
                        # Every value that was completed rather than read, with
                        # the rule behind it — the review panel's own list.
                        "spec_assumptions": [item.as_dict() for item in assumptions],
                        "spec_review_warnings": list(dict.fromkeys(unresolved)),
                        "sheet_without_geometry": sheet_without_geometry,
                        "cad_pipeline_manifest": pipeline_manifest,
                        "normalized_source_path": normalized_path,
                        "solid_input": (solid_result or {}).get("kernel_input"),
                        **({"solid_3d": solid_result} if solid_result else {}),
                        **({"engineering_model_graph": graph_ref} if graph_ref is not None else {}),
                    }
                    spec_paths = dict((solid_result or {}).get("paths") or {})
                    protected_paths = {p for p in spec_paths.values() if isinstance(p, str) and p}
                    cad_revision = await cad_ir_store.save_revision(
                        db,
                        gen,
                        spec_ir,
                        origin="auto",
                        created_by=owner_sub,
                        keep_raster=None,
                        thin_px=2,
                        thick_px=4,
                        preserve_paths=protected_paths,
                    )
                    if graph_row is not None:
                        cad_revision.engineering_graph_revision_id = graph_row.id
                    if spec_paths:
                        post_params = dict(gen.params or {})
                        for kind in ("step", "iges", "stl", "topology"):
                            if spec_paths.get(kind):
                                post_params[f"{kind}_path"] = spec_paths[kind]
                        gen.params = _json_sanitize(post_params)
                    gen.status = ImageGenStatus.done
                    job = await studio_queue.job_for_generation(db, gen_uuid)
                    await studio_queue.mark_job_done(db, job)
                    await db.commit()
                await _record("pipeline.summary", "completed", "Итог прогона", await _summary(spec))
                await _record(
                    "pipeline",
                    "completed",
                    "Оцифровка завершена; чтение и результат сохранены",
                    {
                        "entities": len(spec_ir.entities),
                        "solid_built": bool(solid_result and solid_result.get("built")),
                        "build_status": (solid_result or {}).get("build_status", "blocked"),
                    },
                )
                return {
                    "ok": True,
                    "generation_id": generation_id,
                    "entities": len(spec_ir.entities),
                    "method": "spec",
                    "review_required": True,
                    "warnings": len(unresolved),
                    "solid_3d": bool(solid_result and solid_result.get("built")),
                }

            from app.ai.cad_recognize.spec_vectorize import (
                draft_from_spec_async,
                read_description_spec,
            )
            from app.ai.schemas import AITask
            from app.ai.task_routing import get_routing_for

            spec = await read_description_spec(description)
            if not spec:
                return await _fail(
                    "Метод «по описанию»: модель чтения не вернула валидную "
                    "EngineeringDrawingSpec. Проверьте назначение CAD reader и описание."
                )
            unresolved = [str(item) for item in spec.get("unresolved", []) if str(item)]
            if unresolved:
                return await _fail(
                    "Метод «по описанию»: построение остановлено — не определены "
                    "обязательные данные: " + ", ".join(unresolved[:8])
                )
            # Model 2: a generative drafter when one is assigned in Settings →
            # Models → Оцифровка → «Чертёжник» (e.g. a LoRA); else deterministic.
            draft_model = get_routing_for(AITask.CAD_SPEC_DRAFT).primary
            # Sheet + orientation → auto scale (ГОСТ 2.302). No sheet → free-fit.
            spec_sheet = str(params.get("sheet_format") or "").upper() or None
            spec_landscape = (
                str(params.get("sheet_orientation") or "landscape").lower() != "portrait"
            )
            spec_ir = await draft_from_spec_async(
                spec,
                draft_model=draft_model,
                sheet_format=spec_sheet,
                landscape=spec_landscape,
            )
            if spec_ir is None:
                return await _fail(
                    "Метод «по описанию»: назначенный чертёжник не смог построить "
                    "поддерживаемую параметрическую геометрию для этого профиля. "
                    "Попробуйте другую модель в Настройки → Модели → Оцифровка "
                    "или используйте трассировку с обязательной проверкой."
                )
            spec_ir.source.generation_id = generation_id
            _overlay_spec_annotations(spec_ir, spec)
            validate_ir(spec_ir)
            async with factory() as db:
                gen = await db.get(ImageGeneration, gen_uuid)
                if not gen or gen.status == ImageGenStatus.cancelled:
                    return {"cancelled": True}
                normalized_path = None
                if content:
                    normalized_path = (
                        f"image-gen/{gen.owner_sub or 'shared'}/{gen.id}_normalized.png"
                    )
                    upload_file(content, normalized_path, "image/png")
                gen.params = {
                    **(gen.params or {}),
                    "vectorize_method": "text_spec",
                    "description_mode": description_mode,
                    "spec": spec,
                    "cad_pipeline_manifest": pipeline_manifest,
                }
                if normalized_path:
                    gen.params["normalized_source_path"] = normalized_path
                await cad_ir_store.save_revision(
                    db,
                    gen,
                    spec_ir,
                    origin="auto",
                    created_by=owner_sub,
                    keep_raster=None,
                    thin_px=2,
                    thick_px=4,
                )
                gen.status = ImageGenStatus.done
                job = await studio_queue.job_for_generation(db, gen_uuid)
                await studio_queue.mark_job_done(db, job)
                await db.commit()
            return {
                "ok": True,
                "generation_id": generation_id,
                "entities": len(spec_ir.entities),
                "method": "spec",
            }

        # Stage 1: classical preprocess — same module the cleanup path trusts.
        try:
            from app.ai.drawing_cleanup import enhance_source_for_diffusion

            content = enhance_source_for_diffusion(content)
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.warning("cad_trace_enhance_failed", generation_id=generation_id, error=str(exc))

        # Stage 2: binarize.
        ink, w, h = _binarize(content)

        # Stage 3: OCR text (annotations + exclusion zones). When VLM
        # enrichment is on, keep low-confidence plausible reads so the VLM can
        # rescue them (Stage 3.5); otherwise filter them out to keep the
        # drawing clean.
        # VLM enrichment is ON by default (2026-07-17): tesseract alone
        # misreads dense CAD labels, and a local vision model (qwen3-vl)
        # re-reads the uncertain crops far better. Pass vlm_dimensions=false
        # to opt out (e.g. hosts without a vision model).
        vlm_enrich = params.get("vlm_dimensions", True)
        # Tesseract still runs — but only to supply exclusion boxes that keep
        # text ink out of the geometry tracer. It is a weak *reader*: it cannot
        # even detect isolated single glyphs or sub-10px title-block text, so a
        # tesseract-first text layer is capped by its detection blind spots.
        tess_texts, text_boxes = _ocr_text_entities(content, lenient=bool(vlm_enrich))
        text_entities = tess_texts

        # Stage 3.5: primary text layer from a local vision model. qwen3-vl
        # reads whole-sheet text (single letters/digits, small annotations)
        # that tesseract never detects, and grounds each read with a box.
        # Confidential: local model only. Falls back to tesseract + per-crop
        # enrichment when no VLM is reachable.
        vlm_texts: list = []
        if vlm_enrich:
            try:
                from app.ai.vlm_dimensions import read_sheet_text_entities

                vlm_texts = await read_sheet_text_entities(content, confidential=True)
            except Exception as exc:  # noqa: BLE001 — text read must never sink digitize
                logger.warning("cad_trace_vlm_sheet_text_failed", error=str(exc))
                vlm_texts = []

        if vlm_texts:
            # VLM read is the primary text layer.
            text_entities = vlm_texts
            logger.info("cad_trace_vlm_sheet_text", texts=len(vlm_texts))
        elif vlm_enrich:
            # No VLM sheet read (model down/empty) → tesseract + per-crop
            # enrichment, then the strict post-VLM filter (previous behavior).
            try:
                await _enrich_text_with_vlm(text_entities, content)
            except Exception as exc:  # noqa: BLE001 — enrichment must never sink digitize
                logger.warning("cad_trace_vlm_enrich_failed", error=str(exc))
            before = len(text_entities)
            text_entities = [
                e
                for e in text_entities
                if e.confidence * 100
                >= (
                    _TEXT_MIN_CONF_SINGLE
                    if len((e.text or "").strip()) <= 1
                    else _TEXT_MIN_CONF_SHORT
                    if len((e.text or "").strip()) == 2
                    else _TEXT_MIN_CONF_LONG
                )
            ]
            if before != len(text_entities):
                logger.info(
                    "cad_trace_post_vlm_text_filter",
                    kept=len(text_entities),
                    dropped=before - len(text_entities),
                )

        from app.ai.cad_profile import choose_profile

        profile_decision = choose_profile(
            requested_profile,
            [entity.text for entity in text_entities],
            str(params.get("source_filename") or ""),
        )

        # Stage 4: scale (manual override wins; else frame detection).
        manual_scale = params.get("scale_mm_per_px")
        confirmed_format = str(params.get("sheet_format") or "").upper() or None
        sheet_format = None
        frame_quad = None
        scale_source = None
        if manual_scale:
            scale = float(manual_scale)
            scale_source = "manual"
        else:
            frame_quad = _detect_sheet_frame_quad(ink, w, h)
            scale, sheet_format = (
                _scale_from_quad(frame_quad, w, h, confirmed_format)
                if frame_quad is not None
                else (None, None)
            )
            if scale is not None:
                scale_source = "sheet_format"

        # Stage 4.5 (Ф4.4): title block (основная надпись) presence, purely
        # geometric — no OCR/VLM read of its FIELDS yet, just "is there one
        # and where" so the UI/normcontrol can point at it. The one field we
        # DO read here: a stated scale ("М 1:2") from OCR text that already
        # landed inside the region — the real producer for
        # ESKD_SCALE_NONSTANDARD's title_block["scale"] check.
        title_block = _detect_title_block(ink, w, h) or {}
        if title_block:
            stamp_scale = _extract_stamp_scale(text_entities, title_block["region"])
            if stamp_scale:
                title_block["scale"] = stamp_scale

        # Stage 5: recognize geometry — neural (if available) arbitrated
        # against CV by independent coverage scoring, never by the model's
        # own say-so (see cad_recognize/verify.arbitrate_recognition).
        # Do NOT pre-exclude text regions from tracing: on a real drawing the
        # dimension text sits ON the part (leader/dimension lines, hatching),
        # so blanking text boxes deletes the geometry too — measured on
        # detal_126 it dropped the main shaft body, ~78% of segments (2619 ->
        # 584). Instead trace everything and remove only segments that lie
        # ENTIRELY inside a text glyph's tight box afterwards.
        arbitration = arbitrate_recognition(
            ink, None, TechnicalVectorizerRecognizer(), CvRecognizer()
        )
        # B1: an empty recognition is a hard failure only when the sheet
        # itself is pathological (no ink at all / near-solid black). Anything
        # in between degrades to a reviewable draft: the ink ships as raster
        # passthrough with whatever frame/text WAS recognized, flagged
        # RECOGNITION_EMPTY — the user reviews and traces in the editor
        # instead of hitting a dead "лист слишком плотный или пустой" error.
        degraded_recognition = not arbitration.entities
        ink_fraction = float((ink > 0).mean())
        if degraded_recognition and not 0.0 < ink_fraction <= _DEGRADED_MAX_INK_FRACTION:
            return await _fail(
                "Не удалось распознать линейную графику: лист "
                + (
                    "пустой. "
                    if ink_fraction <= 0.0
                    else "почти полностью залит — не похож на линейный чертёж. "
                )
                + "Попробуйте сначала пропустить фото через режим «Очистка»."
            )
        keep_raster = arbitration.keep_raster
        thin_px, thick_px = arbitration.thin_px, arbitration.thick_px
        if degraded_recognition:
            keep_raster = ink > 0

        # The frame quad (Stage 4) is emitted as real Segment entities here,
        # not just used for scale — see _frame_segments_from_quad for why
        # skeleton-traced fragments alone systematically under-recognize a
        # sheet border. Coverage is rescored below to reflect it.
        frame_segments = _frame_segments_from_quad(frame_quad) if frame_quad is not None else []

        # Stage 5.4 (B2): reconstruct dimensions from OCR value labels paired
        # with the thin lines they annotate — a размер is a dimension line +
        # value, not floating text over a stroke. Deterministic; anything
        # ambiguous stays as separate text + line. Frame segments are contour,
        # not thin, so they can never be consumed here.
        recognized = _drop_in_glyph_segments(arbitration.entities, text_entities)
        geometry, text_entities, dim_count = reconstruct_dimensions(
            recognized,
            text_entities,
            scale,
            w,
            h,
        )

        frame_px = None
        if frame_quad is not None:
            import cv2

            fx, fy, fw, fh = cv2.boundingRect(frame_quad)
            frame_px = [float(fx), float(fy), float(fw), float(fh)]

        ir = CadIR(
            source=SourceInfo(
                generation_id=generation_id, image_width=w, image_height=h, kind="scan"
            ),
            scale=scale,
            scale_source=scale_source,
            sheet=SheetInfo(
                format=sheet_format,
                frame=frame_quad is not None,
                title_block=title_block,
                frame_px=frame_px,
            ),
            entities=[*geometry, *frame_segments, *text_entities],
            recognizer_used=arbitration.recognizer_used,
        )

        # Stage 5.5 (Ф4.3, opt-in via params): escalate ambiguous thin lines
        # (axis/hidden/dim all render as the same thin stroke in raster —
        # the CV width-only heuristic can't tell them apart) to a VLM crop
        # classification. Same non-blocking, off-by-default contract as
        # Stage 3.5.
        if params.get("vlm_lines"):
            await _enrich_lines_with_vlm(ir, content)

        # Stage 6: verification score. Rescored when frame segments were
        # added (Stage 5) or dimensions reconstructed (Stage 5.4) —
        # arbitration.score predates both and would misreport recall.
        # Dimension leader lines still rasterize, so coverage is preserved.
        score = (
            score_coverage(
                [*geometry, *frame_segments],
                ink,
                keep_raster,
                thin_px,
                thick_px,
            )
            if (frame_segments or dim_count)
            else arbitration.score
        )
        apply_to_ir(ir, score)

        # Stage 6.7 (Ф4.2/4.3): cross-check any VLM reading/line-class
        # hypotheses attached in Stage 3.5/5.5 — promotes a decisive winner,
        # queues genuine ambiguity for human review. No-op when nothing has
        # alternatives.
        from app.ai.cad_hypothesis import resolve_hypotheses, resolve_line_hypotheses

        resolve_hypotheses(ir)
        resolve_line_hypotheses(ir)

        _assess_export_fidelity(ir, ink, keep_raster, thin_px, thick_px)
        validate_ir(ir)

        # Recognition-provenance signals are appended AFTER validate_ir:
        # validate_ir rebuilds the issue list from IR-derivable checks (plus
        # sticky DIFFUSION_*) and cannot re-derive these pipeline facts —
        # appended before it, they were silently wiped (pre-existing bug for
        # NEURAL_UNAVAILABLE/RECOGNIZER_DISCREPANCY). Their lifecycle is
        # intentionally revision-0-only: the next revalidation after a human
        # edit drops them, while quality gating stays with COVERAGE_LOW.
        from app.ai.cad_ir.schema import ValidationIssueIR

        if degraded_recognition:
            ir.validation.issues.append(
                ValidationIssueIR(
                    code="RECOGNITION_EMPTY",
                    severity="error",
                    message_ru=(
                        "Векторная геометрия не распознана — лист сохранён растровой подложкой "
                        "с рамкой и текстом. Проверьте исходник, попробуйте режим «Очистка» "
                        "или обведите геометрию вручную в редакторе."
                    ),
                )
            )
        if not arbitration.neural_available:
            ir.validation.issues.append(
                ValidationIssueIR(
                    code="NEURAL_UNAVAILABLE",
                    severity="info",
                    message_ru="Нейросетевой распознаватель недоступен — использован классический CV-путь.",
                )
            )
        if arbitration.discrepancy:
            n = arbitration.notes
            ir.validation.issues.append(
                ValidationIssueIR(
                    code="RECOGNIZER_DISCREPANCY",
                    severity="warn",
                    message_ru=(
                        f"Нейросеть и классический CV дали расходящиеся результаты "
                        f"({n.get('neural_entities')} vs {n.get('cv_entities')} элементов) "
                        f"— использован результат {arbitration.recognizer_used}, сверьте с оригиналом."
                    ),
                )
            )

        if degraded_recognition or not arbitration.neural_available or arbitration.discrepancy:
            ir.digitization_status = "review_required"

        # Stage 6.5: pixel provenance for diffusion-derived sources — diffusion
        # output is not a truth source. Findings are sticky (survive later
        # revalidation) until the flagged entities are resolved by a human.
        if parent_operation in ("cleanup", "edit", "inpaint", "eskd", "generate"):
            from app.ai.cad_ir.schema import ReviewItem, ValidationIssueIR
            from app.ai.pixel_provenance import (
                diffusion_change_masks,
                entities_in_mask,
                mask_regions,
                uncovered_added_regions,
            )

            masks = None
            if parent_source_path:
                try:
                    masks = diffusion_change_masks(ink, download_file(parent_source_path))
                except Exception:  # noqa: BLE001
                    masks = None
            if masks is not None:
                added, removed = masks
                flagged = entities_in_mask(
                    ir.entities, added, arbitration.thin_px, arbitration.thick_px
                )
                logger.info(
                    "diffusion_provenance", flagged=len(flagged), removed_px=int(removed.sum())
                )
                if flagged:
                    ir.validation.issues.append(
                        ValidationIssueIR(
                            code="DIFFUSION_ADDED_INK",
                            severity="warn",
                            entity_ids=flagged,
                            message_ru=(
                                f"{len(flagged)} элемент(ов) распознаны из областей, ДОРИСОВАННЫХ "
                                "диффузионной очисткой, — их не было на исходном фото. Подтвердите или удалите."
                            ),
                        )
                    )
                    queued = {r.entity_id for r in ir.review}
                    for eid in flagged:
                        if eid not in queued:
                            ir.review.append(ReviewItem(entity_id=eid, reason="diffusion_modified"))
                # Added ink that never became an entity (raster-passthrough
                # zones like OCR exclusions) must not ship silently either.
                flagged_entities = [e for e in ir.entities if e.id in set(flagged)]
                orphan_boxes = uncovered_added_regions(
                    added, flagged_entities, arbitration.thin_px, arbitration.thick_px
                )
                if orphan_boxes:
                    ir.validation.issues.append(
                        ValidationIssueIR(
                            code="DIFFUSION_ADDED_INK",
                            severity="warn",
                            message_ru=(
                                f"Диффузионная очистка ДОРИСОВАЛА графику в {len(orphan_boxes)} "
                                f"растровых зон(ах), не ставших элементами (крупнейшая: {orphan_boxes[0]}). "
                                "Сверьте эти области с оригиналом."
                            ),
                        )
                    )
                boxes = mask_regions(removed)
                if boxes:
                    ir.validation.issues.append(
                        ValidationIssueIR(
                            code="DIFFUSION_REMOVED_INK",
                            severity="warn",
                            message_ru=(
                                f"Диффузионная очистка СТЁРЛА {len(boxes)} участок(ов) исходной графики "
                                f"(крупнейший: {boxes[0]}). Сверьте с оригиналом."
                            ),
                        )
                    )
            else:
                ir.validation.issues.append(
                    ValidationIssueIR(
                        code="DIFFUSION_SOURCE_UNVERIFIED",
                        severity="warn",
                        message_ru=(
                            "Источник — результат генеративной модели, и сверка с оригиналом недоступна: "
                            "происхождение графики не подтверждено. Проверяйте размеры по бумажному оригиналу."
                        ),
                    )
                )

        # Stage 7: persist revision 0 + renders.
        async with factory() as db:
            gen = await db.get(ImageGeneration, gen_uuid)
            if not gen or gen.status == ImageGenStatus.cancelled:
                return {"cancelled": True}
            normalized_path = f"image-gen/{gen.owner_sub or 'shared'}/{gen.id}_normalized.png"
            upload_file(content, normalized_path, "image/png")
            gen.params = {
                **(gen.params or {}),
                "normalized_source_path": normalized_path,
                "digitization_profile": profile_decision.profile,
                "digitization_type": digitization_type.normalized,
                "digitization_profile_confidence": profile_decision.confidence,
                "digitization_profile_evidence": list(profile_decision.evidence),
                "cad_pipeline_manifest": build_cad_pipeline_manifest(
                    profile=profile_decision.profile,
                    method="trace",
                    source_sha256=source_sha256,
                    digitization_type=digitization_type.normalized,
                ),
            }
            await cad_ir_store.save_revision(
                db,
                gen,
                ir,
                origin="auto",
                created_by=owner_sub,
                keep_raster=keep_raster,
                thin_px=thin_px,
                thick_px=thick_px,
            )
            gen.status = ImageGenStatus.done
            job = await studio_queue.job_for_generation(db, gen_uuid)
            await studio_queue.mark_job_done(db, job)
            await db.commit()

            if owner_sub:
                try:
                    from app.services import push

                    await push.push_to_user(
                        db=db,
                        user_sub=owner_sub,
                        title="Оцифровка готова",
                        body="Чертёж распознан — открыт в CAD-редакторе, DXF и проверка доступны.",
                        action_url=f"/cad/{generation_id}",
                        notification_type="image_ready",
                    )
                except Exception:  # noqa: BLE001
                    pass

        return {
            "ok": True,
            "generation_id": generation_id,
            "entities": len(ir.entities),
            "coverage": [arbitration.score.recall, arbitration.score.precision],
            "recognizer_used": arbitration.recognizer_used,
        }
    except Exception as exc:  # noqa: BLE001
        # Со стеком: без него сообщение вида «Coordinate 'lower' is less than
        # 'upper'» не указывает ни на стадию, ни на файл, а обрезок изображения
        # в конвейере полтора десятка. Единственный прогон стоит минуты.
        logger.warning(
            "cad_trace_failed",
            generation_id=generation_id,
            error=str(exc),
            traceback=traceback.format_exc(limit=25),
        )
        return await _fail(f"{type(exc).__name__}: {exc}")
    finally:
        reset_cad_process_recorder(recorder_token)


@celery_app.task(
    bind=True,
    name="cad_trace.build_3d_from_ir",
    max_retries=0,
    soft_time_limit=1800,
    time_limit=1900,
)
def build_3d_from_ir(
    self,
    generation_id: str,
    actor_sub: str | None = None,
    method: str = "cad_api",
    digitization_type: str | None = None,
) -> dict:
    """Build a 3D CAD model (STEP/IGES/STL/topology + EMG) from an existing
    vector ``CadIR`` revision (imported DXF/DWG or lossless vector PDF),
    skipping Stage-1 VLM OCR and preserving the user's 2D vector IR."""
    return run_async(
        _build_3d_from_ir(
            generation_id,
            actor_sub=actor_sub,
            method=method,
            digitization_type=digitization_type,
        )
    )


async def _build_3d_from_ir(
    generation_id: str,
    *,
    actor_sub: str | None = None,
    method: str = "cad_api",
    digitization_type: str | None = None,
) -> dict:
    import hashlib as _hashlib
    import json as _json
    import uuid as _uuid

    from app.ai.cad_api_constructor.vector_context import reading_from_cad_ir
    from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
    from app.ai.cad_ir.png_render import render_ir_to_png
    from app.ai.cad_process_log import install_cad_process_recorder, reset_cad_process_recorder
    from app.ai.gpu_auto_switch import precision_task_session
    from app.ai.schemas import AITask as _AITask
    from app.ai.task_routing import get_routing_for as _get_routing_for
    from app.config import settings as _settings
    from app.db.models import ImageGeneration, ImageGenStatus
    from app.db.session import _get_session_factory
    from app.services import cad_ir_store
    from app.storage import upload_file

    factory = _get_session_factory()
    gen_uuid = _uuid.UUID(generation_id)
    chosen_method = method if method in ("cad_native", "cad_agent") else "cad_api"

    async with factory() as db:
        gen = await db.get(ImageGeneration, gen_uuid)
        if gen is None:
            return {"ok": False, "error": "Генерация не найдена"}
        rev = await cad_ir_store.latest_revision(db, gen_uuid)
        if rev is None:
            return {"ok": False, "error": "У чертежа нет векторного CAD IR для построения 3D"}
        ir = cad_ir_store.load_ir(rev)
        owner_sub = actor_sub or gen.owner_sub
        gen_params = dict(gen.params or {})

    async def _record(
        stage: str,
        status: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        await _append_cad_process_event(gen_uuid, stage, status, message, details)

    recorder_token = install_cad_process_recorder(_record)
    try:
        rendered_png = render_ir_to_png(
            ir,
            keep_raster=None,
            thin_px=2,
            thick_px=4,
            draw_text=True,
        )
        norm_src_path = f"image-gen/{owner_sub or 'shared'}/{generation_id}_vector_3d.png"
        norm_src_sha256 = _hashlib.sha256(rendered_png).hexdigest()
        upload_file(rendered_png, norm_src_path, "image/png")

        precomputed_reading = reading_from_cad_ir(ir, rendered_png=rendered_png)
        await _record(
            "cad_api.vector_context",
            "completed",
            (
                f"Извлечён векторный контекст ({len(ir.entities)} примитивов) → "
                f"Stage-1 OCR пропущен, запуск {chosen_method}"
            ),
            {
                "entities": len(ir.entities),
                "regions": len(precomputed_reading.detected_regions),
                "labels": len(precomputed_reading.extracted_labels),
                "method": chosen_method,
            },
        )
        _views_task = (
            _AITask.CAD_SPEC_READ
            if _get_routing_for(_AITask.CAD_SPEC_READ).primary
            else _AITask.DRAWING_ANALYSIS_VLM
        )
        _seed_passport = (
            gen_params.get("seed_cad_3d_spec")
            if isinstance(gen_params.get("seed_cad_3d_spec"), dict)
            else None
        )
        async with precision_task_session(_views_task, reason=f"vector_to_3d_{chosen_method}"):
            if chosen_method == "cad_native":
                views_result = await _run_cad_native_method(
                    rendered_png,
                    generation_id,
                    owner_sub,
                    _record,
                    seed_passport=_seed_passport,
                    digitization_type=digitization_type or gen_params.get("digitization_type"),
                    precomputed_reading=precomputed_reading,
                )
            elif chosen_method == "cad_agent":
                views_result = await _run_cad_agent_method(
                    rendered_png,
                    generation_id,
                    owner_sub,
                    _record,
                    seed_passport=_seed_passport,
                    digitization_type=digitization_type or gen_params.get("digitization_type"),
                    precomputed_reading=precomputed_reading,
                )
            else:
                views_result = await _run_cad_api_method(
                    rendered_png,
                    generation_id,
                    owner_sub,
                    _record,
                    seed_passport=_seed_passport,
                    digitization_type=digitization_type or gen_params.get("digitization_type"),
                    precomputed_reading=precomputed_reading,
                )

        views_spec = views_result.pop("views_spec", None)
        solid = dict(views_result.get("solid_3d") or {})
        has_solid = bool(solid.get("built"))
        paths = dict(solid.get("paths") or {})
        artifact_path_fields = {
            f"{kind}_path": paths[kind]
            for kind in ("step", "iges", "stl", "topology")
            if paths.get(kind)
        }

        emg_ref = None
        emg_row_id = None
        active_spec: dict[str, Any] | None = None
        if (
            has_solid
            and isinstance(solid.get("feature_tree"), dict)
            and _settings.emg_enabled_for("mechanical")
        ):
            from app.services.engineering_model_graph import persist_feature_tree_revision

            candidate = FeatureTreeCandidate.model_validate(solid["feature_tree"])
            tb = dict(
                (views_result.get("views_reading") or {}).get("part_info")
                or (ir.sheet.title_block if ir.sheet else {})
                or {}
            )
            part_name = str(tb.get("name") or "").strip() or str(
                solid.get("label") or candidate.label or "деталь"
            )
            bounds = solid.get("bounds_mm") or {}
            bx = float(bounds.get("x") or 50.0) if isinstance(bounds, dict) else 50.0
            by = float(bounds.get("y") or 50.0) if isinstance(bounds, dict) else 50.0
            bz = float(bounds.get("z") or 20.0) if isinstance(bounds, dict) else 20.0
            if isinstance(views_spec, dict) and (
                views_spec.get("main_view")
                or views_spec.get("views")
                or views_spec.get("engine") == "cad_native"
            ):
                active_spec = dict(views_spec)
                if not active_spec.get("part"):
                    active_spec["part"] = part_name
            else:
                active_spec = {
                    "schema_version": 1,
                    "part": part_name,
                    "title_block": tb,
                    "main_view": {
                        "type": "plate",
                        "profile": {
                            "shape": "rectangle",
                            "width_mm": max(1.0, round(bx, 3)),
                            "height_mm": max(1.0, round(by, 3)),
                            "thickness_mm": max(1.0, round(bz, 3)),
                        },
                    },
                    "views": [
                        {"kind": "front", "view_id": "views-front", "relation": "primary"},
                        {"kind": "top", "view_id": "views-top"},
                        {"kind": "side", "view_id": "views-side"},
                    ],
                    "unresolved": [],
                }
            patch_digest = _hashlib.sha256(
                _json.dumps(
                    candidate.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            async with factory() as db:
                emg_row = await persist_feature_tree_revision(
                    db,
                    graph_id=f"image-generation:{gen_uuid}",
                    spec=active_spec,
                    candidate=candidate,
                    producer="system",
                    pass_id=f"vector-3d:{gen_uuid}",
                    idempotency_key=f"vector-3d:{gen_uuid}:{patch_digest}",
                    source_sha256=norm_src_sha256,
                    source_uri=norm_src_path,
                    views_reading=views_result.get("views_reading"),
                )
                emg_row_id = emg_row.id
                emg_ref = {
                    "revision_id": str(emg_row.id),
                    "graph_id": emg_row.graph_id,
                    "revision": emg_row.revision,
                    "canonical_sha256": emg_row.canonical_sha256,
                }
                await db.commit()

        async with factory() as db:
            gen = await db.get(ImageGeneration, gen_uuid)
            if gen is None:
                return {"ok": False, "error": "Генерация не найдена"}
            # Preserve the user's imported vector CadIR untouched; only link EMG + 3D artifacts.
            if emg_row_id is not None:
                cur_rev = await cad_ir_store.latest_revision(db, gen_uuid)
                if cur_rev is not None:
                    cur_rev.engineering_graph_revision_id = emg_row_id
            next_params = {
                **(gen.params or {}),
                "vectorize_method": chosen_method,
                "vector_3d_source": True,
                "normalized_source_path": (gen.params or {}).get("normalized_source_path")
                or norm_src_path,
                "normalized_source_sha256": (gen.params or {}).get("normalized_source_sha256")
                or norm_src_sha256,
                "views_reading": views_result.get("views_reading"),
                "solid_3d": solid,
                **({"views_spec": views_spec} if views_spec else {}),
                **({"spec": active_spec, "spec_source": "vector_ir"} if active_spec else {}),
                **({"engineering_model_graph": emg_ref} if emg_ref else {}),
                **artifact_path_fields,
            }
            gen.params = _json_sanitize(next_params)
            gen.status = ImageGenStatus.done
            gen.error = (
                None
                if has_solid
                else (solid.get("error") or "Не удалось построить 3D из векторного чертежа")
            )
            await db.commit()

        await _record(
            "pipeline",
            "completed" if has_solid else "failed",
            "3D-модель построена из векторного чертежа"
            if has_solid
            else (solid.get("error") or "Не удалось построить 3D"),
            {"terminal": True, "built": has_solid, "method": chosen_method},
        )
        return {
            "ok": has_solid,
            "generation_id": generation_id,
            "method": chosen_method,
            "built": has_solid,
            "solid_3d": solid,
        }
    finally:
        reset_cad_process_recorder(recorder_token)
