"""Celery task: agent-driven tech process generation from drawing.

Pipeline (9 steps):
  1. drawing_features   — load DrawingFeature records
  2. surface_analysis   — extract SurfaceMachiningSpec candidates
  3. blank_selection    — recommend blank type / BlankSpec
  4. operation_drafting — group surfaces → ManufacturingOperation rows
  5. equipment_matching — assign machines to operations
  6. cutting_params     — update cutting_parameters on each operation
  7. time_norms         — calculate To/Tv/Tsht/Tsht-k
  8. normcontrol        — run NormControl checks (if auto_normcontrol=True)
  9. graph_update       — build knowledge-graph edges drawing→plan→operations
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.tasks.async_runner import run_async
from app.tasks.celery_app import celery_app

logger = structlog.get_logger()

TP_PIPELINE_STEPS = [
    ("drawing_features", "Загрузка признаков чертежа"),
    ("surface_analysis", "Анализ поверхностей"),
    ("blank_selection", "Подбор заготовки"),
    ("operation_drafting", "Формирование операций"),
    ("equipment_matching", "Подбор оборудования"),
    ("cutting_params", "Расчёт режимов резания"),
    ("time_norms", "Нормирование"),
    ("normcontrol", "Нормоконтроль"),
    ("graph_update", "Обновление графа знаний"),
]


def _get_sync_session() -> Session:
    engine = create_engine(settings.database_url_sync, pool_pre_ping=True)
    return Session(engine)


def _default_steps() -> list[dict]:
    return [{"key": k, "label": lbl, "status": "pending"} for k, lbl in TP_PIPELINE_STEPS]


def _set_step(steps: list[dict], key: str, status: str, error: str | None = None) -> list[dict]:
    result = []
    for s in steps:
        if s["key"] == key:
            s = {**s, "status": status}
            if error:
                s["error"] = error
        result.append(s)
    return result


@celery_app.task(
    bind=True,
    name="tp_generation.generate_from_drawing",
    max_retries=2,
    soft_time_limit=300,
    time_limit=360,
)
def generate_tp_from_drawing(
    self,
    plan_id: str,
    drawing_id: str,
    batch_size: int = 1,
    auto_normcontrol: bool = True,
    created_by: str = "sveta",
) -> dict[str, Any]:
    """
    Full tech-process generation pipeline for plan_id from drawing_id.
    Runs synchronously inside Celery worker.
    """
    try:
        # Persistent per-process loop: keeps the async engine's pooled
        # connections valid across tasks (see app.tasks.async_runner).
        return run_async(
            _generate_tp_async(
                plan_id=plan_id,
                drawing_id=drawing_id,
                batch_size=batch_size,
                auto_normcontrol=auto_normcontrol,
                created_by=created_by,
            )
        )
    except Exception as exc:
        logger.error("tp_generation_failed", plan_id=plan_id, error=str(exc))
        raise self.retry(exc=exc, countdown=15)


async def _generate_tp_async(
    plan_id: str,
    drawing_id: str,
    batch_size: int,
    auto_normcontrol: bool,
    created_by: str,
) -> dict[str, Any]:
    from app.ai.normcontrol_agent import run_normcontrol
    from app.ai.tp_generator import (
        calculate_cutting_parameters,
        calculate_time_norms,
        draft_operations_from_surfaces,
        extract_tp_features_from_drawing,
        link_surfaces_to_operations,
        recommend_blank,
        save_surface_specs,
        select_equipment,
    )
    from app.db.models import (
        Drawing,
        DrawingStatus,
        ManufacturingProcessPlan,
        SurfaceMachiningSpec,
    )

    plan_uuid = uuid.UUID(plan_id)
    drawing_uuid = uuid.UUID(drawing_id)

    db = _get_sync_session()
    steps = _default_steps()

    try:
        plan = (
            db.query(ManufacturingProcessPlan)
            .filter(ManufacturingProcessPlan.id == plan_uuid)
            .first()
        )
        if not plan:
            raise ValueError(f"ProcessPlan {plan_id} not found")

        drawing = db.query(Drawing).filter(Drawing.id == drawing_uuid).first()
        if not drawing:
            raise ValueError(f"Drawing {drawing_id} not found")

        # Guard: if drawing has not been analyzed yet (or has no features), run VLM extraction on the spot
        if (
            drawing.status not in (DrawingStatus.analyzed, DrawingStatus.needs_review)
            or not drawing.features
        ):
            storage_path = (drawing.metadata_ or {}).get("storage_path")
            if not storage_path and drawing.document_id:
                from app.db.models import Document

                doc_row = db.query(Document).filter(Document.id == drawing.document_id).first()
                storage_path = doc_row.storage_path if doc_row else None
            fmt = (drawing.format or "").lower().lstrip(".")
            if storage_path and fmt in {"pdf", "png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif"}:
                from app.db.models import DrawingFeature, FeatureDimension, FeatureSurface
                from app.domain.drawing_process_planner import read_drawing_with_vlm
                from app.storage import download_file
                from app.tasks.drawing_analysis import (
                    _safe_dim_type,
                    _safe_feature_type,
                    _safe_roughness_type,
                )
                from app.tasks.extraction import _SURFACE_TO_FEATURE_TYPE

                file_bytes = download_file(storage_path)
                if file_bytes:
                    analysis, vlm_model = await read_drawing_with_vlm(
                        file_bytes,
                        file_name=drawing.filename,
                    )
                    drawing.drawing_number = analysis.designation or drawing.drawing_number
                    drawing.part_class = analysis.part_class or drawing.part_class
                    drawing.title_block = {
                        **(drawing.title_block or {}),
                        "title": analysis.part_name,
                        "drawing_number": analysis.designation,
                        "material": analysis.material,
                        "mass_kg": analysis.mass_kg,
                        "scale": analysis.scale,
                    }
                    drawing.status = (
                        DrawingStatus.analyzed if analysis.material else DrawingStatus.needs_review
                    )
                    drawing.metadata_ = {
                        **(drawing.metadata_ or {}),
                        "vlm_model": vlm_model,
                        "vlm_analysis": analysis.model_dump(),
                    }
                    if not drawing.features and analysis.surfaces:
                        for idx, surf in enumerate(analysis.surfaces[:60]):
                            ftype = _safe_feature_type(
                                _SURFACE_TO_FEATURE_TYPE.get(surf.surface_type, "other")
                            )
                            feat = DrawingFeature(
                                drawing_id=drawing.id,
                                feature_type=ftype,
                                name=surf.name or f"Поверхность {idx + 1}",
                                description=surf.gdt_notes or surf.thread_spec,
                                sort_order=idx,
                                confidence=0.85,
                                source_view="full",
                                ai_raw=surf.model_dump(),
                            )
                            db.add(feat)
                            db.flush()
                            if surf.diameter_mm is not None:
                                db.add(
                                    FeatureDimension(
                                        feature_id=feat.id,
                                        dim_type=_safe_dim_type("diameter"),
                                        nominal=float(surf.diameter_mm),
                                        fit_system=surf.tolerance,
                                    )
                                )
                            if surf.roughness_ra is not None:
                                db.add(
                                    FeatureSurface(
                                        feature_id=feat.id,
                                        roughness_type=_safe_roughness_type("Ra"),
                                        value=float(surf.roughness_ra),
                                    )
                                )
                    db.flush()
            elif drawing.status not in (DrawingStatus.analyzed, DrawingStatus.needs_review):
                from app.tasks.drawing_analysis import analyze_drawing

                if drawing.status == DrawingStatus.uploaded:
                    analyze_drawing.delay(str(drawing_id), None, False, 6, None)
                raise ValueError(
                    f"Чертёж ещё не обработан (статус: {drawing.status.value}). "
                    "Анализ запущен автоматически, повторите через несколько минут."
                )

        material = (
            plan.material or (drawing.title_block or {}).get("material", "Сталь 45") or "Сталь 45"
        )

        def _save_steps():
            plan.metadata_ = {**(plan.metadata_ or {}), "tp_pipeline_steps": steps}
            db.flush()
            db.commit()

        # ── Step 1: drawing_features ──────────────────────────────────────────
        steps = _set_step(steps, "drawing_features", "running")
        _save_steps()

        features = drawing.features
        if not features:
            logger.warning("tp_no_drawing_features", drawing_id=drawing_id)

        steps = _set_step(steps, "drawing_features", "done")
        _save_steps()

        # ── Step 2: surface_analysis ──────────────────────────────────────────
        steps = _set_step(steps, "surface_analysis", "running")
        _save_steps()

        surface_dicts = extract_tp_features_from_drawing(drawing, plan_uuid, db)
        surface_rows = save_surface_specs(surface_dicts, db)

        steps = _set_step(steps, "surface_analysis", "done")
        _save_steps()

        # ── Step 3: blank_selection ───────────────────────────────────────────
        steps = _set_step(steps, "blank_selection", "running")
        _save_steps()

        from app.db.models import BlankSpec

        dims: dict[str, float] = {}
        if drawing.title_block:
            mass_kg = drawing.title_block.get("mass_kg")
        else:
            mass_kg = None

        # Use 3D bounding box from STEP/IGES if available (precise КИМ calculation)
        bounding_box_mm = drawing.bounding_box if drawing.bounding_box else None
        blank_data = recommend_blank(
            material,
            dims,
            mass_kg,
            annual_volume=batch_size,
            bounding_box_mm=bounding_box_mm,
        )
        existing_blank = db.query(BlankSpec).filter(BlankSpec.process_plan_id == plan_uuid).first()
        if existing_blank:
            for k, v in blank_data.items():
                setattr(existing_blank, k, v)
            blank_spec = existing_blank
        else:
            blank_spec = BlankSpec(process_plan_id=plan_uuid, **blank_data)
            db.add(blank_spec)
        db.flush()
        plan.blank_type = blank_data["blank_type"]

        steps = _set_step(steps, "blank_selection", "done")
        _save_steps()

        # ── Step 4: operation_drafting ────────────────────────────────────────
        steps = _set_step(steps, "operation_drafting", "running")
        _save_steps()

        # Remove any existing operations (re-draft)
        for existing_op in list(plan.operations):
            db.delete(existing_op)
        db.flush()

        operations = draft_operations_from_surfaces(
            surface_dicts, material, batch_size, plan_uuid, db
        )

        # Link surfaces to operations
        link_surfaces_to_operations(surface_rows, operations, db)

        steps = _set_step(steps, "operation_drafting", "done")
        _save_steps()

        # ── Step 5: equipment_matching ────────────────────────────────────────
        steps = _set_step(steps, "equipment_matching", "running")
        _save_steps()

        for op in operations:
            if op.operation_type in ("blank_preparation", "quality_control"):
                continue
            candidates = select_equipment(op.operation_type, None, None, db, limit=1)
            if candidates:
                op.machine_resource_id = candidates[0].id
        db.flush()

        steps = _set_step(steps, "equipment_matching", "done")
        _save_steps()

        # ── Step 6: cutting_params ────────────────────────────────────────────
        steps = _set_step(steps, "cutting_params", "running")
        _save_steps()

        for op in operations:
            if op.operation_type not in {
                "turning",
                "milling",
                "drilling",
                "grinding",
                "boring",
                "reaming",
                "honing",
                "broaching",
            }:
                continue
            if not op.cutting_parameters:
                # Find first surface for this operation
                nominal_mm = None
                roughness_ra = None
                linked = (
                    db.query(SurfaceMachiningSpec)
                    .filter(SurfaceMachiningSpec.operation_id == op.id)
                    .first()
                )
                if linked:
                    nominal_mm = linked.nominal_mm
                    roughness_ra = linked.roughness_ra

                cp = calculate_cutting_parameters(
                    op.operation_type, material, nominal_mm, roughness_ra
                )
                op.cutting_parameters = cp
                op.to_minutes = cp["to_min"]
        db.flush()

        steps = _set_step(steps, "cutting_params", "done")
        _save_steps()

        # ── Step 7: time_norms ────────────────────────────────────────────────
        steps = _set_step(steps, "time_norms", "running")
        _save_steps()

        for op in operations:
            if op.operation_type in ("blank_preparation", "quality_control"):
                continue
            if op.to_minutes is None:
                continue
            norms = calculate_time_norms(op.operation_type, op.to_minutes, batch_size)
            for field, val in norms.items():
                if hasattr(op, field):
                    setattr(op, field, val)
        db.flush()

        # Update plan total norms
        total = sum(
            (op.tsht_k_minutes or 0.0) for op in operations if op.tsht_k_minutes is not None
        )
        plan.total_norm_minutes = round(total, 2)

        # Hydrate structured TechProcess Studio entities (setups, transitions with allowances,
        # in-stock/orderable tooling links, and baseline planned unit cost)
        _hydrate_studio_entities_sync(plan, operations, surface_rows, blank_data, batch_size, db)

        steps = _set_step(steps, "time_norms", "done")
        _save_steps()

        # ── Step 8: normcontrol ───────────────────────────────────────────────
        normcontrol_result: dict[str, Any] = {}
        if auto_normcontrol:
            steps = _set_step(steps, "normcontrol", "running")
            _save_steps()

            normcontrol_result = run_normcontrol(plan_uuid, db)

            steps = _set_step(steps, "normcontrol", "done")
            _save_steps()
        else:
            steps = _set_step(steps, "normcontrol", "skipped")
            _save_steps()

        # ── Step 9: graph_update ──────────────────────────────────────────────
        steps = _set_step(steps, "graph_update", "running")
        _save_steps()

        _try_update_graph(plan_uuid, drawing_uuid, operations, db)

        steps = _set_step(steps, "graph_update", "done")
        _save_steps()

        # Final commit
        plan.metadata_ = {
            **(plan.metadata_ or {}),
            "tp_pipeline_steps": steps,
            "tp_completed_at": datetime.now(UTC).isoformat(),
        }
        db.commit()

        result = {
            "plan_id": plan_id,
            "drawing_id": drawing_id,
            "surfaces_count": len(surface_rows),
            "operations_count": len(operations),
            "total_norm_minutes": plan.total_norm_minutes,
            "blank_spec": blank_data,
            "normcontrol": normcontrol_result,
            "status": "completed",
        }

        logger.info(
            "tp_generation_completed", **{k: v for k, v in result.items() if k != "blank_spec"}
        )
        return result

    except Exception as exc:
        try:
            steps = _set_step(steps, _current_running_step(steps), "failed", error=str(exc))
            plan.metadata_ = {
                **(plan.metadata_ or {}),
                "tp_pipeline_steps": steps,
                "tp_error": str(exc),
            }
            db.commit()
        except Exception:
            pass
        raise
    finally:
        db.close()


def _hydrate_studio_entities_sync(
    plan: Any,
    operations: list[Any],
    surface_rows: list[Any],
    blank_data: dict[str, Any],
    batch_size: int,
    db: Session,
) -> None:
    """Populate OperationSetup, OperationTransition (with allowances), OperationToolingLink,
    and baseline planned_unit_cost_rub for drawing-generated process plans."""
    from app.db.models import (
        OperationSetup,
        OperationToolingLink,
        OperationTransition,
        ToolingItem,
    )
    from app.domain.allowance_calculator import calculate_operational_dimensions
    from app.domain.tp_cost_estimator import estimate_material_price_rub_kg

    op_tool_categories: dict[str, tuple[str, ...]] = {
        "turning": ("turning_insert", "turning_holder"),
        "milling": ("solid_endmill", "indexable_mill"),
        "drilling": ("drill", "tap"),
        "boring": ("boring_bar",),
        "reaming": ("reamer",),
    }

    for op in operations:
        has_setup = db.query(OperationSetup.id).filter(OperationSetup.operation_id == op.id).first()
        setup_id = None
        if not has_setup:
            setup = OperationSetup(
                process_plan_id=plan.id,
                operation_id=op.id,
                setup_code="А",
                sequence_no=1,
                basing_description=op.setup_description or "Базирование по ГОСТ 21495",
                deprived_dof_scheme="3-2-1",
            )
            db.add(setup)
            db.flush()
            setup_id = setup.id

        has_tr = (
            db.query(OperationTransition.id)
            .filter(OperationTransition.operation_id == op.id)
            .first()
        )
        if not has_tr:
            op_surfaces = [s for s in surface_rows if s.operation_id == op.id]
            tr_no = 1
            if op_surfaces:
                for surf in op_surfaces:
                    dim_text = None
                    allowance_val = None
                    if surf.nominal_mm and surf.nominal_mm > 0:
                        calc = calculate_operational_dimensions(
                            surface_type=surf.surface_type,
                            nominal_mm=float(surf.nominal_mm),
                            tolerance=surf.fit_system,
                            roughness_ra=surf.roughness_ra,
                        )
                        last_stage = calc["stages"][-1] if calc.get("stages") else None
                        if last_stage:
                            dim_text = last_stage.get("dim_text")
                            allowance_val = last_stage.get("allowance_mm")
                    db.add(
                        OperationTransition(
                            process_plan_id=plan.id,
                            operation_id=op.id,
                            setup_id=setup_id,
                            transition_no=tr_no,
                            transition_kind="main",
                            text=f"Обработать поверхность ({surf.surface_type}, {surf.machining_method}, {surf.machining_stage})",
                            surface_spec_id=surf.id,
                            operational_dimension_text=dim_text,
                            allowance_mm=allowance_val,
                            cutting_or_process_modes=op.cutting_parameters,
                            to_minutes=round((op.to_minutes or 2.0) / max(len(op_surfaces), 1), 2),
                        )
                    )
                    tr_no += 1
            else:
                lines = [ln.strip() for ln in (op.transition_text or "").splitlines() if ln.strip()]
                for ln in lines or [f"Выполнить операцию «{op.name}» согласно чертежу."]:
                    db.add(
                        OperationTransition(
                            process_plan_id=plan.id,
                            operation_id=op.id,
                            setup_id=setup_id,
                            transition_no=tr_no,
                            transition_kind="main",
                            text=ln,
                            cutting_or_process_modes=op.cutting_parameters,
                            to_minutes=op.to_minutes,
                        )
                    )
                    tr_no += 1

        # Match tooling (in_stock preferred, fallback to orderable)
        cats = op_tool_categories.get(op.operation_type or "", ())
        if cats:
            has_link = (
                db.query(OperationToolingLink.id)
                .filter(OperationToolingLink.operation_id == op.id)
                .first()
            )
            if not has_link:
                candidates = (
                    db.query(ToolingItem)
                    .filter(ToolingItem.status == "active", ToolingItem.category.in_(cats))
                    .all()
                )
                chosen = next(
                    (
                        c
                        for c in candidates
                        if c.availability_source == "in_stock" and (c.stock_qty_cached or 0) > 0
                    ),
                    candidates[0] if candidates else None,
                )
                if chosen:
                    in_stock = (
                        chosen.availability_source == "in_stock"
                        and (chosen.stock_qty_cached or 0) > 0
                    )
                    db.add(
                        OperationToolingLink(
                            process_plan_id=plan.id,
                            operation_id=op.id,
                            role="cutting",
                            tooling_item_id=chosen.id,
                            display_name=chosen.name,
                            iso_or_gost_code=chosen.iso_code,
                            required_qty_per_batch=1.0,
                            available_qty=float(chosen.stock_qty_cached or 0.0),
                            provision_status="in_stock" if in_stock else "to_order",
                            estimated_cost_rub=chosen.unit_price_rub,
                            supplier_hint=chosen.supplier_name_hint or chosen.brand,
                        )
                    )

    # Baseline planned unit cost estimate
    price_kg, _ = estimate_material_price_rub_kg(plan.material)
    mass_blank = float(blank_data.get("mass_blank_kg") or 0.0)
    mat_cost = mass_blank * price_kg
    hours = float(plan.total_norm_minutes or 0.0) / 60.0
    plan.planned_unit_cost_rub = round(mat_cost + hours * (2200.0 + 700.0 * 1.302), 2)
    db.flush()


def _current_running_step(steps: list[dict]) -> str:
    for s in steps:
        if s.get("status") == "running":
            return s["key"]
    return "unknown"


def _try_update_graph(
    plan_id: uuid.UUID,
    drawing_id: uuid.UUID,
    operations: list,
    db: Session,
) -> None:
    """Attempt to create knowledge graph edges. Non-fatal if graph unavailable."""
    try:
        from app.db.models import KnowledgeEdge, KnowledgeNode

        def _get_or_create_node(
            entity_type: str, entity_id: uuid.UUID, label: str
        ) -> KnowledgeNode:
            node = (
                db.query(KnowledgeNode)
                .filter(
                    KnowledgeNode.entity_type == entity_type,
                    KnowledgeNode.entity_id == entity_id,
                )
                .first()
            )
            if not node:
                node = KnowledgeNode(entity_type=entity_type, entity_id=entity_id, label=label)
                db.add(node)
                db.flush()
            return node

        drawing_node = _get_or_create_node("drawing", drawing_id, f"Drawing {drawing_id}")
        plan_node = _get_or_create_node("process_plan", plan_id, f"ТП {plan_id}")

        edge = KnowledgeEdge(
            source_node_id=drawing_node.id,
            target_node_id=plan_node.id,
            edge_type="derived_tp",
            weight=1.0,
        )
        db.add(edge)

        for op in operations:
            op_node = _get_or_create_node("operation", op.id, op.name)
            op_edge = KnowledgeEdge(
                source_node_id=plan_node.id,
                target_node_id=op_node.id,
                edge_type="contains_operation",
                weight=1.0,
            )
            db.add(op_edge)

        db.flush()

    except Exception as exc:
        logger.warning("tp_graph_update_failed", error=str(exc))
