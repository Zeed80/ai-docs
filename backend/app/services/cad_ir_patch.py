"""Shared deterministic `CadIR` patch operation engine (P8.2).

Used by both HTTP ``PATCH /api/image-gen/{id}/ir`` (`image_generation.py`) and
the 2D digitization agent (`cad_agent/ir_2d_tools.py`) so both paths execute
identical validation, entity mutations, and associative-dimension syncing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from app.ai.cad_ir.assurance import sanitize_incoming, set_assurance
from app.ai.cad_ir.dim_render import sync_associative_dimensions
from app.ai.cad_ir.schema import CadIR, CadParameter, Entity, GeometricConstraint


@dataclass
class IrPatchApplyError(Exception):
    """Typed error raised when an IR patch op fails validation or preconditions."""

    status_code: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _op_get(op: Any, field: str, default: Any = None) -> Any:
    if isinstance(op, dict):
        return op.get(field, default)
    return getattr(op, field, default)


def apply_ir_patch_ops(
    ir: CadIR,
    ops: Sequence[Any],
    *,
    actor: Literal["human", "agent"] = "human",
    preserve_add_id: bool = False,
) -> CadIR:
    """Apply a batch of IR patch operations atomically to ``ir`` in place.

    Works on a deep copy first; if any op raises ``IrPatchApplyError``, the
    caller's ``ir`` remains untouched. On success, copies updated fields back
    onto ``ir`` and syncs associative ``DimensionEntity.refs`` endpoints.
    """
    working = ir.model_copy(deep=True)
    entity_adapter = TypeAdapter(Entity)
    by_id = {e.id: i for i, e in enumerate(working.entities)}

    origin_value: Literal["human", "vlm"] = "human" if actor == "human" else "vlm"
    assurance_level = "human_approved" if actor == "human" else "machine_verified"
    default_conf = 1.0 if actor == "human" else 0.9

    def _index_of(entity_id: str | None) -> int:
        if not entity_id or entity_id not in by_id:
            raise IrPatchApplyError(
                404, "entity_not_found", f"Элемент {entity_id!r} не найден в IR"
            )
        return by_id[entity_id]

    def _require(op_name: str, value: object, field: str) -> None:
        if value is None:
            raise IrPatchApplyError(400, "missing_field", f"Для {op_name} нужно поле {field!r}")

    for op in ops:
        op_name = str(_op_get(op, "op") or "")
        entity_id = _op_get(op, "entity_id")
        entity_id_2 = _op_get(op, "entity_id_2")
        entity_dict = _op_get(op, "entity")
        region_id = _op_get(op, "region_id")
        scale = _op_get(op, "scale")
        sheet_format = _op_get(op, "sheet_format")
        dx = _op_get(op, "dx")
        dy = _op_get(op, "dy")
        mirror_p1 = _op_get(op, "mirror_p1")
        mirror_p2 = _op_get(op, "mirror_p2")
        value = _op_get(op, "value")
        click_x = _op_get(op, "click_x")
        click_y = _op_get(op, "click_y")
        count = _op_get(op, "count")
        constraints_raw = _op_get(op, "constraints")
        parameters_raw = _op_get(op, "parameters")
        configurations_raw = _op_get(op, "configurations")
        config_name = _op_get(op, "config_name")
        block_name = _op_get(op, "block_name")
        entity_ids = _op_get(op, "entity_ids")
        title_block = _op_get(op, "title_block")

        if op_name == "resolve_region":
            _require(op_name, region_id, "region_id")
            region = next(
                (item for item in working.unresolved_regions if item.id == region_id),
                None,
            )
            if region is None:
                raise IrPatchApplyError(
                    404,
                    "entity_not_found",
                    f"Нераспознанная область {region_id!r} не найдена",
                )
            region.resolved = True
        elif op_name == "confirm":
            idx = _index_of(entity_id)
            entity = working.entities[idx]
            entity.confidence = default_conf
            entity.origin = origin_value
            set_assurance(entity, assurance_level, actor)
            for item in working.review:
                if item.entity_id == entity.id:
                    item.resolved = True
        elif op_name == "delete":
            idx = _index_of(entity_id)
            removed = working.entities.pop(idx)
            working.review = [r for r in working.review if r.entity_id != removed.id]
            by_id = {e.id: i for i, e in enumerate(working.entities)}
        elif op_name == "update":
            idx = _index_of(entity_id)
            _require(op_name, entity_dict, "entity")
            payload = sanitize_incoming(
                {
                    **entity_dict,
                    "id": entity_id,
                    "origin": origin_value,
                    "confidence": default_conf,
                },
                actor=actor,
            )
            try:
                working.entities[idx] = entity_adapter.validate_python(payload)
            except ValidationError as exc:
                raise IrPatchApplyError(
                    422,
                    "invalid_entity",
                    f"Некорректный элемент: {exc.errors()[:3]}",
                ) from exc
            for item in working.review:
                if item.entity_id == entity_id:
                    item.resolved = True
        elif op_name == "add":
            _require(op_name, entity_dict, "entity")
            payload = sanitize_incoming(
                {**entity_dict, "origin": origin_value, "confidence": default_conf},
                actor=actor,
            )
            if not preserve_add_id or not payload.get("id") or payload.get("id") in by_id:
                payload.pop("id", None)
            try:
                entity = entity_adapter.validate_python(payload)
            except ValidationError as exc:
                raise IrPatchApplyError(
                    422,
                    "invalid_entity",
                    f"Некорректный элемент: {exc.errors()[:3]}",
                ) from exc
            working.entities.append(entity)
            by_id[entity.id] = len(working.entities) - 1
        elif op_name == "set_scale":
            if not scale:
                raise IrPatchApplyError(400, "missing_field", "Для set_scale нужен scale (мм/px)")
            working.scale = float(scale)
            working.scale_source = "manual"
        elif op_name == "set_sheet_format":
            from app.tasks.cad_trace import _GOST_SHEETS, _frame_dimensions_mm

            fmt = sheet_format
            if fmt not in _GOST_SHEETS:
                raise IrPatchApplyError(
                    400,
                    "missing_field",
                    f"Неизвестный формат листа: {fmt}. Допустимо: {', '.join(_GOST_SHEETS)}",
                )
            short_mm, long_mm = _GOST_SHEETS[fmt]
            frame_px = working.sheet.frame_px
            landscape = working.source.image_width >= working.source.image_height
            if frame_px:
                expected_w, expected_h = _frame_dimensions_mm(fmt, landscape=landscape)
                working.scale = (
                    expected_w / max(frame_px[2], 1.0) + expected_h / max(frame_px[3], 1.0)
                ) / 2
            else:
                paper_w, paper_h = (long_mm, short_mm) if landscape else (short_mm, long_mm)
                working.scale = (
                    paper_w / working.source.image_width + paper_h / working.source.image_height
                ) / 2
            working.scale_source = "sheet_format"
            working.sheet.format = fmt
            working.sheet.width_mm, working.sheet.height_mm = (
                (long_mm, short_mm)
                if working.source.image_width >= working.source.image_height
                else (short_mm, long_mm)
            )
        elif op_name == "move":
            from app.ai.cad_ir.transform import translate_entity

            idx = _index_of(entity_id)
            _require(op_name, dx, "dx")
            _require(op_name, dy, "dy")
            working.entities[idx] = translate_entity(working.entities[idx], dx, dy)
        elif op_name == "copy":
            from app.ai.cad_ir.transform import duplicate_entity

            idx = _index_of(entity_id)
            new_entity = duplicate_entity(working.entities[idx], dx or 0.0, dy or 0.0)
            working.entities.append(new_entity)
            by_id[new_entity.id] = len(working.entities) - 1
        elif op_name == "mirror":
            from app.ai.cad_ir.schema import Point
            from app.ai.cad_ir.transform import mirror_entity

            idx = _index_of(entity_id)
            _require(op_name, mirror_p1, "mirror_p1")
            _require(op_name, mirror_p2, "mirror_p2")
            p1 = Point(**mirror_p1)
            p2 = Point(**mirror_p2)
            working.entities[idx] = mirror_entity(working.entities[idx], p1, p2)
        elif op_name in ("fillet", "chamfer"):
            from app.ai.cad_ir.schema import Segment
            from app.ai.cad_ir.transform import FilletChamferError, chamfer, fillet

            idx1 = _index_of(entity_id)
            idx2 = _index_of(entity_id_2)
            seg1, seg2 = working.entities[idx1], working.entities[idx2]
            if not isinstance(seg1, Segment) or not isinstance(seg2, Segment):
                raise IrPatchApplyError(
                    400, "not_a_segment", f"{op_name} работает только с двумя отрезками"
                )
            if not value or value <= 0:
                param = "радиус" if op_name == "fillet" else "дистанция"
                raise IrPatchApplyError(
                    400, "missing_field", f"Для {op_name} нужен положительный {param} (value)"
                )
            try:
                new1, new2, extra = (fillet if op_name == "fillet" else chamfer)(seg1, seg2, value)
            except FilletChamferError as exc:
                raise IrPatchApplyError(422, "fillet_chamfer_geometry_invalid", str(exc)) from exc
            working.entities[idx1] = new1
            working.entities[idx2] = new2
            working.entities.append(extra)
            by_id[extra.id] = len(working.entities) - 1
        elif op_name == "hatch_click":
            from app.ai.cad_ir.hatch_click import hatch_region_at_point

            _require(op_name, click_x, "click_x")
            _require(op_name, click_y, "click_y")
            region = hatch_region_at_point(working, click_x, click_y)
            if region is None:
                raise IrPatchApplyError(
                    422, "no_enclosed_region", "В точке клика нет замкнутой области"
                )
            working.entities.append(region)
            by_id[region.id] = len(working.entities) - 1
        elif op_name in ("trim", "extend"):
            from app.ai.cad_ir.schema import Point, Segment
            from app.ai.cad_ir.transform import SketchOpError, extend_segment, trim_segment

            idx1 = _index_of(entity_id)
            idx2 = _index_of(entity_id_2)
            _require(op_name, click_x, "click_x")
            _require(op_name, click_y, "click_y")
            target, other = working.entities[idx1], working.entities[idx2]
            if not isinstance(target, Segment) or not isinstance(other, Segment):
                raise IrPatchApplyError(
                    400, "not_a_segment", f"{op_name} работает только с отрезками"
                )
            ref = Point(x=click_x, y=click_y)
            try:
                fn = trim_segment if op_name == "trim" else extend_segment
                working.entities[idx1] = fn(target, other, ref)
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
        elif op_name == "offset":
            from app.ai.cad_ir.schema import Point
            from app.ai.cad_ir.transform import SketchOpError, offset_entity

            idx = _index_of(entity_id)
            _require(op_name, value, "value")
            _require(op_name, click_x, "click_x")
            _require(op_name, click_y, "click_y")
            try:
                new_entity = offset_entity(
                    working.entities[idx], value, Point(x=click_x, y=click_y)
                )
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
            working.entities.append(new_entity)
            by_id[new_entity.id] = len(working.entities) - 1
        elif op_name in ("pattern_linear", "pattern_polar"):
            from app.ai.cad_ir.schema import Point
            from app.ai.cad_ir.transform import SketchOpError, pattern_linear, pattern_polar

            idx = _index_of(entity_id)
            _require(op_name, count, "count")
            try:
                if op_name == "pattern_linear":
                    _require(op_name, dx, "dx")
                    _require(op_name, dy, "dy")
                    copies = pattern_linear(working.entities[idx], count, dx, dy)
                else:
                    _require(op_name, click_x, "click_x")
                    _require(op_name, click_y, "click_y")
                    _require(op_name, value, "value")
                    copies = pattern_polar(
                        working.entities[idx], count, Point(x=click_x, y=click_y), value
                    )
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
            for copy_entity in copies:
                working.entities.append(copy_entity)
                by_id[copy_entity.id] = len(working.entities) - 1
        elif op_name == "split":
            from app.ai.cad_ir.schema import Point, Segment
            from app.ai.cad_ir.transform import SketchOpError, split_segment

            idx = _index_of(entity_id)
            _require(op_name, click_x, "click_x")
            _require(op_name, click_y, "click_y")
            target = working.entities[idx]
            if not isinstance(target, Segment):
                raise IrPatchApplyError(400, "not_a_segment", "split работает только с отрезком")
            try:
                part_a, part_b = split_segment(target, Point(x=click_x, y=click_y))
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
            working.entities[idx] = part_a
            working.entities.append(part_b)
            by_id = {e.id: i for i, e in enumerate(working.entities)}
        elif op_name == "join":
            from app.ai.cad_ir.schema import Segment
            from app.ai.cad_ir.transform import SketchOpError, join_segments

            idx1 = _index_of(entity_id)
            idx2 = _index_of(entity_id_2)
            seg1, seg2 = working.entities[idx1], working.entities[idx2]
            if not isinstance(seg1, Segment) or not isinstance(seg2, Segment):
                raise IrPatchApplyError(
                    400, "not_a_segment", "join работает только с двумя отрезками"
                )
            try:
                joined = join_segments(seg1, seg2)
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
            working.entities[idx1] = joined
            working.entities.pop(idx2)
            working.review = [r for r in working.review if r.entity_id != seg2.id]
            by_id = {e.id: i for i, e in enumerate(working.entities)}
        elif op_name == "set_construction":
            idx = _index_of(entity_id)
            entity = working.entities[idx]
            entity.construction = not entity.construction
            entity.origin = origin_value
        elif op_name == "set_constraints":
            _require(op_name, constraints_raw, "constraints")
            try:
                working.constraints = TypeAdapter(list[GeometricConstraint]).validate_python(
                    constraints_raw
                )
            except ValidationError as exc:
                raise IrPatchApplyError(
                    422, "invalid_constraint", f"Некорректные ограничения: {exc.errors()[:3]}"
                ) from exc
        elif op_name == "set_parameters":
            _require(op_name, parameters_raw, "parameters")
            try:
                parameters = TypeAdapter(list[CadParameter]).validate_python(parameters_raw)
            except ValidationError as exc:
                raise IrPatchApplyError(
                    422, "invalid_constraint", f"Некорректные параметры: {exc.errors()[:3]}"
                ) from exc
            if len({parameter.name for parameter in parameters}) != len(parameters):
                raise IrPatchApplyError(
                    422, "invalid_constraint", "Имена параметров должны быть уникальны"
                )
            from app.ai.cad_ir.param_expr import ParamExprError, apply_parameter_expressions

            try:
                parameters = apply_parameter_expressions(parameters)
            except ParamExprError as exc:
                raise IrPatchApplyError(422, "invalid_constraint", str(exc)) from exc
            working.parameters = parameters
        elif op_name == "set_configurations":
            from app.ai.cad_ir.schema import SketchConfiguration

            _require(op_name, configurations_raw, "configurations")
            try:
                configs = TypeAdapter(list[SketchConfiguration]).validate_python(configurations_raw)
            except ValidationError as exc:
                raise IrPatchApplyError(
                    422, "invalid_constraint", f"Некорректные конфигурации: {exc.errors()[:3]}"
                ) from exc
            if len({c.name for c in configs}) != len(configs):
                raise IrPatchApplyError(
                    422, "invalid_constraint", "Имена конфигураций должны быть уникальны"
                )
            working.configurations = configs
        elif op_name == "apply_configuration":
            from app.ai.cad_ir.param_expr import ParamExprError, apply_parameter_expressions

            _require(op_name, config_name, "config_name")
            config = next((c for c in working.configurations if c.name == config_name), None)
            if config is None:
                raise IrPatchApplyError(
                    404, "entity_not_found", f"Конфигурация {config_name!r} не найдена"
                )
            for parameter in working.parameters:
                if parameter.name in config.values and not parameter.expression:
                    parameter.value = config.values[parameter.name]
            try:
                working.parameters = apply_parameter_expressions(working.parameters)
            except ParamExprError as exc:
                raise IrPatchApplyError(422, "invalid_constraint", str(exc)) from exc
        elif op_name == "define_block":
            from app.ai.cad_ir.blocks import define_block
            from app.ai.cad_ir.transform import SketchOpError

            _require(op_name, block_name, "block_name")
            _require(op_name, entity_ids, "entity_ids")
            try:
                define_block(working, block_name, entity_ids)
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
        elif op_name == "insert_block":
            from app.ai.cad_ir.blocks import insert_block
            from app.ai.cad_ir.transform import SketchOpError

            _require(op_name, block_name, "block_name")
            _require(op_name, click_x, "click_x")
            _require(op_name, click_y, "click_y")
            try:
                insert_block(working, block_name, click_x, click_y, value or 0.0)
            except SketchOpError as exc:
                raise IrPatchApplyError(422, "sketch_op_invalid", str(exc)) from exc
            by_id = {e.id: i for i, e in enumerate(working.entities)}
        elif op_name == "delete_block":
            _require(op_name, block_name, "block_name")
            before = len(working.blocks)
            working.blocks = [b for b in working.blocks if b.name != block_name]
            if len(working.blocks) == before:
                raise IrPatchApplyError(404, "entity_not_found", f"Блок {block_name!r} не найден")
        elif op_name == "set_title_block":
            from app.ai.cad_ir.title_block import apply_title_block

            _require(op_name, title_block, "title_block")
            apply_title_block(working, title_block)
            by_id = {e.id: i for i, e in enumerate(working.entities)}
        else:
            raise IrPatchApplyError(400, "missing_field", f"Неизвестная операция IR: {op_name!r}")

    sync_associative_dimensions(working)

    # Commit atomic mutation onto caller's ir
    ir.entities = working.entities
    ir.review = working.review
    ir.unresolved_regions = working.unresolved_regions
    ir.scale = working.scale
    ir.scale_source = working.scale_source
    ir.sheet = working.sheet
    ir.constraints = working.constraints
    ir.parameters = working.parameters
    ir.configurations = working.configurations
    ir.blocks = working.blocks
    return ir
