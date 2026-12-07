"""CAPP / ГОСТ ЕСТД full manufacturing schema: equipment passports, tooling registry,
assembly process planning, setups/transitions/sketches/CNC, BOM allocations, and shop-floor batches.

Revision ID: 20261206_0001
Revises: 20261205_0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect as sa_inspect

from app.db.base import GUID

revision = "20261206_0001"
down_revision = "20261205_0002"
branch_labels = None
depends_on = None


def _add_column_if_missing(
    inspector,
    table_name: str,
    column: sa.Column,
) -> None:
    if table_name not in set(inspector.get_table_names()):
        return
    existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
    if column.name not in existing_cols:
        op.add_column(table_name, column)


def _create_index_if_missing(
    inspector,
    index_name: str,
    table_name: str,
    columns: list[str],
    *,
    unique: bool = False,
) -> None:
    if table_name not in set(inspector.get_table_names()):
        return
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    tables = set(inspector.get_table_names())

    # ── 1. Extend manufacturing_resources ─────────────────────────────────────
    if "manufacturing_resources" in tables:
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("shop_code", sa.String(50), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("section_code", sa.String(50), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("workplace_code", sa.String(50), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("inventory_number", sa.String(100), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("machine_passport", sa.JSON(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("fixture_passport", sa.JSON(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("metrology_passport", sa.JSON(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("hourly_rate_rub", sa.Float(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("tariff_grade_default", sa.Integer(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_resources",
            sa.Column("next_maintenance_at", sa.DateTime(timezone=True), nullable=True),
        )
        inspector = sa_inspect(bind)
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_resources_shop_code",
            "manufacturing_resources",
            ["shop_code"],
        )
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_resources_inventory_number",
            "manufacturing_resources",
            ["inventory_number"],
        )

    # ── 2. Extend manufacturing_process_plans ─────────────────────────────────
    if "manufacturing_process_plans" in tables:
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("plan_scope", sa.String(40), nullable=False, server_default="part"),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column(
                "parent_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id"),
                nullable=True,
            ),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column(
                "engineering_assembly_id",
                GUID(),
                sa.ForeignKey("engineering_assemblies.id"),
                nullable=True,
            ),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("estd_litera", sa.String(10), nullable=False, server_default="П"),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("change_notice_number", sa.String(80), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column(
                "supersedes_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id"),
                nullable=True,
            ),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("batch_size_default", sa.Integer(), nullable=False, server_default="10"),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("annual_program_qty", sa.Integer(), nullable=False, server_default="100"),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("planned_unit_cost_rub", sa.Float(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("cost_summary", sa.JSON(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_process_plans",
            sa.Column("signoffs", sa.JSON(), nullable=True),
        )
        inspector = sa_inspect(bind)
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_process_plans_plan_scope",
            "manufacturing_process_plans",
            ["plan_scope"],
        )
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_process_plans_parent_plan_id",
            "manufacturing_process_plans",
            ["parent_plan_id"],
        )
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_process_plans_engineering_assembly_id",
            "manufacturing_process_plans",
            ["engineering_assembly_id"],
        )

    # ── 3. Extend manufacturing_operations ────────────────────────────────────
    if "manufacturing_operations" in tables:
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("profession_code", sa.String(30), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("profession_name", sa.String(150), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("worker_grade", sa.Integer(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("workers_count", sa.Integer(), nullable=False, server_default="1"),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("work_conditions_code", sa.String(20), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("section_code", sa.String(50), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("kim_factor", sa.Float(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("is_subcontracted", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("subcontractor_party_id", GUID(), sa.ForeignKey("parties.id"), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("subcontractor_name", sa.String(250), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("subcontract_cost_rub", sa.Float(), nullable=True),
        )
        _add_column_if_missing(
            inspector,
            "manufacturing_operations",
            sa.Column("subcontract_lead_days", sa.Integer(), nullable=True),
        )
        inspector = sa_inspect(bind)
        _create_index_if_missing(
            inspector,
            "ix_manufacturing_operations_is_subcontracted",
            "manufacturing_operations",
            ["is_subcontracted"],
        )

    # ── 4. Shop tariff rates ──────────────────────────────────────────────────
    if "shop_tariff_rates" not in tables:
        op.create_table(
            "shop_tariff_rates",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("shop_code", sa.String(50), nullable=False, index=True),
            sa.Column("shop_name", sa.String(200), nullable=False),
            sa.Column("profession_code", sa.String(30), nullable=True),
            sa.Column("profession_name", sa.String(200), nullable=False),
            sa.Column("worker_grade", sa.Integer(), nullable=False, server_default="4"),
            sa.Column("hourly_wage_rub", sa.Float(), nullable=False, server_default="650.0"),
            sa.Column("overhead_multiplier", sa.Float(), nullable=False, server_default="1.65"),
            sa.Column("social_tax_multiplier", sa.Float(), nullable=False, server_default="1.302"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    # ── 5. Unified Tooling Registry ───────────────────────────────────────────
    if "tooling_items" not in tables:
        op.create_table(
            "tooling_items",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("category", sa.String(60), nullable=False, index=True),
            sa.Column("iso_code", sa.String(120), nullable=True, index=True),
            sa.Column("name", sa.String(500), nullable=False, index=True),
            sa.Column("brand", sa.String(150), nullable=True),
            sa.Column("manufacturer_part_no", sa.String(150), nullable=True, index=True),
            sa.Column("gost_standard", sa.String(120), nullable=True),
            sa.Column("iso_material_groups", sa.JSON(), nullable=True),
            sa.Column("geometry_spec", sa.JSON(), nullable=True),
            sa.Column(
                "availability_source",
                sa.String(40),
                nullable=False,
                server_default="in_stock",
                index=True,
            ),
            sa.Column(
                "inventory_item_id",
                GUID(),
                sa.ForeignKey("inventory_items.id"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "catalog_entry_id",
                GUID(),
                sa.ForeignKey("tool_catalog_entries.id"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "preferred_supplier_id",
                GUID(),
                sa.ForeignKey("parties.id"),
                nullable=True,
                index=True,
            ),
            sa.Column("supplier_name_hint", sa.String(250), nullable=True),
            sa.Column("source_url", sa.String(1000), nullable=True),
            sa.Column("stock_qty_cached", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("storage_cell", sa.String(100), nullable=True),
            sa.Column("unit_price_rub", sa.Float(), nullable=True),
            sa.Column("lead_time_days", sa.Integer(), nullable=True),
            sa.Column("tool_life_minutes", sa.Float(), nullable=False, server_default="30.0"),
            sa.Column("cutting_edges_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("regrind_allowed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("analog_group_code", sa.String(120), nullable=True, index=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="active", index=True),
            sa.Column("created_by", sa.String(100), nullable=False, server_default="system"),
            sa.Column("metadata", sa.JSON(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "tool_assemblies" not in tables:
        op.create_table(
            "tool_assemblies",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("code", sa.String(100), nullable=True, index=True),
            sa.Column("name", sa.String(500), nullable=False, index=True),
            sa.Column("machine_interface", sa.String(60), nullable=True, index=True),
            sa.Column("gage_length_mm", sa.Float(), nullable=True),
            sa.Column("overhang_mm", sa.Float(), nullable=True),
            sa.Column("cutting_diameter_mm", sa.Float(), nullable=True),
            sa.Column("l_d_ratio", sa.Float(), nullable=True),
            sa.Column("max_safe_rpm", sa.Integer(), nullable=True),
            sa.Column("coolant_through", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("components", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("compatible_operation_types", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="active", index=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_by", sa.String(100), nullable=False, server_default="system"),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    # ── 6. Operation Setups, Transitions, Tooling, BOM Allocations, Aux, Sketches, CNC ──
    if "operation_setups" not in tables:
        op.create_table(
            "operation_setups",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column("setup_code", sa.String(20), nullable=False, server_default="А"),
            sa.Column("sequence_no", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("basing_description", sa.Text(), nullable=True),
            sa.Column("deprived_dof_scheme", sa.String(50), nullable=True),
            sa.Column(
                "fixture_resource_id",
                GUID(),
                sa.ForeignKey("manufacturing_resources.id"),
                nullable=True,
                index=True,
            ),
            sa.Column("fixture_name_override", sa.String(300), nullable=True),
            sa.Column("clamping_force_note", sa.String(200), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_transitions" not in tables:
        op.create_table(
            "operation_transitions",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "setup_id",
                GUID(),
                sa.ForeignKey("operation_setups.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("transition_no", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("transition_kind", sa.String(30), nullable=False, server_default="main"),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column(
                "surface_spec_id",
                GUID(),
                sa.ForeignKey("surface_machining_specs.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("operational_dimension_text", sa.String(200), nullable=True),
            sa.Column("allowance_mm", sa.Float(), nullable=True),
            sa.Column(
                "tooling_item_id",
                GUID(),
                sa.ForeignKey("tooling_items.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "tool_assembly_id",
                GUID(),
                sa.ForeignKey("tool_assemblies.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "measuring_resource_id",
                GUID(),
                sa.ForeignKey("manufacturing_resources.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("cutting_or_process_modes", sa.JSON(), nullable=True),
            sa.Column("to_minutes", sa.Float(), nullable=True),
            sa.Column("tv_minutes", sa.Float(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_tooling_links" not in tables:
        op.create_table(
            "operation_tooling_links",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "transition_id",
                GUID(),
                sa.ForeignKey("operation_transitions.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("role", sa.String(40), nullable=False, server_default="cutting", index=True),
            sa.Column(
                "tooling_item_id",
                GUID(),
                sa.ForeignKey("tooling_items.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "tool_assembly_id",
                GUID(),
                sa.ForeignKey("tool_assemblies.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "resource_id",
                GUID(),
                sa.ForeignKey("manufacturing_resources.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("display_name", sa.String(500), nullable=False),
            sa.Column("iso_or_gost_code", sa.String(150), nullable=True),
            sa.Column("required_qty_per_batch", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("available_qty", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column(
                "provision_status",
                sa.String(30),
                nullable=False,
                server_default="in_stock",
                index=True,
            ),
            sa.Column("estimated_cost_rub", sa.Float(), nullable=True),
            sa.Column("supplier_hint", sa.String(250), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_bom_allocations" not in tables:
        op.create_table(
            "operation_bom_allocations",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "transition_id",
                GUID(),
                sa.ForeignKey("operation_transitions.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "bom_line_id",
                GUID(),
                sa.ForeignKey("bom_lines.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("position_label", sa.String(50), nullable=True),
            sa.Column("component_designation", sa.String(200), nullable=True),
            sa.Column("component_name", sa.String(500), nullable=False),
            sa.Column("quantity_allocated", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("unit", sa.String(40), nullable=False, server_default="шт."),
            sa.Column("fastening_torque_nm", sa.Float(), nullable=True),
            sa.Column("thread_locker_spec", sa.String(200), nullable=True),
            sa.Column(
                "child_process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_auxiliary_materials" not in tables:
        op.create_table(
            "operation_auxiliary_materials",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column("name", sa.String(300), nullable=False),
            sa.Column("gost_or_brand", sa.String(200), nullable=True),
            sa.Column("category", sa.String(50), nullable=False, server_default="other"),
            sa.Column("norm_qty_per_unit", sa.Float(), nullable=False, server_default="0.1"),
            sa.Column("unit", sa.String(40), nullable=False, server_default="кг"),
            sa.Column("unit_price_rub", sa.Float(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_sketches" not in tables:
        op.create_table(
            "operation_sketches",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "setup_id",
                GUID(),
                sa.ForeignKey("operation_setups.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("title", sa.String(300), nullable=False, server_default="Эскиз операции"),
            sa.Column(
                "source_drawing_id",
                GUID(),
                sa.ForeignKey("drawings.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "background_document_id",
                GUID(),
                sa.ForeignKey("documents.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("annotations_json", sa.JSON(), nullable=True),
            sa.Column("rendered_svg", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "operation_cnc_programs" not in tables:
        op.create_table(
            "operation_cnc_programs",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "setup_id",
                GUID(),
                sa.ForeignKey("operation_setups.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("program_number", sa.String(80), nullable=False),
            sa.Column("cnc_controller", sa.String(100), nullable=True),
            sa.Column("postprocessor_name", sa.String(120), nullable=True),
            sa.Column(
                "document_id",
                GUID(),
                sa.ForeignKey("documents.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("gcode_preview", sa.Text(), nullable=True),
            sa.Column("cycle_time_minutes", sa.Float(), nullable=True),
            sa.Column("tool_offset_table", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    # ── 7. Shop-floor Route Batches (МСЛ с QR) ───────────────────────────────
    if "production_route_batches" not in tables:
        op.create_table(
            "production_route_batches",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column("batch_number", sa.String(80), nullable=False, unique=True, index=True),
            sa.Column("qr_token", sa.String(64), nullable=False, unique=True, index=True),
            sa.Column("order_code", sa.String(120), nullable=True),
            sa.Column("batch_qty", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("good_qty_current", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("scrap_qty_total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_operation_seq", sa.Integer(), nullable=True),
            sa.Column(
                "status", sa.String(30), nullable=False, server_default="released", index=True
            ),
            sa.Column("released_by", sa.String(100), nullable=False, server_default="user"),
            sa.Column(
                "released_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    if "production_batch_step_logs" not in tables:
        op.create_table(
            "production_batch_step_logs",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column(
                "process_plan_id",
                GUID(),
                sa.ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "batch_id",
                GUID(),
                sa.ForeignKey("production_route_batches.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "operation_id",
                GUID(),
                sa.ForeignKey("manufacturing_operations.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column("sequence_no", sa.Integer(), nullable=False),
            sa.Column("operation_name", sa.String(500), nullable=False),
            sa.Column(
                "status", sa.String(30), nullable=False, server_default="pending", index=True
            ),
            sa.Column("good_qty", sa.Integer(), nullable=True),
            sa.Column("scrap_qty", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("operator_name", sa.String(150), nullable=True),
            sa.Column("machine_used", sa.String(250), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("defect_reason", sa.Text(), nullable=True),
            sa.Column("qc_inspector", sa.String(150), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    tables = set(inspector.get_table_names())

    for tbl in (
        "production_batch_step_logs",
        "production_route_batches",
        "operation_cnc_programs",
        "operation_sketches",
        "operation_auxiliary_materials",
        "operation_bom_allocations",
        "operation_tooling_links",
        "operation_transitions",
        "operation_setups",
        "tool_assemblies",
        "tooling_items",
        "shop_tariff_rates",
    ):
        if tbl in tables:
            op.drop_table(tbl)
