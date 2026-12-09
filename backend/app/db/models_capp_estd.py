"""CAPP/ESTD tooling, operation setups, transitions, and shop-floor route batch ORM models (ARCH-02)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import GUID, Base, TimestampMixin, UUIDPrimaryKey


class ShopTariffRate(UUIDPrimaryKey, TimestampMixin, Base):
    """Shop-level labor tariff rates by ETKS profession and grade."""

    __tablename__ = "shop_tariff_rates"

    shop_code: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    shop_name: Mapped[str] = mapped_column(String(200), nullable=False)
    profession_code: Mapped[str | None] = mapped_column(String(30))
    profession_name: Mapped[str] = mapped_column(String(200), nullable=False)
    worker_grade: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    hourly_wage_rub: Mapped[float] = mapped_column(Float, default=650.0, nullable=False)
    overhead_multiplier: Mapped[float] = mapped_column(Float, default=1.65, nullable=False)
    social_tax_multiplier: Mapped[float] = mapped_column(Float, default=1.302, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ToolingItem(UUIDPrimaryKey, TimestampMixin, Base):
    """Unified cutting/auxiliary/assembly tooling item (in-stock or orderable from catalog/web)."""

    __tablename__ = "tooling_items"

    category: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    iso_code: Mapped[str | None] = mapped_column(String(120), index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    brand: Mapped[str | None] = mapped_column(String(150))
    manufacturer_part_no: Mapped[str | None] = mapped_column(String(150), index=True)
    gost_standard: Mapped[str | None] = mapped_column(String(120))
    iso_material_groups: Mapped[list | None] = mapped_column(JSON)
    geometry_spec: Mapped[dict | None] = mapped_column(JSON)
    availability_source: Mapped[str] = mapped_column(
        String(40), default="in_stock", nullable=False, index=True
    )
    # in_stock | catalog_orderable | web_sourced | custom_manufacture
    inventory_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("inventory_items.id"), nullable=True, index=True
    )
    catalog_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tool_catalog_entries.id"), nullable=True, index=True
    )
    preferred_supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("parties.id"), nullable=True, index=True
    )
    supplier_name_hint: Mapped[str | None] = mapped_column(String(250))
    source_url: Mapped[str | None] = mapped_column(String(1000))
    stock_qty_cached: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    storage_cell: Mapped[str | None] = mapped_column(String(100))
    unit_price_rub: Mapped[float | None] = mapped_column(Float)
    lead_time_days: Mapped[int | None] = mapped_column(Integer)
    tool_life_minutes: Mapped[float] = mapped_column(Float, default=30.0, nullable=False)
    cutting_edges_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    regrind_allowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    analog_group_code: Mapped[str | None] = mapped_column(String(120), index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False, index=True)
    created_by: Mapped[str] = mapped_column(String(100), default="system", nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class ToolAssembly(UUIDPrimaryKey, TimestampMixin, Base):
    """Tooling assembly (holder + collet/extension + cutter/insert) with L/D and taper checks."""

    __tablename__ = "tool_assemblies"

    code: Mapped[str | None] = mapped_column(String(100), index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    machine_interface: Mapped[str | None] = mapped_column(String(60), index=True)
    gage_length_mm: Mapped[float | None] = mapped_column(Float)
    overhang_mm: Mapped[float | None] = mapped_column(Float)
    cutting_diameter_mm: Mapped[float | None] = mapped_column(Float)
    l_d_ratio: Mapped[float | None] = mapped_column(Float)
    max_safe_rpm: Mapped[int | None] = mapped_column(Integer)
    coolant_through: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    components: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    compatible_operation_types: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False, index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(100), default="system", nullable=False)


class OperationSetup(UUIDPrimaryKey, TimestampMixin, Base):
    """Workpiece setup (Установ А/Б/В) with ГОСТ 21495 basing scheme."""

    __tablename__ = "operation_setups"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    setup_code: Mapped[str] = mapped_column(String(20), default="А", nullable=False)
    sequence_no: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    basing_description: Mapped[str | None] = mapped_column(Text)
    deprived_dof_scheme: Mapped[str | None] = mapped_column(String(50))
    fixture_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    fixture_name_override: Mapped[str | None] = mapped_column(String(300))
    clamping_force_note: Mapped[str | None] = mapped_column(String(200))


class OperationTransition(UUIDPrimaryKey, TimestampMixin, Base):
    """Structured technological or auxiliary transition (Переход) per ГОСТ 3.1702 / 3.1707."""

    __tablename__ = "operation_transitions"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    setup_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("operation_setups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    transition_no: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    transition_kind: Mapped[str] = mapped_column(String(30), default="main", nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    surface_spec_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("surface_machining_specs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    operational_dimension_text: Mapped[str | None] = mapped_column(String(200))
    allowance_mm: Mapped[float | None] = mapped_column(Float)
    tooling_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tooling_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    tool_assembly_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tool_assemblies.id", ondelete="SET NULL"), nullable=True, index=True
    )
    measuring_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_resources.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    cutting_or_process_modes: Mapped[dict | None] = mapped_column(JSON)
    to_minutes: Mapped[float | None] = mapped_column(Float)
    tv_minutes: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)


class OperationToolingLink(UUIDPrimaryKey, TimestampMixin, Base):
    """Tooling, fixture, or measuring gauge assigned to an operation with stock/order provision status."""

    __tablename__ = "operation_tooling_links"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    transition_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("operation_transitions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(40), default="cutting", nullable=False, index=True)
    tooling_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tooling_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    tool_assembly_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tool_assemblies.id", ondelete="SET NULL"), nullable=True, index=True
    )
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_resources.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    display_name: Mapped[str] = mapped_column(String(500), nullable=False)
    iso_or_gost_code: Mapped[str | None] = mapped_column(String(150))
    required_qty_per_batch: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    available_qty: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    provision_status: Mapped[str] = mapped_column(
        String(30), default="in_stock", nullable=False, index=True
    )
    estimated_cost_rub: Mapped[float | None] = mapped_column(Float)
    supplier_hint: Mapped[str | None] = mapped_column(String(250))


class OperationBomAllocation(UUIDPrimaryKey, TimestampMixin, Base):
    """Allocation of BOM components/fasteners to assembly process operations."""

    __tablename__ = "operation_bom_allocations"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    transition_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("operation_transitions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    bom_line_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("bom_lines.id", ondelete="SET NULL"), nullable=True, index=True
    )
    position_label: Mapped[str | None] = mapped_column(String(50))
    component_designation: Mapped[str | None] = mapped_column(String(200))
    component_name: Mapped[str] = mapped_column(String(500), nullable=False)
    quantity_allocated: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    unit: Mapped[str] = mapped_column(String(40), default="шт.", nullable=False)
    fastening_torque_nm: Mapped[float | None] = mapped_column(Float)
    thread_locker_spec: Mapped[str | None] = mapped_column(String(200))
    child_process_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    notes: Mapped[str | None] = mapped_column(Text)


class OperationAuxiliaryMaterial(UUIDPrimaryKey, TimestampMixin, Base):
    """Auxiliary consumables (coolant, welding wire, shielding gas, paint, adhesive) per operation."""

    __tablename__ = "operation_auxiliary_materials"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    gost_or_brand: Mapped[str | None] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(50), default="other", nullable=False)
    norm_qty_per_unit: Mapped[float] = mapped_column(Float, default=0.1, nullable=False)
    unit: Mapped[str] = mapped_column(String(40), default="кг", nullable=False)
    unit_price_rub: Mapped[float | None] = mapped_column(Float)


class OperationSketch(UUIDPrimaryKey, TimestampMixin, Base):
    """Operational sketch (Карта эскизов КЭ, ГОСТ 3.1105) with datum/clamp/surface annotations."""

    __tablename__ = "operation_sketches"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    setup_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("operation_setups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300), default="Эскиз операции", nullable=False)
    source_drawing_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("drawings.id", ondelete="SET NULL"), nullable=True, index=True
    )
    background_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    annotations_json: Mapped[dict | None] = mapped_column(JSON)
    rendered_svg: Mapped[str | None] = mapped_column(Text)


class OperationCncProgram(UUIDPrimaryKey, TimestampMixin, Base):
    """CNC NC program and tool offset sheet linked to an operation."""

    __tablename__ = "operation_cnc_programs"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    setup_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("operation_setups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    program_number: Mapped[str] = mapped_column(String(80), nullable=False)
    cnc_controller: Mapped[str | None] = mapped_column(String(100))
    postprocessor_name: Mapped[str | None] = mapped_column(String(120))
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    gcode_preview: Mapped[str | None] = mapped_column(Text)
    cycle_time_minutes: Mapped[float | None] = mapped_column(Float)
    tool_offset_table: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False)


class ProductionRouteBatch(UUIDPrimaryKey, TimestampMixin, Base):
    """Shop-floor route batch passport (МСЛ с QR-кодом)."""

    __tablename__ = "production_route_batches"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    batch_number: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    qr_token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    order_code: Mapped[str | None] = mapped_column(String(120))
    batch_qty: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    good_qty_current: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    scrap_qty_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_operation_seq: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="released", nullable=False, index=True)
    released_by: Mapped[str] = mapped_column(String(100), default="user", nullable=False)
    released_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)

    step_logs: Mapped[list[ProductionBatchStepLog]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        order_by="ProductionBatchStepLog.sequence_no",
    )


class ProductionBatchStepLog(UUIDPrimaryKey, TimestampMixin, Base):
    """Per-operation shop-floor execution log for a production batch."""

    __tablename__ = "production_batch_step_logs"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("production_route_batches.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_operations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_name: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    good_qty: Mapped[int | None] = mapped_column(Integer)
    scrap_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    operator_name: Mapped[str | None] = mapped_column(String(150))
    machine_used: Mapped[str | None] = mapped_column(String(250))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    defect_reason: Mapped[str | None] = mapped_column(Text)
    qc_inspector: Mapped[str | None] = mapped_column(String(150))

    batch: Mapped[ProductionRouteBatch] = relationship(back_populates="step_logs")
