"""SQLAlchemy models — MVP data model (Epic 1)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.agent_runtime_models import (  # noqa: F401
    ActionReceipt,
    AgentChannelIdentity,
    AgentOutbox,
    AgentScriptRun,
    ArchivedConversationImport,
    DelegationGrant,
    OwnedWorkspaceBlock,
    TelegramApprovalCallback,
)
from app.db.base import GUID, Base, TimestampMixin, UUIDPrimaryKey
from app.db.work_budget_models import (  # noqa: F401
    LlmTariff,
    WorkBudgetLedger,
    WorkBudgetReservation,
)

# ── Enums ────────────────────────────────────────────────────────────────────


class DocumentType(str, enum.Enum):
    invoice = "invoice"
    letter = "letter"
    contract = "contract"
    drawing = "drawing"
    commercial_offer = "commercial_offer"
    act = "act"
    waybill = "waybill"
    supplier_catalog = "supplier_catalog"
    other = "other"


class DocumentStatus(str, enum.Enum):
    ingested = "ingested"
    classifying = "classifying"
    extracting = "extracting"
    needs_review = "needs_review"
    approved = "approved"
    rejected = "rejected"
    archived = "archived"
    suspicious = "suspicious"  # quarantined — blocked until manual review


class InvoiceStatus(str, enum.Enum):
    draft = "draft"
    needs_review = "needs_review"
    approved = "approved"
    rejected = "rejected"
    paid = "paid"


class ApprovalStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    delegated = "delegated"
    expired = "expired"


class ApprovalActionType(str, enum.Enum):
    invoice_approve = "invoice.approve"
    invoice_reject = "invoice.reject"
    invoice_bulk_delete = "invoice.bulk_delete"
    email_send = "email.send"
    email_send_request_approval = "email.send.request_approval"
    anomaly_resolve = "anomaly.resolve"
    table_apply_diff = "table.apply_diff"
    norm_activate_rule = "norm.activate_rule"
    compare_decide = "compare.decide"
    warehouse_confirm_receipt = "warehouse.confirm_receipt"
    payment_mark_paid = "payment.mark_paid"
    procurement_send_rfq = "procurement.send_rfq"
    bom_approve = "bom.approve"
    bom_create_purchase_request = "bom.create_purchase_request"
    tech_process_plan_approve = "tech.process_plan_approve"
    tech_norm_estimate_approve = "tech.norm_estimate_approve"
    tech_learning_rule_activate = "tech.learning_rule_activate"
    tech_process_plan_from_drawing = "tech.process_plan_from_drawing"
    agent_tool_call = "agent.tool_call"
    lora_train = "lora.train"


class PartyRole(str, enum.Enum):
    supplier = "supplier"
    buyer = "buyer"
    both = "both"


class ConfidenceReason(str, enum.Enum):
    high_quality_ocr = "high_quality_ocr"
    low_quality_ocr = "low_quality_ocr"
    ambiguous_value = "ambiguous_value"
    missing_field = "missing_field"
    format_mismatch = "format_mismatch"
    arithmetic_error = "arithmetic_error"
    normalization_applied = "normalization_applied"


# ── Documents ────────────────────────────────────────────────────────────────


class Document(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "documents"

    file_name: Mapped[str] = mapped_column(String(500), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)

    doc_type: Mapped[DocumentType | None] = mapped_column(Enum(DocumentType))
    doc_type_confidence: Mapped[float | None] = mapped_column(Float)
    status: Mapped[DocumentStatus] = mapped_column(
        Enum(DocumentStatus), default=DocumentStatus.ingested, nullable=False
    )

    source_channel: Mapped[str | None] = mapped_column(String(50))  # email, upload, chat, telegram
    source_email_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id")
    )

    # Ownership / visibility (nullable: legacy docs stay visible to all readers).
    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("departments.id"), nullable=True, index=True
    )

    # Project / construction-object binding as first-class fields (nullable:
    # legacy/unassigned docs allowed). Enables SQL filtering & grouping by
    # project/object and metadata-filtered vector retrieval — beyond the graph.
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("projects.id"), nullable=True, index=True
    )
    object_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("site_objects.id"), nullable=True, index=True
    )

    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    project: Mapped["Project | None"] = relationship()
    site_object: Mapped["SiteObject | None"] = relationship()

    # Relationships
    versions: Mapped[list["DocumentVersion"]] = relationship(back_populates="document")
    extractions: Mapped[list["DocumentExtraction"]] = relationship(back_populates="document")
    invoice: Mapped["Invoice | None"] = relationship(back_populates="document")
    links: Mapped[list["DocumentLink"]] = relationship(
        back_populates="document", foreign_keys="DocumentLink.document_id"
    )


class Project(UUIDPrimaryKey, TimestampMixin, Base):
    """Construction/manufacturing project. Documents bind to a project so the
    workspace can filter and group by it (e.g. «счета по проекту X»)."""

    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("normalized_name", name="uq_projects_normalized_name"),)

    name: Mapped[str] = mapped_column(String(300), nullable=False)
    # Lowercased/trimmed name for case-insensitive dedup (get-or-create).
    normalized_name: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(100), index=True)
    description: Mapped[str | None] = mapped_column(Text)


class SiteObject(UUIDPrimaryKey, TimestampMixin, Base):
    """Object/site within a project (building, unit, equipment line)."""

    __tablename__ = "site_objects"
    __table_args__ = (UniqueConstraint("normalized_name", name="uq_site_objects_normalized_name"),)

    project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("projects.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(100), index=True)
    description: Mapped[str | None] = mapped_column(Text)


# ── Engineering projects and immutable source revisions ─────────────────────


class EngineeringProject(UUIDPrimaryKey, TimestampMixin, Base):
    """Versioned engineering workspace bound to the existing business project.

    ``Project`` remains the broad operational container used by documents and
    procurement.  This model is intentionally narrower: it owns the canonical
    engineering revision that projections (drawing, BOM, process plan, CAE)
    are derived from.
    """

    __tablename__ = "engineering_projects"
    __table_args__ = (UniqueConstraint("code", name="uq_engineering_projects_code"),)

    project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("projects.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    description: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    revisions: Mapped[list["EngineeringRevision"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="EngineeringRevision.revision",
    )


class EngineeringRevision(UUIDPrimaryKey, TimestampMixin, Base):
    """Immutable Engineering IR snapshot and its validation/approval state."""

    __tablename__ = "engineering_revisions"
    __table_args__ = (
        Index(
            "ix_engineering_revisions_project_revision",
            "engineering_project_id",
            "revision",
            unique=True,
        ),
    )

    engineering_project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_projects.id"), nullable=False, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    base_revision: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    origin: Mapped[str] = mapped_column(String(30), nullable=False, default="manual")
    change_summary: Mapped[str | None] = mapped_column(Text)
    # Canonical, versioned Engineering IR. Large binary artifacts remain in
    # MinIO and are referenced from this document instead of copied into DB.
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    validation: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[str | None] = mapped_column(String(255))
    approved_by: Mapped[str | None] = mapped_column(String(255))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped["EngineeringProject"] = relationship(back_populates="revisions")
    projections: Mapped[list["EngineeringProjection"]] = relationship(
        back_populates="revision", cascade="all, delete-orphan"
    )


class EngineeringProjection(UUIDPrimaryKey, TimestampMixin, Base):
    """Traceable link from an IR revision to an existing domain projection."""

    __tablename__ = "engineering_projections"
    __table_args__ = (
        Index("ix_engineering_projection_target", "entity_type", "entity_id"),
        UniqueConstraint(
            "engineering_revision_id",
            "projection_type",
            "entity_type",
            "entity_id",
            name="uq_engineering_projection_target",
        ),
    )

    engineering_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    projection_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(30), nullable=False, default="current", index=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    revision: Mapped["EngineeringRevision"] = relationship(back_populates="projections")


# ── EngineeringModelGraph immutable revisions and query projections ─────────


class EngineeringGraphRevision(UUIDPrimaryKey, TimestampMixin, Base):
    """Immutable EMG snapshot; canonical JSON is stored in object storage."""

    __tablename__ = "engineering_graph_revisions"
    __table_args__ = (
        Index("ix_emg_graph_revision", "graph_id", "revision", unique=True),
        Index("ix_emg_project_created", "engineering_project_id", "created_at"),
    )

    engineering_project_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_projects.id"), nullable=True, index=True
    )
    engineering_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True, index=True
    )
    graph_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    schema_version: Mapped[str] = mapped_column(String(30), nullable=False, default="emg/1.0")
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_revision: Mapped[int | None] = mapped_column(Integer)
    canonical_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    profile: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    comprehension_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="accumulating"
    )
    build_status: Mapped[str] = mapped_column(String(30), nullable=False, default="not_ready")
    release_status: Mapped[str] = mapped_column(String(30), nullable=False, default="blocked")
    reader_manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class GraphPatchRecord(UUIDPrimaryKey, TimestampMixin, Base):
    """Accepted or rejected patch journal; rejected model output is retained."""

    __tablename__ = "graph_patches"
    __table_args__ = (
        UniqueConstraint("graph_id", "idempotency_key", name="uq_graph_patch_idempotency"),
    )

    graph_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    patch_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    base_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    result_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=True, index=True
    )
    producer: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    pass_id: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    validation_errors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class GraphVerificationRun(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "graph_verification_runs"

    graph_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=False, index=True
    )
    levels: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    result: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    artifact_hashes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class TraceProposalRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "trace_proposals"
    __table_args__ = (
        UniqueConstraint("graph_revision_id", "proposal_id", name="uq_trace_proposal_revision"),
    )

    graph_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=False, index=True
    )
    proposal_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_region_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    assertion_id: Mapped[str | None] = mapped_column(String(255), index=True)
    rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="proposed", index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    score: Mapped[float | None] = mapped_column(Float)


class VisualVerificationRun(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "visual_verification_runs"

    trace_proposal_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("trace_proposals.id"), nullable=False, index=True
    )
    verifier_model: Mapped[str] = mapped_column(String(255), nullable=False)
    verdict: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
    raw_output: Mapped[str] = mapped_column(Text, nullable=False)


class EngineeringGraphNodeRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "engineering_graph_nodes"
    __table_args__ = (
        UniqueConstraint("graph_revision_id", "node_id", name="uq_emg_node_revision"),
    )

    graph_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=False, index=True
    )
    node_id: Mapped[str] = mapped_column(String(255), nullable=False)
    node_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class EngineeringGraphEdgeRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "engineering_graph_edges"
    __table_args__ = (
        UniqueConstraint("graph_revision_id", "edge_id", name="uq_emg_edge_revision"),
    )

    graph_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=False, index=True
    )
    edge_id: Mapped[str] = mapped_column(String(255), nullable=False)
    edge_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    source_node_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    target_node_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class EngineeringGraphAssertionRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "engineering_graph_assertions"
    __table_args__ = (
        UniqueConstraint("graph_revision_id", "assertion_id", name="uq_emg_assertion_revision"),
    )

    graph_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=False, index=True
    )
    assertion_id: Mapped[str] = mapped_column(String(255), nullable=False)
    subject_node_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    predicate: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    origin: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    assurance: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class EngineeringMaterial(UUIDPrimaryKey, TimestampMixin, Base):
    """Normalized material properties used by design, technology and CAE."""

    __tablename__ = "engineering_materials"
    __table_args__ = (
        UniqueConstraint("designation", "standard", name="uq_engineering_material_designation"),
    )

    designation: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    standard: Mapped[str | None] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(Text)
    density_kg_m3: Mapped[float | None] = mapped_column(Float)
    elastic_modulus_mpa: Mapped[float | None] = mapped_column(Float)
    yield_strength_mpa: Mapped[float | None] = mapped_column(Float)
    tensile_strength_mpa: Mapped[float | None] = mapped_column(Float)
    thermal_expansion_1_k: Mapped[float | None] = mapped_column(Float)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)


class EngineeringMaterialAssignment(UUIDPrimaryKey, TimestampMixin, Base):
    """Material assignment to an IR part/body in one immutable revision."""

    __tablename__ = "engineering_material_assignments"
    __table_args__ = (
        UniqueConstraint(
            "engineering_revision_id", "object_key", name="uq_engineering_material_assignment"
        ),
    )

    engineering_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    material_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_materials.id"), nullable=False, index=True
    )
    object_key: Mapped[str] = mapped_column(String(160), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="manual")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    revision: Mapped["EngineeringRevision"] = relationship()
    material: Mapped["EngineeringMaterial"] = relationship()


class EngineeringAssembly(UUIDPrimaryKey, TimestampMixin, Base):
    """Assembly definition owned by one Engineering IR revision."""

    __tablename__ = "engineering_assemblies"
    __table_args__ = (
        UniqueConstraint("engineering_revision_id", "name", name="uq_engineering_assembly_name"),
    )

    engineering_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    designation: Mapped[str | None] = mapped_column(String(160))
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    components: Mapped[list["EngineeringAssemblyComponent"]] = relationship(
        back_populates="assembly",
        cascade="all, delete-orphan",
        order_by="EngineeringAssemblyComponent.sort_order",
    )
    mates: Mapped[list["EngineeringAssemblyMate"]] = relationship(
        back_populates="assembly", cascade="all, delete-orphan"
    )


class EngineeringAssemblyComponent(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "engineering_assembly_components"
    __table_args__ = (
        UniqueConstraint(
            "engineering_assembly_id", "instance_key", name="uq_engineering_component_instance"
        ),
    )

    engineering_assembly_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_assemblies.id"), nullable=False, index=True
    )
    component_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True, index=True
    )
    instance_key: Mapped[str] = mapped_column(String(160), nullable=False)
    designation: Mapped[str] = mapped_column(String(300), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    transform: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Axis-aligned component bounds in assembly coordinates. Populated from
    # the CAD kernel for solids, or manually for imported/lightweight parts.
    bounds: Mapped[dict | None] = mapped_column(JSON)
    suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    assembly: Mapped["EngineeringAssembly"] = relationship(back_populates="components")


class EngineeringAssemblyMate(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "engineering_assembly_mates"

    engineering_assembly_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_assemblies.id"), nullable=False, index=True
    )
    mate_type: Mapped[str] = mapped_column(String(40), nullable=False)
    first_instance_key: Mapped[str] = mapped_column(String(160), nullable=False)
    second_instance_key: Mapped[str] = mapped_column(String(160), nullable=False)
    parameters: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="valid")

    assembly: Mapped["EngineeringAssembly"] = relationship(back_populates="mates")


class EngineeringValidationRun(UUIDPrimaryKey, TimestampMixin, Base):
    """Immutable release-check report for one Engineering IR revision."""

    __tablename__ = "engineering_validation_runs"

    engineering_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="passed", index=True)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    findings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    initiated_by: Mapped[str | None] = mapped_column(String(255))


class EngineeringAnalysisCase(UUIDPrimaryKey, TimestampMixin, Base):
    """Reproducible calculation case tied to geometry revision and material."""

    __tablename__ = "engineering_analysis_cases"

    engineering_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    material_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_materials.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    analysis_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    results: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    assumptions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    solver: Mapped[str] = mapped_column(String(80), nullable=False, default="analytical")
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EngineeringAnalysisRun(UUIDPrimaryKey, TimestampMixin, Base):
    """F2: one immutable execution of an analysis case.

    The run freezes everything the verdict depended on — the inputs, the
    material card AS IT WAS at execution time (the live card can change
    later), and the solver name/version — so any past number can be traced
    to exactly what produced it. The case row only mirrors the latest run."""

    __tablename__ = "engineering_analysis_runs"
    __table_args__ = (
        Index(
            "ix_engineering_analysis_runs_case_number",
            "analysis_case_id",
            "run_number",
            unique=True,
        ),
    )

    analysis_case_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_analysis_cases.id"), nullable=False, index=True
    )
    run_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # passed | failed | computed | invalid_input
    inputs_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    material_snapshot: Mapped[dict | None] = mapped_column(JSON)
    solver_name: Mapped[str] = mapped_column(String(80), nullable=False)
    solver_version: Mapped[str] = mapped_column(String(40), nullable=False)
    results: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    assumptions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    executed_by: Mapped[str | None] = mapped_column(String(255))


class EngineeringChangeRequest(UUIDPrimaryKey, TimestampMixin, Base):
    """E3: a formal change request/order over an engineering revision.

    Carries the mandatory reason, an auto-computed impact analysis of the
    affected revision, the reviewer list with their signatures, and the
    supersession chain. Applying an approved request mints a new draft
    revision — the affected one is never mutated."""

    __tablename__ = "engineering_change_requests"
    __table_args__ = (
        Index(
            "ix_engineering_change_requests_project_number",
            "engineering_project_id",
            "number",
            unique=True,
        ),
    )

    engineering_project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_projects.id"), nullable=False, index=True
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # draft → review → approved | rejected → applied; superseded terminally
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="review", index=True)
    affected_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=False, index=True
    )
    impact: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    reviewers: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    signatures: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_change_requests.id"), nullable=True
    )
    applied_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True
    )
    created_by: Mapped[str | None] = mapped_column(String(255))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DocumentVersion(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_versions"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    change_summary: Mapped[str | None] = mapped_column(Text)

    document: Mapped["Document"] = relationship(back_populates="versions")


class DocumentExtraction(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_extractions"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    model_version: Mapped[str | None] = mapped_column(String(50))
    raw_output: Mapped[dict | None] = mapped_column(JSON)
    structured_data: Mapped[dict | None] = mapped_column(JSON)
    overall_confidence: Mapped[float | None] = mapped_column(Float)
    processing_time_ms: Mapped[int | None] = mapped_column(Integer)

    document: Mapped["Document"] = relationship(back_populates="extractions")
    fields: Mapped[list["ExtractionField"]] = relationship(back_populates="extraction")


class ExtractionField(UUIDPrimaryKey, Base):
    __tablename__ = "extraction_fields"

    extraction_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("document_extractions.id"), nullable=False
    )
    field_name: Mapped[str] = mapped_column(String(100), nullable=False)
    field_value: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    confidence_reason: Mapped[ConfidenceReason | None] = mapped_column(Enum(ConfidenceReason))
    bbox_page: Mapped[int | None] = mapped_column(Integer)
    bbox_x: Mapped[float | None] = mapped_column(Float)
    bbox_y: Mapped[float | None] = mapped_column(Float)
    bbox_w: Mapped[float | None] = mapped_column(Float)
    bbox_h: Mapped[float | None] = mapped_column(Float)
    human_corrected: Mapped[bool] = mapped_column(Boolean, default=False)
    corrected_value: Mapped[str | None] = mapped_column(Text)

    extraction: Mapped["DocumentExtraction"] = relationship(back_populates="fields")


class DocumentLink(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_links"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False
    )
    linked_entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    linked_entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    link_type: Mapped[str] = mapped_column(String(50), default="related")

    document: Mapped["Document"] = relationship(back_populates="links", foreign_keys=[document_id])


# ── Knowledge Graph & Memory ────────────────────────────────────────────────


class KnowledgeNode(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "knowledge_nodes"

    node_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    # document, invoice, drawing, process_plan, operation, material, tool, fixture,
    # machine, supplier, warehouse_item, standard, etc.
    title: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    canonical_key: Mapped[str | None] = mapped_column(String(500), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(80), index=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), index=True)
    summary: Mapped[str | None] = mapped_column(Text)
    aliases: Mapped[list | None] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    created_by: Mapped[str] = mapped_column(String(50), default="system", nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    source_document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )

    outgoing_edges: Mapped[list["KnowledgeEdge"]] = relationship(
        back_populates="source",
        foreign_keys="KnowledgeEdge.source_node_id",
        cascade="all, delete-orphan",
    )
    incoming_edges: Mapped[list["KnowledgeEdge"]] = relationship(
        back_populates="target",
        foreign_keys="KnowledgeEdge.target_node_id",
        cascade="all, delete-orphan",
    )


class KnowledgeEdge(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "knowledge_edges"

    source_node_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("knowledge_nodes.id"), nullable=False, index=True
    )
    target_node_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("knowledge_nodes.id"), nullable=False, index=True
    )
    edge_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    # mentions, derived_from, same_as, version_of, supersedes, requires, uses_tool,
    # uses_fixture, uses_machine, purchased_from, stored_as, conflicts_with, approved_by.
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    source_document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    evidence_span_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("evidence_spans.id"), nullable=True, index=True
    )
    created_by: Mapped[str] = mapped_column(String(50), default="system", nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    source: Mapped["KnowledgeNode"] = relationship(
        back_populates="outgoing_edges", foreign_keys=[source_node_id]
    )
    target: Mapped["KnowledgeNode"] = relationship(
        back_populates="incoming_edges", foreign_keys=[target_node_id]
    )


class DocumentChunk(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_chunks"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Contextual Retrieval: document-level context prepended to the chunk before
    # embedding (doc type, supplier, number, date…). Makes each chunk self-
    # describing for vector recall without bloating lexical FTS (which indexes
    # `text` only). NULL → legacy chunk, embed text as-is.
    context_prefix: Mapped[str | None] = mapped_column(Text)
    token_count: Mapped[int | None] = mapped_column(Integer)
    page_number: Mapped[int | None] = mapped_column(Integer)
    bbox_data: Mapped[dict | None] = mapped_column(JSON)
    embedding_id: Mapped[str | None] = mapped_column(String(200), index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class EvidenceSpan(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "evidence_spans"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_chunks.id"), nullable=True, index=True
    )
    field_name: Mapped[str | None] = mapped_column(String(120), index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    page_number: Mapped[int | None] = mapped_column(Integer)
    bbox_data: Mapped[dict | None] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class EntityMention(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "entity_mentions"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_chunks.id"), nullable=True, index=True
    )
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("knowledge_nodes.id"), nullable=True, index=True
    )
    mention_text: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    start_offset: Mapped[int | None] = mapped_column(Integer)
    end_offset: Mapped[int | None] = mapped_column(Integer)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    extraction_method: Mapped[str] = mapped_column(String(80), default="manual", nullable=False)
    evidence_span_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("evidence_spans.id"), nullable=True, index=True
    )
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class MemoryEmbeddingRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "memory_embedding_records"

    content_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # document_chunk, evidence_span.
    content_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    collection_name: Mapped[str] = mapped_column(
        String(100), default="memory_chunks", nullable=False
    )
    point_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    embedding_model: Mapped[str] = mapped_column(String(100), nullable=False)
    vector_size: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="queued", nullable=False, index=True)
    # queued, indexed, failed, stale.
    error: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class GraphBuildStatus(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "graph_build_statuses"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="queued", nullable=False, index=True)
    # not_started, queued, built, needs_review, failed, stale.
    build_scope: Mapped[str] = mapped_column(String(50), default="compact", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class GraphReviewItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "graph_review_items"

    item_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("knowledge_nodes.id"), nullable=True, index=True
    )
    edge_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("knowledge_edges.id"), nullable=True, index=True
    )
    mention_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("entity_mentions.id"), nullable=True, index=True
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    suggested_by: Mapped[str] = mapped_column(String(50), default="system", nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


# ── Invoices ─────────────────────────────────────────────────────────────────


class Invoice(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "invoices"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), unique=True, nullable=False
    )
    invoice_number: Mapped[str | None] = mapped_column(String(100), index=True)
    invoice_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    currency: Mapped[str] = mapped_column(String(3), default="RUB")

    supplier_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("parties.id"))
    buyer_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("parties.id"))

    subtotal: Mapped[float | None] = mapped_column(Float)
    tax_amount: Mapped[float | None] = mapped_column(Float)
    total_amount: Mapped[float | None] = mapped_column(Float)

    payment_id: Mapped[str | None] = mapped_column(String(500))
    notes: Mapped[str | None] = mapped_column(Text)  # user-only remarks
    special_marks: Mapped[str | None] = mapped_column(Text)  # AI-extracted special conditions
    validity_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(InvoiceStatus), default=InvoiceStatus.needs_review, nullable=False
    )
    overall_confidence: Mapped[float | None] = mapped_column(Float)

    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    document: Mapped["Document"] = relationship(back_populates="invoice")
    supplier: Mapped["Party | None"] = relationship(foreign_keys=[supplier_id])
    buyer: Mapped["Party | None"] = relationship(foreign_keys=[buyer_id])
    lines: Mapped[list["InvoiceLine"]] = relationship(back_populates="invoice")


class InvoiceLine(UUIDPrimaryKey, Base):
    __tablename__ = "invoice_lines"

    invoice_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("invoices.id"), nullable=False)
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(String(200), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(50))
    unit_price: Mapped[float | None] = mapped_column(Float)
    amount: Mapped[float | None] = mapped_column(Float)
    # Pre-discount line total ("Сумма без скидки"), when the source invoice has
    # a separate "Скидка" column. `amount` always holds the FINAL post-discount
    # total (what's actually owed); this column preserves the raw gross figure
    # so the discount itself (amount = pre_discount_amount - amount) isn't
    # silently lost — null when the invoice has no discount column at all.
    pre_discount_amount: Mapped[float | None] = mapped_column(Float)
    tax_rate: Mapped[float | None] = mapped_column(Float)
    tax_amount: Mapped[float | None] = mapped_column(Float)
    weight: Mapped[float | None] = mapped_column(Float)

    canonical_item_id: Mapped[uuid.UUID | None] = mapped_column(GUID())

    confidence: Mapped[float | None] = mapped_column(Float)
    bbox_data: Mapped[dict | None] = mapped_column(JSON)
    metadata_: Mapped[dict | None] = mapped_column("metadata_", JSON)

    invoice: Mapped["Invoice"] = relationship(back_populates="lines")


# ── Parties & Suppliers ──────────────────────────────────────────────────────


class Party(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "parties"
    __table_args__ = (
        # One Party per ИНН — prevents concurrent _upsert_party races from
        # creating duplicate counterparties (which then crash lookups with
        # MultipleResultsFound). Partial: parties without ИНН are exempt.
        Index(
            "uq_parties_inn",
            "inn",
            unique=True,
            postgresql_where=text("inn IS NOT NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(500), nullable=False)
    inn: Mapped[str | None] = mapped_column(String(12), index=True)
    kpp: Mapped[str | None] = mapped_column(String(9))
    ogrn: Mapped[str | None] = mapped_column(String(15))
    address: Mapped[str | None] = mapped_column(Text)
    role: Mapped[PartyRole] = mapped_column(Enum(PartyRole), default=PartyRole.supplier)

    bank_name: Mapped[str | None] = mapped_column(String(500))
    bank_bik: Mapped[str | None] = mapped_column(String(9))
    bank_account: Mapped[str | None] = mapped_column(String(20))
    corr_account: Mapped[str | None] = mapped_column(String(20))

    contact_email: Mapped[str | None] = mapped_column(String(200))
    contact_phone: Mapped[str | None] = mapped_column(String(50))

    user_notes: Mapped[str | None] = mapped_column(Text)
    user_rating: Mapped[int | None] = mapped_column(SmallInteger)

    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    profile: Mapped["SupplierProfile | None"] = relationship(back_populates="party")


class SupplierProfile(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "supplier_profiles"

    party_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("parties.id"), unique=True, nullable=False
    )
    total_invoices: Mapped[int] = mapped_column(Integer, default=0)
    total_amount: Mapped[float] = mapped_column(Float, default=0.0)
    avg_processing_days: Mapped[float | None] = mapped_column(Float)
    last_invoice_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trust_score: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)
    # Per-supplier price spike alert threshold (percent). Overrides global 20%.
    price_spike_threshold_pct: Mapped[float] = mapped_column(Float, default=20.0, nullable=False)

    party: Mapped["Party"] = relationship(back_populates="profile")


class SupplierRequisiteHistory(UUIDPrimaryKey, Base):
    """Append-only log of changes to a party's ИНН / КПП / bank_bik / bank_account."""

    __tablename__ = "supplier_requisite_history"

    party_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("parties.id"), nullable=False, index=True
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    changed_by: Mapped[str | None] = mapped_column(String(100))  # user sub or "sveta"
    field_name: Mapped[str] = mapped_column(String(50), nullable=False)  # e.g. "inn"
    old_value: Mapped[str | None] = mapped_column(String(500))
    new_value: Mapped[str | None] = mapped_column(String(500))
    source: Mapped[str | None] = mapped_column(String(100))  # "invoice", "manual", "import"

    party: Mapped["Party"] = relationship()


# ── Email ────────────────────────────────────────────────────────────────────


class EmailThread(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "email_threads"

    subject: Mapped[str] = mapped_column(String(1000), nullable=False)
    mailbox: Mapped[str] = mapped_column(
        String(100), nullable=False
    )  # procurement, accounting, general
    party_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("parties.id"))
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # App-level client state (distinct from IMAP flags: shared mailboxes are
    # marked \Seen by triage on ingest, so we cannot derive "unread" from IMAP).
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_starred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    folder: Mapped[str] = mapped_column(String(20), default="inbox", nullable=False, index=True)
    last_snippet: Mapped[str | None] = mapped_column(String(300))
    unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Ф3 — who is responsible for this conversation. The `assign_role` rule
    # action claimed to do this and was literally `msg.mailbox = msg.mailbox`.
    assigned_to_sub: Mapped[str | None] = mapped_column(String(255), index=True)

    messages: Mapped[list["EmailMessage"]] = relationship(back_populates="thread")
    labels: Mapped[list["EmailLabel"]] = relationship(
        secondary="email_thread_labels", back_populates="threads", viewonly=True
    )


class EmailMessage(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "email_messages"

    thread_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("email_threads.id"))
    message_id_header: Mapped[str | None] = mapped_column(String(500), unique=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(500))
    mailbox: Mapped[str] = mapped_column(String(100), nullable=False)

    from_address: Mapped[str] = mapped_column(String(500), nullable=False)
    to_addresses: Mapped[list | None] = mapped_column(JSON)
    cc_addresses: Mapped[list | None] = mapped_column(JSON)
    subject: Mapped[str | None] = mapped_column(String(1000))
    body_text: Mapped[str | None] = mapped_column(Text)
    body_html: Mapped[str | None] = mapped_column(Text)

    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False)
    attachment_count: Mapped[int] = mapped_column(Integer, default=0)
    attachments_meta: Mapped[list | None] = mapped_column(JSON)

    is_inbound: Mapped[bool] = mapped_column(Boolean, default=True)

    # RFC 5322 References chain — needed so agent/human replies actually thread
    # in the recipient's client (In-Reply-To alone is not enough).
    references: Mapped[str | None] = mapped_column(String(2000))
    # Where a reply should actually go. Suppliers routinely send from a
    # no-reply address with Reply-To pointing at the sales desk; answering the
    # From address means answering nobody.
    reply_to: Mapped[str | None] = mapped_column(String(500))
    # Headers worth keeping but not worth a column each: Auto-Submitted,
    # Precedence, List-Id, List-Unsubscribe (loop protection + an unsubscribe
    # button) and the SPF/DKIM/DMARC verdicts, which the agent must see before
    # it creates an invoice from a letter claiming to be from a supplier.
    headers_meta: Mapped[dict | None] = mapped_column(JSON)
    # True when body_text was derived from body_html because the sender sent no
    # text/plain part — so the UI and the agent can tell a generated rendering
    # from what the sender actually wrote.
    body_text_derived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Ф2.1 — where this message lives on the server. Without the UID there is
    # no way to tell the server anything about it, which is why every action
    # used to stop at our own database.
    imap_uid: Mapped[int | None] = mapped_column(BigInteger, index=True)
    imap_folder: Mapped[str | None] = mapped_column(String(500))
    flags_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    is_starred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    folder: Mapped[str] = mapped_column(String(20), default="inbox", nullable=False)
    snippet: Mapped[str | None] = mapped_column(String(300))
    body_html_sanitized: Mapped[str | None] = mapped_column(Text)
    # Ф8 — set when retention removed the body. Without it an emptied letter is
    # indistinguishable from a parser failure, and someone re-syncs the mailbox
    # trying to "fix" it.
    body_pruned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    thread: Mapped["EmailThread | None"] = relationship(back_populates="messages")
    attachments: Mapped[list["EmailAttachment"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )


class EmailLabel(UUIDPrimaryKey, TimestampMixin, Base):
    """User- or agent-applied label on an email thread (Gmail-style).

    App-level only — not synced to IMAP folders (two-way folder sync fights the
    \\Seen / UID-watermark handling). ``mailbox``/``owner_sub`` scope a label:
    both None = workspace-wide shared label.
    """

    __tablename__ = "email_labels"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    color: Mapped[str | None] = mapped_column(String(20))
    mailbox: Mapped[str | None] = mapped_column(String(100), index=True)
    owner_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    threads: Mapped[list["EmailThread"]] = relationship(
        secondary="email_thread_labels", back_populates="labels", viewonly=True
    )


class EmailThreadLabel(Base):
    __tablename__ = "email_thread_labels"

    thread_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("email_threads.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    label_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("email_labels.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    # "user" | "sveta" | "rule:<uuid>" — who attached it, for audit.
    added_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EmailRule(UUIDPrimaryKey, TimestampMixin, Base):
    """Server-side filter: conditions on an inbound message -> actions.

    Evaluated in app.tasks.ingest.poll_imap_mailbox right after the EmailMessage
    is created, before attachment processing. Shared rules (owner_sub is None)
    are admin-managed; a personal rule belongs to the mailbox owner.
    """

    __tablename__ = "email_rules"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    mailbox: Mapped[str | None] = mapped_column(String(100), index=True)
    owner_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    stop_processing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # {"match": "all"|"any", "rules": [{"field","op","value"}, ...]}
    conditions: Mapped[dict] = mapped_column(JSON, nullable=False)
    # [{"type": "add_label", "label_id": "..."}, {"type": "move_to_folder", "folder": "..."}, ...]
    actions: Mapped[list] = mapped_column(JSON, nullable=False)
    run_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # auto_reply_template: send without a human (needs MailServerConfig.auto_send_enabled)
    auto_send: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class MailboxFolder(UUIDPrimaryKey, TimestampMixin, Base):
    """Per-folder IMAP sync state — Ф2.1.

    The poller used to read exactly one folder (``MailboxConfig.imap_folder``)
    and track progress with a single UID watermark. Everything else on the
    server was invisible: Sent, Archive, and — as the live stand showed —
    mail.ru's own ``INBOX/ToMyself``, where a letter to yourself lands.

    ``uid_validity`` is not decoration: when the server reissues it (a folder
    recreated), previously stored UIDs point at completely different messages,
    so the folder must be reindexed rather than quietly continued.
    """

    __tablename__ = "mailbox_folders"
    __table_args__ = (UniqueConstraint("mailbox", "remote_name", name="uq_mailbox_folder"),)

    mailbox: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    remote_name: Mapped[str] = mapped_column(String(500), nullable=False)
    # Our folder this maps onto: inbox/sent/archive/trash/spam/drafts, or None
    # for a server folder we sync but do not present as a system folder.
    local_folder: Mapped[str | None] = mapped_column(String(30), index=True)
    # \Sent, \Drafts, \Trash, \Junk, \Archive (RFC 6154), when advertised.
    special_use: Mapped[str | None] = mapped_column(String(40))
    uid_validity: Mapped[int | None] = mapped_column(BigInteger)
    uid_next: Mapped[int | None] = mapped_column(BigInteger)
    last_seen_uid: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    highest_modseq: Mapped[int | None] = mapped_column(BigInteger)
    is_selectable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sync_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_error: Mapped[str | None] = mapped_column(Text)


class EmailSyncOp(UUIDPrimaryKey, TimestampMixin, Base):
    """One pending change to push back to the IMAP server — Ф2.2.

    Archiving, reading, starring and deleting were applied to Postgres only, so
    our client and the person's real mail client drifted apart from the first
    action: a letter archived here stayed unread in Outlook forever.

    A queue rather than a synchronous call because the server may be down, slow
    or rate-limited, and because a failed push must be visible and retryable
    instead of silently lost.
    """

    __tablename__ = "email_sync_ops"

    message_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id", ondelete="CASCADE"), index=True
    )
    mailbox: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # "seen" | "unseen" | "flagged" | "unflagged" | "move" | "delete"
    op: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EmailTriageResult(UUIDPrimaryKey, TimestampMixin, Base):
    """What the agent understood about one incoming letter, and what it did.

    Ф6.4. Two reasons this is a table rather than a log line:

    * the reader has to be able to see WHY something was created from their
      mail — autonomy without an explanation does not get accepted, and the
      thread view renders this row as the "что сделала Света" panel;
    * a correction (the human changes the category or the supplier) is the
      training signal for Ф6.8, and you cannot learn from a log line.

    ``performed`` lists what actually happened; ``proposed`` what the agent
    suggested and did not do on its own. Keeping them apart is what stops the
    panel from claiming work it never did.
    """

    __tablename__ = "email_triage_results"

    message_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("email_messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        unique=True,
    )
    mailbox: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    confidence: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[str | None] = mapped_column(Text)
    entities: Mapped[dict | None] = mapped_column(JSON)
    proposed: Mapped[list | None] = mapped_column(JSON)
    performed: Mapped[list | None] = mapped_column(JSON)
    model_name: Mapped[str | None] = mapped_column(String(120))
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(20), default="done", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    # Ф6.8 — set when a human disagreed with the classification.
    corrected_category: Mapped[str | None] = mapped_column(String(40))
    corrected_by: Mapped[str | None] = mapped_column(String(255))


class EmailAutoReply(UUIDPrimaryKey, Base):
    """One automatic reply actually SENT by a filter rule (Ф3).

    The daily cap used to be counted with
    ``cast(draft_data, String) LIKE '%"sent_by": "rule:%'`` over DraftAction:
    it depended on JSON text formatting, counted drafts that were merely
    CREATED (a rejected send still consumed quota), and — despite the comment
    promising "per recipient" — had no recipient filter at all, so the limit
    was one global counter for the whole company.

    A row here means a message left the building, which is what a rate limit
    should be counting. It also gives the rule screen something honest to show.
    """

    __tablename__ = "email_auto_replies"

    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_rules.id", ondelete="SET NULL"), index=True
    )
    draft_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("draft_actions.id", ondelete="SET NULL")
    )
    in_reply_to_message_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id", ondelete="SET NULL")
    )
    mailbox: Mapped[str | None] = mapped_column(String(255), index=True)
    recipient: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    thread_root: Mapped[str | None] = mapped_column(String(500), index=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class EmailRuleLog(UUIDPrimaryKey, Base):
    __tablename__ = "email_rule_logs"

    rule_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("email_rules.id", ondelete="CASCADE"), index=True, nullable=False
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id", ondelete="SET NULL")
    )
    actions_applied: Mapped[list] = mapped_column(JSON, nullable=False)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EmailAttachment(UUIDPrimaryKey, TimestampMixin, Base):
    """Normalised attachment row (was a JSON blob on EmailMessage).

    Needed so the agent can fetch raw bytes / run recognition on demand, and so
    outbound mail can carry files. ``storage_path`` is the object-store key;
    ``document_id`` links to the Document created for recognisable types.
    """

    __tablename__ = "email_attachments"

    # Nullable: a compose attachment is staged by POST /attachments/upload
    # before any message exists, and only later referenced by a draft.
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id", ondelete="CASCADE"), nullable=True, index=True
    )
    filename: Mapped[str] = mapped_column(String(500), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(200))
    size: Mapped[int | None] = mapped_column(Integer)
    # Who staged this file — an outbound draft may only reference attachments
    # its author uploaded, or files already in a mailbox they may read.
    uploaded_by_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    content_id: Mapped[str | None] = mapped_column(String(200))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    storage_path: Mapped[str | None] = mapped_column(String(1000))
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id", ondelete="SET NULL"), index=True
    )
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)

    message: Mapped["EmailMessage"] = relationship(back_populates="attachments")


class EmailContact(UUIDPrimaryKey, TimestampMixin, Base):
    """Address book entry. ``owner_sub`` None = shared org contact; otherwise the
    user's personal contact. Merged with Party emails + message history in the
    /api/email/contacts autocomplete."""

    __tablename__ = "email_contacts"

    name: Mapped[str | None] = mapped_column(String(300))
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    organization: Mapped[str | None] = mapped_column(String(300))
    phone: Mapped[str | None] = mapped_column(String(50))
    notes: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list | None] = mapped_column(JSON)
    owner_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    party_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("parties.id", ondelete="SET NULL")
    )
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(
        String(20), default="manual", nullable=False
    )  # manual|auto|party
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Ф1.4 — «этому отправителю картинки показывать сразу». Блокировка по
    # умолчанию защищает от трекинг-пикселя, но нажимать «Показать» на каждом
    # письме от своего же поставщика — это причина, по которой блокировку
    # выключают целиком.
    trust_images: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false"
    )

    __table_args__ = (UniqueConstraint("email", "owner_sub", name="uq_email_contact_email_owner"),)


class EmailSignature(UUIDPrimaryKey, TimestampMixin, Base):
    """Signature block appended to composed emails. ``owner_sub`` None + ``mailbox``
    set = the shared mailbox's default signature; ``owner_sub`` set = a user's
    personal signature."""

    __tablename__ = "email_signatures"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    owner_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    mailbox: Mapped[str | None] = mapped_column(String(100), index=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


# ── Audit ────────────────────────────────────────────────────────────────────


class AuditLog(UUIDPrimaryKey, Base):
    __tablename__ = "audit_logs"

    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    user_id: Mapped[str | None] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    details: Mapped[dict | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(45))


class AuditTimelineEvent(UUIDPrimaryKey, Base):
    __tablename__ = "audit_timeline_events"

    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(100))  # user or "sveta"
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON)


# ── Approvals ────────────────────────────────────────────────────────────────


class Approval(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "approvals"

    action_type: Mapped[ApprovalActionType] = mapped_column(
        Enum(ApprovalActionType), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)

    status: Mapped[ApprovalStatus] = mapped_column(
        Enum(ApprovalStatus), default=ApprovalStatus.pending, nullable=False
    )
    requested_by: Mapped[str | None] = mapped_column(String(100))  # "sveta" or user
    assigned_to: Mapped[str | None] = mapped_column(String(100))
    delegated_to: Mapped[str | None] = mapped_column(String(100))

    context: Mapped[dict | None] = mapped_column(JSON)  # preview data for the approval
    decision_comment: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(100))

    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Approval chain support
    chain_order: Mapped[int | None] = mapped_column(Integer)
    chain_root_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("approvals.id"), nullable=True
    )
    requires_all: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


# ── Draft Actions ────────────────────────────────────────────────────────────


class DraftAction(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "draft_actions"

    action_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID())

    draft_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("approvals.id"))
    executed: Mapped[bool] = mapped_column(Boolean, default=False)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── Interaction ──────────────────────────────────────────────────────────────


class Snooze(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "snoozes"

    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)


class Handover(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "handovers"

    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    from_user: Mapped[str] = mapped_column(String(100), nullable=False)
    to_user: Mapped[str] = mapped_column(String(100), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    # pending | accepted | forwarded | returned


class Comment(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "comments"

    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("comments.id"))


# ── Saved Views & Queries ───────────────────────────────────────────────────


class SavedView(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "saved_views"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    filters: Mapped[dict] = mapped_column(JSON, nullable=False)
    columns: Mapped[list | None] = mapped_column(JSON)
    sort_by: Mapped[str | None] = mapped_column(String(100))
    sort_order: Mapped[str] = mapped_column(String(4), default="desc")
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False)


class WorkspaceSheet(UUIDPrimaryKey, TimestampMixin, Base):
    """Ad-hoc, freely-editable spreadsheet ("лист") — an Excel-like surface.

    Lives in the workspace, NOT a mirror of any domain table, so editing it
    never touches production data. ``columns`` holds the grid schema
    ({key, header, type, width, formula?}); ``rows`` holds the data as a list of
    {colKey: value} dicts. Formula strings (prefixed "=") are stored verbatim and
    evaluated by the formula engine on render/export.
    """

    __tablename__ = "workspace_sheets"

    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="Лист")
    columns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    rows: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    layout: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


# ── Normalization Rules ─────────────────────────────────────────────────────


class NormRuleStatus(str, enum.Enum):
    proposed = "proposed"
    active = "active"
    disabled = "disabled"
    rejected = "rejected"


class NormalizationRule(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "normalization_rules"

    field_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    replacement: Mapped[str] = mapped_column(Text, nullable=False)
    is_regex: Mapped[bool] = mapped_column(Boolean, default=False)

    status: Mapped[NormRuleStatus] = mapped_column(
        Enum(NormRuleStatus), default=NormRuleStatus.proposed, nullable=False
    )

    source_corrections: Mapped[int] = mapped_column(Integer, default=0)
    suggested_by: Mapped[str] = mapped_column(String(50), default="system")
    activated_by: Mapped[str | None] = mapped_column(String(100))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    apply_count: Mapped[int] = mapped_column(Integer, default=0)
    last_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    description: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class SavedQuery(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "saved_queries"

    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    nl_text: Mapped[str] = mapped_column(Text, nullable=False)
    structured_query: Mapped[dict] = mapped_column(JSON, nullable=False)
    result_count: Mapped[int | None] = mapped_column(Integer)
    is_alert: Mapped[bool] = mapped_column(Boolean, default=False)
    alert_cron: Mapped[str | None] = mapped_column(String(50))


class AutoApprovalRule(UUIDPrimaryKey, TimestampMixin, Base):
    """Defines conditions under which an invoice/document is auto-approved."""

    __tablename__ = "auto_approval_rules"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Conditions (all must match for auto-approval)
    supplier_id: Mapped[str | None] = mapped_column(String(100))  # restrict to supplier
    doc_type: Mapped[str | None] = mapped_column(String(50))
    max_amount: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str | None] = mapped_column(String(10))
    min_trust_score: Mapped[float | None] = mapped_column(Float)  # 0.0–1.0
    # Outcome
    approval_role: Mapped[str] = mapped_column(String(100), default="auto")
    created_by: Mapped[str | None] = mapped_column(String(100))
    # Statistics
    apply_count: Mapped[int] = mapped_column(Integer, default=0)
    last_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── Canonical Items & Price History ────────────────────────────────────────


class CanonicalItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "canonical_items"

    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    category: Mapped[str | None] = mapped_column(String(200))
    unit: Mapped[str | None] = mapped_column(String(50))
    description: Mapped[str | None] = mapped_column(Text)
    aliases: Mapped[list | None] = mapped_column(JSON)  # alternative names
    is_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Нормировщик: классификация и стандарты
    okpd2_code: Mapped[str | None] = mapped_column(String(20))
    gost: Mapped[str | None] = mapped_column(String(200))
    hazard_class: Mapped[str | None] = mapped_column(String(10))

    price_history: Mapped[list["PriceHistoryEntry"]] = relationship(back_populates="canonical_item")
    norm_cards: Mapped[list["NormCard"]] = relationship(back_populates="canonical_item")


class PriceHistoryEntry(UUIDPrimaryKey, Base):
    __tablename__ = "price_history_entries"

    canonical_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("canonical_items.id"), nullable=False, index=True
    )
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("parties.id"))
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("invoices.id"))
    invoice_line_id: Mapped[uuid.UUID | None] = mapped_column(GUID())

    price: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(3), default="RUB")
    # Where the price came from: "invoice" | "catalog" | "manual". Without it a
    # catalog price and a paid invoice price were indistinguishable in history
    # (and app/scripts/seed_data.py already passed the field, so the seed failed).
    source: Mapped[str | None] = mapped_column(String(30), index=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    canonical_item: Mapped["CanonicalItem"] = relationship(back_populates="price_history")


# ── Collections ────────────────────────────────────────────────────────────


class Collection(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "collections"

    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    is_closed: Mapped[bool] = mapped_column(Boolean, default=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closure_summary: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    items: Mapped[list["CollectionItem"]] = relationship(back_populates="collection")


class CollectionItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "collection_items"

    collection_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("collections.id"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # document, invoice, email, supplier
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    added_by: Mapped[str] = mapped_column(String(100), default="user")

    collection: Mapped["Collection"] = relationship(back_populates="items")


# ── Anomaly Detection ──────────────────────────────────────────────────────


class AnomalyType(str, enum.Enum):
    duplicate = "duplicate"
    new_supplier = "new_supplier"
    requisite_change = "requisite_change"
    price_spike = "price_spike"
    invoice_email_mismatch = "invoice_email_mismatch"
    unknown_item = "unknown_item"


class AnomalySeverity(str, enum.Enum):
    info = "info"
    warning = "warning"
    critical = "critical"


class AnomalyStatus(str, enum.Enum):
    open = "open"
    resolved = "resolved"
    false_positive = "false_positive"
    escalated = "escalated"


class AnomalyCard(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "anomaly_cards"

    anomaly_type: Mapped[AnomalyType] = mapped_column(Enum(AnomalyType), nullable=False)
    severity: Mapped[AnomalySeverity] = mapped_column(
        Enum(AnomalySeverity), default=AnomalySeverity.warning, nullable=False
    )
    status: Mapped[AnomalyStatus] = mapped_column(
        Enum(AnomalyStatus), default=AnomalyStatus.open, nullable=False
    )

    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict | None] = mapped_column(JSON)

    resolved_by: Mapped[str | None] = mapped_column(String(100))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_comment: Mapped[str | None] = mapped_column(Text)


# ── Compare КП ─────────────────────────────────────────────────────────────


class CompareSession(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "compare_sessions"

    name: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="draft")  # draft, aligned, decided
    invoice_ids: Mapped[list] = mapped_column(JSON, nullable=False)  # list of invoice UUIDs
    alignment: Mapped[dict | None] = mapped_column(JSON)  # aligned line items
    decision: Mapped[dict | None] = mapped_column(JSON)  # chosen supplier + reasoning
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── Quarantine ─────────────────────────────────────────────────────────────


class FileExtensionAllowlist(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "file_extension_allowlist"

    extension: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    # ".pdf", ".jpg", ".xlsx" etc.
    is_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    added_by: Mapped[str] = mapped_column(String(100), default="system")


class QuarantineEntry(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "quarantine_entries"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, unique=True
    )
    reason: Mapped[str] = mapped_column(String(100), nullable=False)
    # "extension_not_allowed" | "mime_mismatch" | "size_limit_exceeded"
    original_filename: Mapped[str] = mapped_column(String(500), nullable=False)
    detected_mime: Mapped[str | None] = mapped_column(String(100))
    reviewed_by: Mapped[str | None] = mapped_column(String(100))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision: Mapped[str | None] = mapped_column(String(20))
    # "released" | "deleted"


# ── Agent Actions ──────────────────────────────────────────────────────────


class AgentAction(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_actions"

    session_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    iteration: Mapped[int] = mapped_column(Integer, default=0)
    action_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # "llm_call" | "tool_call" | "tool_result" | "approval_request" | "approval_decision"
    tool_name: Mapped[str | None] = mapped_column(String(100))
    tool_args: Mapped[dict | None] = mapped_column(JSON)
    tool_result: Mapped[dict | None] = mapped_column(JSON)
    content_text: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str | None] = mapped_column(String(100))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


# ── Agent Control Plane ─────────────────────────────────────────────────────


class AgentConfigProposal(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_config_proposals"

    setting_path: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    proposed_value: Mapped[dict | None] = mapped_column(JSON)
    current_value: Mapped[dict | None] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    risk_level: Mapped[str] = mapped_column(String(30), default="medium", nullable=False)
    protected: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    requested_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentTask(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_tasks"

    objective: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(80), default="worker", nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="created", nullable=False, index=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("agent_teams.id"))
    output: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class AgentTeam(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_teams"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="created", nullable=False, index=True)
    purpose: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    tasks: Mapped[list["AgentTask"]] = relationship()


class AgentCron(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_crons"

    schedule: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    # The human principal that authorized this schedule.  Nullable only for
    # legacy rows: the dispatcher deliberately refuses to run those rows.
    owner_key: Mapped[str | None] = mapped_column(String(200), index=True)
    # A human-issued, owner-bound standing authority.  Legacy schedules have
    # no grant and are intentionally inert until recreated.
    delegation_grant_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("agent_delegation_grants.id", ondelete="RESTRICT"), index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


# ── Durable autonomous work runtime ───────────────────────────────────────────────


class WorkOrder(UUIDPrimaryKey, TimestampMixin, Base):
    """Durable objective owned by the autonomous runtime.

    A work order outlives a chat/WebSocket connection. Completion is allowed
    only after all required acceptance criteria have verified evidence.
    """

    __tablename__ = "work_orders"
    __table_args__ = (Index("ix_work_orders_dispatch", "status", "priority", "created_at"),)

    owner_key: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(50), default="api", nullable=False, index=True)
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(40), default="received", nullable=False, index=True)
    risk_level: Mapped[str] = mapped_column(String(20), default="low", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    constraints: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    budgets: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    policy_snapshot: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    plan_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    result_summary: Mapped[str | None] = mapped_column(Text)
    blocker: Mapped[dict | None] = mapped_column(JSON)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(200), index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="SET NULL"), index=True
    )
    budget_ledger_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey(
            "work_budget_ledgers.id",
            name="fk_work_orders_budget_ledger_id",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        index=True,
    )
    legacy_agent_task_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("agent_tasks.id", ondelete="SET NULL"), unique=True
    )
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict, nullable=False)

    plans: Mapped[list["WorkPlan"]] = relationship(
        back_populates="work_order", cascade="all, delete-orphan"
    )
    criteria: Mapped[list["WorkAcceptanceCriterion"]] = relationship(
        back_populates="work_order", cascade="all, delete-orphan"
    )


class WorkPlan(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "work_plans"
    __table_args__ = (UniqueConstraint("work_order_id", "revision", name="uq_work_plan_revision"),)

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False, index=True)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    assumptions: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    verification_plan: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_by: Mapped[str] = mapped_column(String(100), default="planner", nullable=False)

    work_order: Mapped["WorkOrder"] = relationship(back_populates="plans")
    steps: Mapped[list["WorkStep"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )


class WorkStep(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "work_steps"
    __table_args__ = (
        UniqueConstraint("plan_id", "step_key", name="uq_work_step_key"),
        UniqueConstraint("idempotency_key", name="uq_work_step_idempotency_key"),
        Index("ix_work_steps_dispatch", "state", "next_attempt_at", "created_at"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_key: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    capability: Mapped[str | None] = mapped_column(String(200))
    action: Mapped[str | None] = mapped_column(String(200))
    input_: Mapped[dict] = mapped_column("input", JSON, default=dict, nullable=False)
    depends_on: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    success_predicate: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    state: Mapped[str] = mapped_column(String(40), default="pending", nullable=False, index=True)
    risk_level: Mapped[str] = mapped_column(String(20), default="low", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=600, nullable=False)
    retry_policy: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_owner: Mapped[str | None] = mapped_column(String(200), index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    output: Mapped[dict | None] = mapped_column(JSON)
    last_error: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    plan: Mapped["WorkPlan"] = relationship(back_populates="steps")
    attempts: Mapped[list["WorkStepAttempt"]] = relationship(
        back_populates="step", cascade="all, delete-orphan"
    )


class WorkStepAttempt(UUIDPrimaryKey, Base):
    __tablename__ = "work_step_attempts"
    __table_args__ = (UniqueConstraint("step_id", "attempt_no", name="uq_work_step_attempt"),)

    step_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_steps.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="running", nullable=False, index=True)
    input_: Mapped[dict] = mapped_column("input", JSON, default=dict, nullable=False)
    output: Mapped[dict | None] = mapped_column(JSON)
    checkpoint: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Б15: total input+output tokens for this attempt, when known — populated
    # only for agent_turn steps whose LLM call reported usage (Ollama only in
    # this pass, see agent_loop.py's _accumulate_usage). NULL, not 0, means
    # "not measured" — a capability step or a non-Ollama provider call — so a
    # budget check can tell "spent nothing" apart from "unknown, don't block
    # on it".
    tokens_used: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)

    step: Mapped["WorkStep"] = relationship(back_populates="attempts")


class WorkEffectReceipt(UUIDPrimaryKey, TimestampMixin, Base):
    """E24: one row per durable tool effect, written in the effect's own commit.

    Proves which attempt committed the effect; its unique operation key makes
    a replayed fence token unable to commit a second one (app.auth.effect_fence).
    """

    __tablename__ = "work_effect_receipts"
    __table_args__ = (
        UniqueConstraint("operation_key", name="uq_work_effect_receipt_operation_key"),
    )

    operation_key: Mapped[str] = mapped_column(String(500), nullable=False)
    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    attempt_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)


class WorkToolCall(UUIDPrimaryKey, TimestampMixin, Base):
    """Immutable intent plus mutable settlement for one external executor call."""

    __tablename__ = "work_tool_calls"
    __table_args__ = (
        UniqueConstraint("attempt_id", "call_no", name="uq_work_tool_call_attempt_no"),
        UniqueConstraint("idempotency_key", name="uq_work_tool_call_idempotency_key"),
        Index("ix_work_tool_calls_order_status", "work_order_id", "status"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_steps.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_step_attempts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    call_no: Mapped[int] = mapped_column(Integer, nullable=False)
    executor: Mapped[str] = mapped_column(String(40), nullable=False)
    capability: Mapped[str | None] = mapped_column(String(200))
    action: Mapped[str | None] = mapped_column(String(200))
    arguments: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    resolved_from: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    risk_level: Mapped[str] = mapped_column(String(20), default="low", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="prepared", nullable=False, index=True)
    action_digest: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    output: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrowserSecret(UUIDPrimaryKey, TimestampMixin, Base):
    """E34: a password a person stored for one site, typed only by the broker.

    The model only ever sees the id and label. The value is decrypted by the
    backend for one fill into a password field of a page on exactly ``origin``
    and is never returned, logged or shown.
    """

    __tablename__ = "browser_secrets"

    owner_sub: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    origin: Mapped[str] = mapped_column(String(500), nullable=False)
    value_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ComputerUseGrant(UUIDPrimaryKey, TimestampMixin, Base):
    """Short-lived least-privilege authority for brokered OS/browser actions."""

    __tablename__ = "computer_use_grants"
    __table_args__ = (
        Index("ix_computer_use_grants_active", "work_order_id", "revoked_at", "expires_at"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    granted_to: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    granted_by: Mapped[str] = mapped_column(String(200), nullable=False)
    actions: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    allowed_roots: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    allowed_hosts: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    allowed_commands: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    max_actions: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    used_actions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # E34: browser secrets this grant may type, each once.
    secret_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class ComputerUseAction(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "computer_use_actions"
    __table_args__ = (
        Index("ix_computer_use_actions_order_created", "work_order_id", "created_at"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    grant_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("computer_use_grants.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_steps.id", ondelete="SET NULL"), index=True
    )
    action: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    arguments: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    action_digest: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="prepared", nullable=False, index=True)
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[dict | None] = mapped_column(JSON)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkAcceptanceCriterion(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "work_acceptance_criteria"
    __table_args__ = (
        UniqueConstraint("work_order_id", "criterion_key", name="uq_work_criterion_key"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    criterion_key: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    predicate: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    verdict: Mapped[dict | None] = mapped_column(JSON)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[str | None] = mapped_column(String(200))

    work_order: Mapped["WorkOrder"] = relationship(back_populates="criteria")


class WorkArtifact(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "work_artifacts"

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_steps.id", ondelete="SET NULL"), index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    uri: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    content_type: Mapped[str | None] = mapped_column(String(150))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict, nullable=False)


class WorkEvidence(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "work_evidence"

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    criterion_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_acceptance_criteria.id", ondelete="CASCADE"), index=True
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_steps.id", ondelete="SET NULL"), index=True
    )
    evidence_type: Mapped[str] = mapped_column(String(50), nullable=False)
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    verifier_status: Mapped[str] = mapped_column(String(30), default="unverified", nullable=False)


class WorkEvent(UUIDPrimaryKey, Base):
    __tablename__ = "work_events"
    __table_args__ = (
        UniqueConstraint("work_order_id", "sequence", name="uq_work_events_order_sequence"),
        Index("ix_work_events_order_seq", "work_order_id", "sequence"),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class WorkLearning(UUIDPrimaryKey, TimestampMixin, Base):
    """Idempotent learning job derived from a verified WorkOrder trace."""

    __tablename__ = "work_learnings"
    __table_args__ = (Index("ix_work_learnings_process", "status", "created_at"),)

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("work_orders.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(30), default="pending", nullable=False, index=True
    )  # pending | processing | recorded | failed
    summary: Mapped[str | None] = mapped_column(Text)
    lessons: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    memory_fact_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("memory_facts.id", ondelete="SET NULL"), index=True
    )
    recipe_skill_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("recipe_skills.id", ondelete="SET NULL"), index=True
    )
    extraction_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[dict | None] = mapped_column(JSON)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class AgentPlugin(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "agent_plugins"

    plugin_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[str] = mapped_column(String(50), default="0.1.0", nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    risk_level: Mapped[str] = mapped_column(String(30), default="medium", nullable=False)
    installed_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)


class CapabilityProposal(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "capability_proposals"

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    missing_capability: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    suggested_artifact: Mapped[str] = mapped_column(String(80), default="tool", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False, index=True)
    risk_level: Mapped[str] = mapped_column(String(30), default="medium", nullable=False)
    sandbox_status: Mapped[str] = mapped_column(String(30), default="not_started", nullable=False)
    test_status: Mapped[str] = mapped_column(String(30), default="not_run", nullable=False)
    audit_status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    draft: Mapped[dict] = mapped_column(JSON, nullable=False)
    rollback_plan: Mapped[list | None] = mapped_column(JSON)
    requested_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class RecipeSkill(UUIDPrimaryKey, TimestampMixin, Base):
    """A learned declarative macro: a successful tool sequence recorded from a turn.

    Self-learning without code generation — steps are compositions of existing
    capabilities with parameter slots (``{{user.supplier_name}}``), so a recipe
    can never do anything the capability registry does not already allow.
    Lifecycle: draft → active (N successful replays or manual approve) → retired
    (fail-rate demotion or capability schema drift).
    """

    __tablename__ = "recipe_skills"

    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(80), default="data_analyst", nullable=False)
    # Reproducibility contract captured from the TurnDecision at record time.
    # Replay is gated on the new turn matching these, so a recipe learned for a
    # workspace/analytical turn is never replayed on a drifted chat turn.
    intent: Mapped[str | None] = mapped_column(String(40))
    output_channel: Mapped[str | None] = mapped_column(String(20))
    # Texts that triggered this recipe; embedded into the recipe_triggers
    # Qdrant collection for similarity retrieval at plan time.
    trigger_examples: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # [{"capability": str, "action": str, "args_template": dict}]
    steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # slot name → {"source": "supplier_name"|"date"|"number", "example": str}
    param_slots: Mapped[dict | None] = mapped_column(JSON)
    source_session_id: Mapped[str | None] = mapped_column(String(64))
    # Hash of capabilities.yml at record time — mismatch → auto-retire.
    capability_schema_hash: Mapped[str | None] = mapped_column(String(64))
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    fail_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Passive validation (component 1): times the worker independently reproduced
    # this recipe's exact step sequence for a matching trigger. A draft is
    # promoted to active once this crosses the activation threshold — no shadow
    # double-execution needed.
    worker_confirmations: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Explainable-replay (component 4): confirmed (human-approved) replays. Below
    # the trust threshold the agent asks before replaying; above it, runs silently.
    confirmed_replays: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(20), default="draft", nullable=False, index=True
    )  # draft | active | retired
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)


class AgentProcedure(UUIDPrimaryKey, TimestampMixin, Base):
    """A procedure the agent proposed or the owner edited (hermes-agent's skills).

    Built-in procedures are files in aiagent/procedures; these rows are the
    learned ones and owner edits of either kind. A row is one version of a
    named procedure: proposed → active (owner approved) → stale (unused 14
    days) → archived (30 days), or rejected; approving a new version of a name
    supersedes the active one. Only active and stale rows reach the prompt
    index — the agent never sees its own proposal before the owner decides.
    """

    __tablename__ = "agent_procedures"
    __table_args__ = (
        Index(
            "uq_agent_procedures_live_name",
            "name",
            unique=True,
            postgresql_where=text("status IN ('active', 'stale')"),
        ),
    )

    name: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(300), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    origin: Mapped[str] = mapped_column(String(20), nullable=False)  # agent | owner
    reason: Mapped[str | None] = mapped_column(Text)
    source_work_order_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    proposed_by: Mapped[str] = mapped_column(String(255), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(255))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    uses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceConnector(UUIDPrimaryKey, TimestampMixin, Base):
    """Ф5 (AGENT_AUTONOMY_ROADMAP.md): a confirmed-working discovery/extraction
    strategy for a web domain or source pattern, learned from real exploratory
    WorkOrder cycles — a direct structural sibling of RecipeSkill, scoped to
    "how to reach this kind of source" instead of "how to do this kind of
    task". Deliberately its own model rather than an extension of the flat
    MemoryFact(kind="web_source") proposal registry (backend/app/api/
    memory.py's /sources/propose|discover|decide): that registry is "a URL
    worth reviewing", unstructured and one-shot; this is "a strategy that has
    actually worked before, with a track record" — needs the same structured
    steps/status/schema_hash/fail-rate shape RecipeSkill already has, not a
    JSON blob bolted onto an unrelated table. Linked via provenance
    (metadata_["source_connector_id"] on the MemoryFact), not duplicated.

    Lifecycle: draft (first real success) -> active (N successful repeats,
    zero fails) -> retired (fail-rate demotion) — same shape as
    RecipeSkill/record_outcome, via record_connector_outcome in
    app/ai/connectors.py. Freshness (Ф5.C): a retired/failing connector is
    never deleted, only marked due for periodic revalidation with a growing
    interval (day -> week -> month) — actual revalidation execution is Ф6's
    idle-reflection job; this only tracks the fields due_for_revalidation
    needs.
    """

    __tablename__ = "source_connectors"

    # e.g. a hostname ("haltec.ru") or a broader source pattern the strategy
    # generalizes to — the identity key for exact-match lookup
    # (find_active_connector) before falling back to vector-similarity hints.
    domain_pattern: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # {"queries": [...], "sample_url": str, "notes": str, ...} — what actually
    # worked, in enough detail for a planner hint or a direct retry; not a
    # replayable step-by-step macro like RecipeSkill.steps (a web fetch/search
    # isn't a deterministic capability sequence the same way).
    strategy: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Objective/query texts that led to this connector; embedded into the
    # connector_triggers Qdrant collection for similarity retrieval at plan
    # time (mirrors RecipeSkill.trigger_examples / recipe_triggers).
    trigger_examples: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Hash of capabilities.yml at record time (reuses recipes.capabilities_schema_hash
    # — same drift signal, not a second implementation).
    schema_hash: Mapped[str | None] = mapped_column(String(64))
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    fail_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Ф5.C freshness — TTL-style revalidation, not instant retire.
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    revalidate_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(20), default="draft", nullable=False, index=True
    )  # draft | active | retired
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)


class MemoryFact(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "memory_facts"

    scope: Mapped[str] = mapped_column(String(80), default="project", nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(80), default="chat_turn", nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(120), default="chat", nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.7, nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(
        String(30), default="active", nullable=False, index=True
    )  # active | stale | disputed | superseded
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("memory_facts.id", ondelete="SET NULL"), index=True
    )
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


# ── Chat Sessions & Messages ─────────────────────────────────────────────────
#
# Persistent chat history for the built-in agent UI.


class ChatSession(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "chat_sessions"

    user_key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), default="Новый чат", nullable=False)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    share_token: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)

    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
    )


class ChatMessage(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "chat_messages"

    session_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("chat_sessions.id"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # user | assistant | tool | approval | error | system
    content: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    session: Mapped["ChatSession"] = relationship(back_populates="messages")
    attachments: Mapped[list["ChatMessageAttachment"]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
    )


class ChatMessageAttachment(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "chat_message_attachments"

    session_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("chat_sessions.id"), nullable=False, index=True
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("chat_messages.id"), nullable=True, index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    file_name: Mapped[str] = mapped_column(String(500), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    message: Mapped["ChatMessage | None"] = relationship(back_populates="attachments")


# ── Document Artifacts & Processing Jobs ───────────────────────────────────


class DocumentArtifact(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_artifacts"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # "preview_png" | "ocr_text" | "extracted_text" | "excel_export" | "thumbnail"
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    page_number: Mapped[int | None] = mapped_column(Integer)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class DocumentProcessingJob(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "document_processing_jobs"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    # "queued" | "running" | "done" | "failed"
    pipeline_steps: Mapped[list] = mapped_column(JSON, nullable=False)
    current_step: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    celery_task_id: Mapped[str | None] = mapped_column(String(200))


# ── Export Jobs ─────────────────────────────────────────────────────────────


class ExportJob(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "export_jobs"

    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    export_format: Mapped[str] = mapped_column(String(20), nullable=False)
    # "excel" | "1c_xml" | "json" | "csv"
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    # "pending" | "generating" | "ready" | "sent" | "failed"
    storage_path: Mapped[str | None] = mapped_column(String(1000))
    approval_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("approvals.id"))
    requested_by: Mapped[str] = mapped_column(String(100), default="user")
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


# ── Calendar & Reminders ───────────────────────────────────────────────────


class CalendarEvent(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "calendar_events"

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    event_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # due_date, payment, delivery, meeting
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    source: Mapped[str] = mapped_column(
        String(50), default="extraction"
    )  # extraction, manual, email
    user_id: Mapped[str | None] = mapped_column(String(100))


class Reminder(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "reminders"

    calendar_event_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("calendar_events.id")
    )
    # Nullable: a reminder may stand on its own, not attached to any entity.
    # See ReminderCreate in domain/calendar.py for why.
    entity_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    is_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_id: Mapped[str] = mapped_column(String(100), default="user")


# ── Warehouse ────────────────────────────────────────────────────────────────


class InventoryItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "inventory_items"

    canonical_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("canonical_items.id")
    )
    sku: Mapped[str | None] = mapped_column(String(100), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    unit: Mapped[str] = mapped_column(String(50), nullable=False)
    current_qty: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    min_qty: Mapped[float | None] = mapped_column(Float)
    location: Mapped[str | None] = mapped_column(String(200))
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    stock_movements: Mapped[list["StockMovement"]] = relationship(back_populates="item")


class WarehouseReceipt(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "warehouse_receipts"

    invoice_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("invoices.id"))
    document_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("documents.id"))
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("parties.id"))
    receipt_number: Mapped[str | None] = mapped_column(String(100), index=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    received_by: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    # "draft" | "confirmed" | "cancelled"
    notes: Mapped[str | None] = mapped_column(Text)

    lines: Mapped[list["WarehouseReceiptLine"]] = relationship(back_populates="receipt")
    invoice: Mapped["Invoice | None"] = relationship(foreign_keys=[invoice_id])
    supplier: Mapped["Party | None"] = relationship(foreign_keys=[supplier_id])


class WarehouseReceiptLine(UUIDPrimaryKey, Base):
    __tablename__ = "warehouse_receipt_lines"

    receipt_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("warehouse_receipts.id"), nullable=False, index=True
    )
    inventory_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("inventory_items.id")
    )
    invoice_line_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("invoice_lines.id")
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    quantity_expected: Mapped[float] = mapped_column(Float, nullable=False)
    quantity_received: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    unit: Mapped[str] = mapped_column(String(50), nullable=False)
    discrepancy_note: Mapped[str | None] = mapped_column(Text)

    receipt: Mapped["WarehouseReceipt"] = relationship(back_populates="lines")
    inventory_item: Mapped["InventoryItem | None"] = relationship(foreign_keys=[inventory_item_id])


class StockMovement(UUIDPrimaryKey, Base):
    __tablename__ = "stock_movements"

    inventory_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("inventory_items.id"), nullable=False, index=True
    )
    movement_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # "receipt" | "issue" | "adjustment" | "write_off" | "transfer"
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    balance_after: Mapped[float] = mapped_column(Float, nullable=False)
    reference_type: Mapped[str | None] = mapped_column(String(50))
    reference_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    performed_by: Mapped[str] = mapped_column(String(100), nullable=False)
    performed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    notes: Mapped[str | None] = mapped_column(Text)

    item: Mapped["InventoryItem"] = relationship(back_populates="stock_movements")


# ── Procurement (Этап 4) ──────────────────────────────────────────────────────


class PurchaseRequest(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "purchase_requests"

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(100), nullable=False, default="user")
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False)
    # "draft" | "approved" | "rfq_sent" | "offers_received" | "completed" | "cancelled"
    items: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # [{name, qty, unit, target_price, canonical_item_id}]
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    compare_session_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("compare_sessions.id")
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("approvals.id"))


class SupplierContract(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "supplier_contracts"

    supplier_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("parties.id"), nullable=False, index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("documents.id"))
    contract_number: Mapped[str | None] = mapped_column(String(100))
    start_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    # "active" | "expired" | "draft" | "terminated"
    payment_terms: Mapped[str | None] = mapped_column(String(200))
    delivery_terms: Mapped[str | None] = mapped_column(String(200))
    credit_limit: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)

    supplier: Mapped["Party"] = relationship(foreign_keys=[supplier_id])


# ── Payment Schedule (Этап 5) ─────────────────────────────────────────────────


class PaymentSchedule(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "payment_schedules"

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("invoices.id"), nullable=False, index=True
    )
    payment_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    due_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="scheduled", nullable=False)
    # "scheduled" | "paid" | "overdue" | "partial" | "cancelled"
    payment_method: Mapped[str | None] = mapped_column(String(50))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_amount: Mapped[float | None] = mapped_column(Float)
    reference: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)

    invoice: Mapped["Invoice"] = relationship(foreign_keys=[invoice_id])


# ── Normalization: NormCard (Этап 6) ─────────────────────────────────────────


class NormCard(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "norm_cards"

    canonical_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("canonical_items.id"), nullable=False, index=True
    )
    product_code: Mapped[str | None] = mapped_column(String(100))
    norm_qty: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String(50), nullable=False)
    loss_factor: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    # 1.05 = 5% отходы/потери
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)

    canonical_item: Mapped["CanonicalItem"] = relationship(back_populates="norm_cards")


# ── BOM — Bill of Materials (Этап 7) ─────────────────────────────────────────


class BOM(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "boms"

    product_name: Mapped[str] = mapped_column(String(500), nullable=False)
    product_code: Mapped[str | None] = mapped_column(String(100), unique=True)
    version: Mapped[str] = mapped_column(String(50), default="1.0", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    # "draft" | "approved" | "obsolete"
    # E4: engineering vs manufacturing BOM; an MBOM records the approved EBOM
    # it was derived from.
    kind: Mapped[str] = mapped_column(String(10), default="ebom", nullable=False)
    source_bom_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("boms.id"), nullable=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("documents.id"))
    engineering_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True, index=True
    )
    approved_by: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)

    lines: Mapped[list["BOMLine"]] = relationship(
        back_populates="bom", order_by="BOMLine.line_number"
    )


class BOMLine(UUIDPrimaryKey, Base):
    __tablename__ = "bom_lines"

    bom_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("boms.id"), nullable=False, index=True
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    canonical_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("canonical_items.id")
    )
    norm_card_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("norm_cards.id"))
    description: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String(50), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    # E4: позиция на чертеже/спецификации, позиционное обозначение (ЕСКД),
    # вариант исполнения и допустимые замены.
    position: Mapped[str | None] = mapped_column(String(40))
    reference_designator: Mapped[str | None] = mapped_column(String(100))
    variant: Mapped[str | None] = mapped_column(String(100))
    substitutes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    bom: Mapped["BOM"] = relationship(back_populates="lines")


# ── Manufacturing Technology ────────────────────────────────────────────────


class ManufacturingResource(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_resources"

    resource_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # machine, tool, fixture, measuring_tool, workplace, auxiliary_equipment.
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(100), index=True)
    model: Mapped[str | None] = mapped_column(String(200))
    standard: Mapped[str | None] = mapped_column(String(200))
    capabilities: Mapped[dict | None] = mapped_column(JSON)
    location: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class ManufacturingProcessPlan(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_process_plans"

    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    bom_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("boms.id"), nullable=True, index=True
    )
    product_name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    product_code: Mapped[str | None] = mapped_column(String(100), index=True)
    version: Mapped[str] = mapped_column(String(50), default="1.0", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False, index=True)
    standard_system: Mapped[str] = mapped_column(String(100), default="ЕСТД", nullable=False)
    route_summary: Mapped[str | None] = mapped_column(Text)
    material: Mapped[str | None] = mapped_column(String(300))
    blank_type: Mapped[str | None] = mapped_column(String(300))
    quality_requirements: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    tp_type: Mapped[str] = mapped_column(
        String(50), default="единичный", nullable=False, index=True
    )
    drawing_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=True, index=True
    )
    engineering_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True, index=True
    )
    blank_spec_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True, index=True)
    normcontrol_status: Mapped[str] = mapped_column(
        String(30), default="not_checked", nullable=False, index=True
    )
    normcontrol_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    normcontrol_checked_by: Mapped[str | None] = mapped_column(String(100))
    total_norm_minutes: Mapped[float | None] = mapped_column(Float)

    operations: Mapped[list["ManufacturingOperation"]] = relationship(
        back_populates="process_plan",
        cascade="all, delete-orphan",
        order_by="ManufacturingOperation.sequence_no",
    )
    norm_estimates: Mapped[list["ManufacturingNormEstimate"]] = relationship(
        back_populates="process_plan",
        cascade="all, delete-orphan",
    )
    surface_specs: Mapped[list["SurfaceMachiningSpec"]] = relationship(
        back_populates="process_plan",
        cascade="all, delete-orphan",
    )
    normcontrol_checks: Mapped[list["NormControlCheck"]] = relationship(
        back_populates="process_plan",
        cascade="all, delete-orphan",
    )
    drawing: Mapped["Drawing | None"] = relationship(
        "Drawing", foreign_keys=[drawing_id], viewonly=True
    )


class ManufacturingOperation(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_operations"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_code: Mapped[str | None] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    operation_type: Mapped[str | None] = mapped_column(String(100), index=True)
    machine_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    tool_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    fixture_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    setup_description: Mapped[str | None] = mapped_column(Text)
    transition_text: Mapped[str | None] = mapped_column(Text)
    cutting_parameters: Mapped[dict | None] = mapped_column(JSON)
    control_requirements: Mapped[str | None] = mapped_column(Text)
    safety_requirements: Mapped[str | None] = mapped_column(Text)
    setup_minutes: Mapped[float | None] = mapped_column(Float)
    machine_minutes: Mapped[float | None] = mapped_column(Float)
    labor_minutes: Mapped[float | None] = mapped_column(Float)
    gost_operation_code: Mapped[str | None] = mapped_column(String(10))
    department_code: Mapped[str | None] = mapped_column(String(20))
    workplace_code: Mapped[str | None] = mapped_column(String(20))
    tooling_list: Mapped[list | None] = mapped_column(JSON)
    measuring_tools: Mapped[list | None] = mapped_column(JSON)
    to_minutes: Mapped[float | None] = mapped_column(Float)
    tv_minutes: Mapped[float | None] = mapped_column(Float)
    tob_minutes: Mapped[float | None] = mapped_column(Float)
    totd_minutes: Mapped[float | None] = mapped_column(Float)
    tsht_minutes: Mapped[float | None] = mapped_column(Float)
    tsht_k_minutes: Mapped[float | None] = mapped_column(Float)
    tpz_minutes: Mapped[float | None] = mapped_column(Float)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(back_populates="operations")
    machine_resource: Mapped["ManufacturingResource | None"] = relationship(
        foreign_keys=[machine_resource_id]
    )
    tool_resource: Mapped["ManufacturingResource | None"] = relationship(
        foreign_keys=[tool_resource_id]
    )
    fixture_resource: Mapped["ManufacturingResource | None"] = relationship(
        foreign_keys=[fixture_resource_id]
    )


class ManufacturingNormEstimate(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_norm_estimates"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    setup_minutes: Mapped[float | None] = mapped_column(Float)
    machine_minutes: Mapped[float | None] = mapped_column(Float)
    labor_minutes: Mapped[float | None] = mapped_column(Float)
    batch_size: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    method: Mapped[str] = mapped_column(String(100), default="manual", nullable=False)
    assumptions: Mapped[list | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(back_populates="norm_estimates")
    operation: Mapped["ManufacturingOperation | None"] = relationship(foreign_keys=[operation_id])


class ManufacturingOperationTemplate(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_operation_templates"

    operation_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    standard_system: Mapped[str] = mapped_column(String(100), default="ЕСТД", nullable=False)
    default_operation_code: Mapped[str | None] = mapped_column(String(50))
    required_resource_types: Mapped[list | None] = mapped_column(JSON)
    default_transition_text: Mapped[str | None] = mapped_column(Text)
    default_control_requirements: Mapped[str | None] = mapped_column(Text)
    default_safety_requirements: Mapped[str | None] = mapped_column(Text)
    parameters_schema: Mapped[dict | None] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class ManufacturingCheckResult(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "manufacturing_check_results"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    check_code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="open", nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    recommendation: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[dict | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(100), default="system", nullable=False)
    resolved_by: Mapped[str | None] = mapped_column(String(100))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class TechnologyCorrection(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "technology_corrections"

    entity_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    field_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    correction_type: Mapped[str] = mapped_column(String(80), default="manual_edit", nullable=False)
    corrected_by: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    process_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=True, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class TechnologyLearningRule(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "technology_learning_rules"

    rule_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    field_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    match_old_value: Mapped[str | None] = mapped_column(Text)
    replacement_value: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="proposed", nullable=False, index=True)
    suggested_by: Mapped[str] = mapped_column(String(100), default="system", nullable=False)
    activated_by: Mapped[str | None] = mapped_column(String(100))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


# ── Tech Process Extensions (Epic 7) ─────────────────────────────────────────


class DrawingTPLink(UUIDPrimaryKey, TimestampMixin, Base):
    """Bridge between a Drawing and a ManufacturingProcessPlan derived from it."""

    __tablename__ = "drawing_tp_links"

    drawing_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=False, index=True
    )
    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    link_type: Mapped[str] = mapped_column(String(50), default="derived_from", nullable=False)
    surface_mapping: Mapped[dict | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)

    drawing: Mapped["Drawing"] = relationship("Drawing", foreign_keys=[drawing_id])
    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(
        "ManufacturingProcessPlan", foreign_keys=[process_plan_id]
    )


class SurfaceMachiningSpec(UUIDPrimaryKey, TimestampMixin, Base):
    """Per-surface machining method assignment for a process plan."""

    __tablename__ = "surface_machining_specs"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    drawing_feature_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=True, index=True
    )
    surface_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    # external_cylindrical | hole | flat | thread | groove | cone | sphere | other
    nominal_mm: Mapped[float | None] = mapped_column(Float)
    upper_tol: Mapped[float | None] = mapped_column(Float)
    lower_tol: Mapped[float | None] = mapped_column(Float)
    roughness_ra: Mapped[float | None] = mapped_column(Float)
    fit_system: Mapped[str | None] = mapped_column(String(20))
    machining_method: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    # turning | milling | grinding | boring | drilling | reaming | honing | broaching
    machining_stage: Mapped[str] = mapped_column(String(30), nullable=False, default="finish")
    # rough | semi-finish | finish
    assigned_machine_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    assigned_tool_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_resources.id"), nullable=True, index=True
    )
    allowance_mm: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(back_populates="surface_specs")
    operation: Mapped["ManufacturingOperation | None"] = relationship(
        "ManufacturingOperation", foreign_keys=[operation_id]
    )
    drawing_feature: Mapped["DrawingFeature | None"] = relationship(
        "DrawingFeature", foreign_keys=[drawing_feature_id]
    )


class BlankSpec(UUIDPrimaryKey, TimestampMixin, Base):
    """Blank/stock recommendation for a process plan."""

    __tablename__ = "blank_specs"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("manufacturing_process_plans.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    blank_type: Mapped[str] = mapped_column(String(80), nullable=False)
    # прокат | поковка | штамповка | литье | сварная конструкция
    material_grade: Mapped[str] = mapped_column(String(200), nullable=False)
    standard_gost: Mapped[str | None] = mapped_column(String(100))
    dimensions: Mapped[dict | None] = mapped_column(JSON)
    # {d_mm, l_mm} or {a_mm, b_mm, h_mm}
    mass_blank_kg: Mapped[float | None] = mapped_column(Float)
    mass_part_kg: Mapped[float | None] = mapped_column(Float)
    utilization_factor: Mapped[float | None] = mapped_column(Float)
    # КИМ = mass_part / mass_blank
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reasoning: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(100), default="sveta", nullable=False)

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(
        "ManufacturingProcessPlan", foreign_keys=[process_plan_id]
    )


class GostFormData(UUIDPrimaryKey, TimestampMixin, Base):
    """Rendered ГОСТ ЕСТД form data (МК, ОК, КЭ) for a process plan."""

    __tablename__ = "gost_form_data"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    form_type: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    # МК | ОК | КЭ | ВО | ВМ
    gost_code: Mapped[str] = mapped_column(String(50), nullable=False)
    form_variant: Mapped[str] = mapped_column(String(20), nullable=False, default="form1")
    rendered_data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(
        "ManufacturingProcessPlan", foreign_keys=[process_plan_id]
    )


class NormControlCheck(UUIDPrimaryKey, TimestampMixin, Base):
    """ГОСТ ЕСТД normcontrol finding for a process plan."""

    __tablename__ = "normcontrol_checks"

    process_plan_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("manufacturing_process_plans.id"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("manufacturing_operations.id"), nullable=True, index=True
    )
    form_type: Mapped[str | None] = mapped_column(String(10))
    gost_code: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # ГОСТ 3.1102 | ГОСТ 3.1118 | ГОСТ 3.1404 | ГОСТ 3.1107 | ГОСТ 3.1127
    clause: Mapped[str | None] = mapped_column(String(50))
    check_code: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    # ESTD_MK_001, ESTD_NC_002, …
    severity: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # error | warning | info
    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False, index=True)
    # open | resolved | waived
    message: Mapped[str] = mapped_column(Text, nullable=False)
    recommendation: Mapped[str | None] = mapped_column(Text)
    auto_fixable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    evidence: Mapped[dict | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(
        String(100), default="normcontrol_agent", nullable=False
    )
    resolved_by: Mapped[str | None] = mapped_column(String(100))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    process_plan: Mapped["ManufacturingProcessPlan"] = relationship(
        back_populates="normcontrol_checks"
    )
    operation: Mapped["ManufacturingOperation | None"] = relationship(
        "ManufacturingOperation", foreign_keys=[operation_id]
    )


# ── NTD / Norm Control ───────────────────────────────────────────────────────


class NTDControlSettings(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "ntd_control_settings"

    singleton_key: Mapped[str] = mapped_column(
        String(50), default="default", unique=True, nullable=False
    )
    mode: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)
    # manual, auto.
    updated_by: Mapped[str | None] = mapped_column(String(100))


class NormativeDocument(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "normative_documents"

    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    document_type: Mapped[str] = mapped_column(
        String(50), default="ГОСТ", nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False, index=True)
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True, index=True)
    scope: Mapped[str | None] = mapped_column(Text)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    versions: Mapped[list["NormativeDocumentVersion"]] = relationship(
        back_populates="normative_document",
        cascade="all, delete-orphan",
        foreign_keys="NormativeDocumentVersion.normative_document_id",
    )
    clauses: Mapped[list["NormativeClause"]] = relationship(
        back_populates="normative_document",
        cascade="all, delete-orphan",
    )
    requirements: Mapped[list["NormativeRequirement"]] = relationship(
        back_populates="normative_document",
        cascade="all, delete-orphan",
    )


class NormativeDocumentVersion(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "normative_document_versions"

    normative_document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("normative_documents.id"), nullable=False, index=True
    )
    version_label: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    effective_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False, index=True)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    text_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    normative_document: Mapped["NormativeDocument"] = relationship(
        back_populates="versions",
        foreign_keys=[normative_document_id],
    )


class NormativeClause(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "normative_clauses"

    normative_document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("normative_documents.id"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_document_versions.id"), nullable=True, index=True
    )
    parent_clause_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_clauses.id"), nullable=True, index=True
    )
    clause_number: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title: Mapped[str | None] = mapped_column(String(500), index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    normative_document: Mapped["NormativeDocument"] = relationship(back_populates="clauses")


class NormativeRequirement(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "normative_requirements"

    normative_document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("normative_documents.id"), nullable=False, index=True
    )
    clause_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_clauses.id"), nullable=True, index=True
    )
    requirement_code: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    requirement_type: Mapped[str] = mapped_column(
        String(80), default="generic", nullable=False, index=True
    )
    applies_to: Mapped[list | None] = mapped_column(JSON)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    required_keywords: Mapped[list | None] = mapped_column(JSON)
    severity: Mapped[str] = mapped_column(String(30), default="warning", nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    normative_document: Mapped["NormativeDocument"] = relationship(back_populates="requirements")


class NTDCheckRun(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "ntd_check_runs"

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("document_versions.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="completed", nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(20), default="manual", nullable=False, index=True)
    triggered_by: Mapped[str] = mapped_column(
        String(20), default="manual", nullable=False, index=True
    )
    summary: Mapped[str | None] = mapped_column(Text)
    findings_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    findings_open: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    findings: Mapped[list["NTDCheckFinding"]] = relationship(
        back_populates="check",
        cascade="all, delete-orphan",
    )


class NTDCheckFinding(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "ntd_check_findings"

    check_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("ntd_check_runs.id"), nullable=False, index=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    normative_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_documents.id"), nullable=True, index=True
    )
    clause_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_clauses.id"), nullable=True, index=True
    )
    requirement_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("normative_requirements.id"), nullable=True, index=True
    )
    severity: Mapped[str] = mapped_column(String(30), default="warning", nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="open", nullable=False, index=True)
    finding_code: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    recommendation: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    check: Mapped["NTDCheckRun"] = relationship(back_populates="findings")


# ── Drawings & Tool Catalog ───────────────────────────────────────────────────


class DrawingStatus(str, enum.Enum):
    uploaded = "uploaded"
    analyzing = "analyzing"
    analyzed = "analyzed"
    needs_review = "needs_review"
    approved = "approved"
    failed = "failed"


class DrawingFeatureType(str, enum.Enum):
    hole = "hole"
    pocket = "pocket"
    surface = "surface"
    boss = "boss"
    groove = "groove"
    thread = "thread"
    chamfer = "chamfer"
    radius = "radius"
    slot = "slot"
    contour = "contour"
    weld = "weld"
    knurl = "knurl"
    key_slot = "key_slot"
    spline = "spline"
    center_bore = "center_bore"
    other = "other"


class FeaturePrimitiveType(str, enum.Enum):
    circle = "circle"
    arc = "arc"
    rectangle = "rectangle"
    polyline = "polyline"
    line = "line"
    spline = "spline"
    ellipse = "ellipse"


class FeatureDimType(str, enum.Enum):
    linear = "linear"
    angular = "angular"
    diameter = "diameter"
    radius = "radius"
    depth = "depth"
    arc_length = "arc_length"


class RoughnessType(str, enum.Enum):
    Ra = "Ra"
    Rz = "Rz"
    Rmax = "Rmax"
    Rq = "Rq"


class ToolTypeEnum(str, enum.Enum):
    drill = "drill"
    endmill = "endmill"
    insert = "insert"
    holder = "holder"
    tap = "tap"
    reamer = "reamer"
    boring_bar = "boring_bar"
    thread_mill = "thread_mill"
    grinder = "grinder"
    turning_tool = "turning_tool"
    milling_cutter = "milling_cutter"
    countersink = "countersink"
    counterbore = "counterbore"
    other = "other"


class ToolSourceEnum(str, enum.Enum):
    warehouse = "warehouse"
    catalog = "catalog"
    manual = "manual"


class Drawing(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "drawings"

    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    engineering_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_revisions.id"), nullable=True, index=True
    )
    drawing_number: Mapped[str | None] = mapped_column(String(200), index=True)
    revision: Mapped[str | None] = mapped_column(String(50))
    filename: Mapped[str] = mapped_column(String(500), nullable=False)
    format: Mapped[str] = mapped_column(String(20), nullable=False)
    # dxf, dwg, pdf, step, iges, svg
    svg_path: Mapped[str | None] = mapped_column(String(1000))
    thumbnail_path: Mapped[str | None] = mapped_column(String(1000))
    title_block: Mapped[dict | None] = mapped_column(JSON)
    # {title, developer, checker, approver, date, scale, material, mass, sheet, sheets_total}
    bounding_box: Mapped[dict | None] = mapped_column(JSON)
    # {x_min, y_min, x_max, y_max, units}
    is_confidential: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    drawing_type: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    # "detail" | "assembly" | "section" | "weld"
    part_class: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # "shaft" | "plate" | "bracket" | "housing" | "flange" | "gear" | ...
    status: Mapped[DrawingStatus] = mapped_column(
        Enum(DrawingStatus), default=DrawingStatus.uploaded, nullable=False, index=True
    )
    analysis_error: Mapped[str | None] = mapped_column(Text)
    celery_task_id: Mapped[str | None] = mapped_column(String(200))
    embedding_id: Mapped[str | None] = mapped_column(String(200), index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    features: Mapped[list["DrawingFeature"]] = relationship(
        back_populates="drawing", cascade="all, delete-orphan"
    )
    document: Mapped["Document | None"] = relationship(foreign_keys=[document_id])


class DrawingFeature(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "drawing_features"

    drawing_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=False, index=True
    )
    feature_type: Mapped[DrawingFeatureType] = mapped_column(
        Enum(DrawingFeatureType), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    ai_raw: Mapped[dict | None] = mapped_column(JSON)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[str | None] = mapped_column(String(100))
    embedding_id: Mapped[str | None] = mapped_column(String(200), index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)
    # Multi-view analysis provenance
    source_view: Mapped[str | None] = mapped_column(String(50))
    confirmed_by_views: Mapped[list | None] = mapped_column(JSON)
    confidence_votes: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    drawing: Mapped["Drawing"] = relationship(back_populates="features")
    contours: Mapped[list["FeatureContour"]] = relationship(
        back_populates="feature", cascade="all, delete-orphan"
    )
    dimensions: Mapped[list["FeatureDimension"]] = relationship(
        back_populates="feature", cascade="all, delete-orphan"
    )
    surfaces: Mapped[list["FeatureSurface"]] = relationship(
        back_populates="feature", cascade="all, delete-orphan"
    )
    gdt_annotations: Mapped[list["FeatureGDT"]] = relationship(
        back_populates="feature", cascade="all, delete-orphan"
    )
    tool_binding: Mapped["FeatureToolBinding | None"] = relationship(
        back_populates="feature", uselist=False, cascade="all, delete-orphan"
    )


class FeatureContour(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "feature_contours"

    feature_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=False, index=True
    )
    primitive_type: Mapped[FeaturePrimitiveType] = mapped_column(
        Enum(FeaturePrimitiveType), nullable=False
    )
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    # circle: {cx, cy, r}  arc: {cx, cy, r, start_angle, end_angle}
    # rectangle: {x, y, width, height, rotation}  polyline: {points: [[x,y],...]}
    # line: {x1, y1, x2, y2, line_type: solid|dashed|dotted|center}
    layer: Mapped[str | None] = mapped_column(String(100))
    line_type: Mapped[str] = mapped_column(String(30), default="solid", nullable=False)
    # solid, dashed, dotted, center, phantom, cutting_plane
    color: Mapped[str | None] = mapped_column(String(30))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_user_edited: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    feature: Mapped["DrawingFeature"] = relationship(back_populates="contours")


class FeatureDimension(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "feature_dimensions"

    feature_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=False, index=True
    )
    dim_type: Mapped[FeatureDimType] = mapped_column(Enum(FeatureDimType), nullable=False)
    nominal: Mapped[float] = mapped_column(Float, nullable=False)
    upper_tol: Mapped[float | None] = mapped_column(Float)
    lower_tol: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(20), default="mm", nullable=False)
    fit_system: Mapped[str | None] = mapped_column(String(20))
    # e.g. H7, h6, js5
    label: Mapped[str | None] = mapped_column(String(200))
    annotation_position: Mapped[dict | None] = mapped_column(JSON)
    # {x, y, leader_x, leader_y}
    is_reference: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    feature: Mapped["DrawingFeature"] = relationship(back_populates="dimensions")


class FeatureSurface(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "feature_surfaces"

    feature_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=False, index=True
    )
    roughness_type: Mapped[RoughnessType] = mapped_column(
        Enum(RoughnessType), default=RoughnessType.Ra, nullable=False
    )
    value: Mapped[float] = mapped_column(Float, nullable=False)
    # e.g. 1.6 for Ra 1.6 µm
    direction: Mapped[str | None] = mapped_column(String(50))
    lay_symbol: Mapped[str | None] = mapped_column(String(10))
    # =, ⊥, ×, M, C, R
    machining_required: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    annotation_position: Mapped[dict | None] = mapped_column(JSON)

    feature: Mapped["DrawingFeature"] = relationship(back_populates="surfaces")


class FeatureGDT(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "feature_gdt"

    feature_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    # flatness, straightness, circularity, cylindricity,
    # perpendicularity, angularity, parallelism, position, concentricity, symmetry,
    # circular_runout, total_runout, profile_line, profile_surface
    tolerance_value: Mapped[float] = mapped_column(Float, nullable=False)
    tolerance_zone: Mapped[str | None] = mapped_column(String(20))
    # diameter, width, sphere
    datum_reference: Mapped[str | None] = mapped_column(String(50))
    material_condition: Mapped[str | None] = mapped_column(String(10))
    # MMC, LMC, RFS
    annotation_position: Mapped[dict | None] = mapped_column(JSON)

    feature: Mapped["DrawingFeature"] = relationship(back_populates="gdt_annotations")


class ToolSupplier(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "tool_suppliers"

    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    website: Mapped[str | None] = mapped_column(String(500))
    country: Mapped[str | None] = mapped_column(String(100))
    contact_info: Mapped[dict | None] = mapped_column(JSON)
    # {email, phone, address, manager_name}
    catalog_format: Mapped[str | None] = mapped_column(String(50))
    # pdf, excel, csv, json, web
    notes: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)

    # Link to the main Party (procurement supplier from parties table)
    main_supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("parties.id", ondelete="SET NULL"), nullable=True, index=True
    )
    main_supplier: Mapped["Party | None"] = relationship("Party", foreign_keys=[main_supplier_id])

    catalog_entries: Mapped[list["ToolCatalogEntry"]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan"
    )


class ToolCatalogEntry(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "tool_catalog_entries"

    supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tool_suppliers.id"), nullable=True, index=True
    )
    part_number: Mapped[str | None] = mapped_column(String(200), index=True)
    tool_type: Mapped[ToolTypeEnum] = mapped_column(Enum(ToolTypeEnum), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    diameter_mm: Mapped[float | None] = mapped_column(Float, index=True)
    length_mm: Mapped[float | None] = mapped_column(Float)
    parameters: Mapped[dict | None] = mapped_column(JSON)
    # {flutes, coating, helix_angle, point_angle, shank_diameter, cutting_depth, etc.}
    material: Mapped[str | None] = mapped_column(String(200))
    # HSS, HSS-Co, Carbide, CBN, PCD, Ceramic
    coating: Mapped[str | None] = mapped_column(String(200))
    # TiN, TiAlN, TiCN, DLC, uncoated
    price_currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    price_value: Mapped[float | None] = mapped_column(Float)
    # Comparing a catalog price to an invoice line is meaningless without these:
    # catalogs normally quote VAT-exclusive prices per pack, invoices quote
    # VAT-inclusive per unit. Nullable — unknown must stay unknown, not default
    # to a guess that makes the comparison silently wrong.
    unit: Mapped[str | None] = mapped_column(String(30))
    price_includes_vat: Mapped[bool | None] = mapped_column(Boolean)
    vat_rate: Mapped[float | None] = mapped_column(Float)
    pack_size: Mapped[float | None] = mapped_column(Float)
    min_order_qty: Mapped[float | None] = mapped_column(Float)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canonical_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("canonical_items.id"), nullable=True, index=True
    )
    catalog_page: Mapped[int | None] = mapped_column(Integer)
    # The physical page this position was read from (catalog_page above stays
    # the PRINTED page number, which a catalog may number differently).
    catalog_page_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("catalog_pages.id"), nullable=True, index=True
    )
    # Product picture cropped from the catalog page; when nothing could be
    # matched, image_kind="page" and the path points at the page preview — the
    # user always sees something, and always knows which of the two it is.
    image_path: Mapped[str | None] = mapped_column(String(1000))
    image_thumb_path: Mapped[str | None] = mapped_column(String(1000))
    image_bbox: Mapped[dict | None] = mapped_column(JSON)  # px of the page raster
    image_kind: Mapped[str | None] = mapped_column(String(20), index=True)  # crop | page
    image_confidence: Mapped[float | None] = mapped_column(Float)
    # sha256(source_document_id, page, normalized part_number|name) — re-running
    # a batch must not create a second copy of the same position.
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    embedding_id: Mapped[str | None] = mapped_column(String(200), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)

    supplier: Mapped["ToolSupplier | None"] = relationship(back_populates="catalog_entries")


class FeatureToolBinding(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "feature_tool_bindings"

    feature_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawing_features.id"), nullable=False, unique=True, index=True
    )
    tool_source: Mapped[ToolSourceEnum] = mapped_column(Enum(ToolSourceEnum), nullable=False)
    warehouse_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("inventory_items.id"), nullable=True, index=True
    )
    catalog_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("tool_catalog_entries.id"), nullable=True, index=True
    )
    manual_description: Mapped[str | None] = mapped_column(Text)
    cutting_parameters: Mapped[dict | None] = mapped_column(JSON)
    # {rpm, feed_rate, depth_of_cut, coolant, passes}
    notes: Mapped[str | None] = mapped_column(Text)
    bound_by: Mapped[str] = mapped_column(String(100), default="user", nullable=False)

    feature: Mapped["DrawingFeature"] = relationship(back_populates="tool_binding")
    warehouse_item: Mapped["InventoryItem | None"] = relationship(foreign_keys=[warehouse_item_id])
    catalog_entry: Mapped["ToolCatalogEntry | None"] = relationship(foreign_keys=[catalog_entry_id])


class CatalogPage(UUIDPrimaryKey, TimestampMixin, Base):
    """One page of a supplier catalog PDF — and the pipeline's checkpoint.

    A 948-page catalog cannot be parsed in one task: the old path sampled 60
    pages, glued their text together and lost the page number entirely, so 94 %
    of the file was never read and no position could be traced back to a page.
    Making the page a row gives three things at once: a resumable cursor (the
    status column IS the checkpoint), a real page number for every entry, and a
    rendered image to show the user and to crop product pictures from.
    """

    __tablename__ = "catalog_pages"
    __table_args__ = (
        UniqueConstraint("document_id", "page_number", name="uq_catalog_pages_document_page"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)  # 1-based
    width_pt: Mapped[float | None] = mapped_column(Float)
    height_pt: Mapped[float | None] = mapped_column(Float)

    image_path: Mapped[str | None] = mapped_column(String(1000))
    image_width: Mapped[int | None] = mapped_column(Integer)
    image_height: Mapped[int | None] = mapped_column(Integer)
    thumb_path: Mapped[str | None] = mapped_column(String(1000))

    # pending → rendering → rendered → parsing → parsed | skipped | failed
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    skip_reason: Mapped[str | None] = mapped_column(String(50))
    # "cover" | "toc" | "blank" | "no_product_signals"
    text_source: Mapped[str | None] = mapped_column(String(10))  # "text" | "ocr" | "none"
    text_chars: Mapped[int | None] = mapped_column(Integer)
    # The page's own text, so "найди это в каталоге" can land on a page even
    # when the words never became a position (a heading, a note, a table
    # header). The parser read it anyway and used to discard it.
    text: Mapped[str | None] = mapped_column(Text)
    entries_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Image candidates found on the page: [{k, bbox, path, thumb_path, w, h, ...}].
    # JSON rather than a child table because the page is the unit of idempotency:
    # rewriting one column is safer on re-run than DELETE+INSERT of child rows.
    images: Mapped[list | None] = mapped_column(JSON)
    run_id: Mapped[str | None] = mapped_column(String(36), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)


class DrawingViewSection(UUIDPrimaryKey, TimestampMixin, Base):
    """Segmented view crop from a multi-view drawing sheet (front/side/top/section/isometric)."""

    __tablename__ = "drawing_view_sections"

    drawing_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=False, index=True
    )
    section_label: Mapped[str | None] = mapped_column(String(20))
    # "A-A", "B-B", "front", "isometric"
    section_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # "front" | "side" | "top" | "section" | "isometric" | "detail"
    bbox_on_sheet: Mapped[dict | None] = mapped_column(JSON)
    # {x, y, w, h} in pixels on the full drawing sheet image
    image_path: Mapped[str | None] = mapped_column(String(1000))
    # MinIO path for the cropped view image
    cutting_plane_label: Mapped[str | None] = mapped_column(String(20))
    cutting_plane_coords: Mapped[dict | None] = mapped_column(JSON)
    # {x1, y1, x2, y2} coordinates of the cutting plane line on the sheet
    page_number: Mapped[int | None] = mapped_column(Integer)
    # For multi-page PDFs: which page this view comes from (1-based)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)

    drawing: Mapped["Drawing"] = relationship(foreign_keys=[drawing_id])


class DrawingAssemblyBOM(UUIDPrimaryKey, TimestampMixin, Base):
    """Bill of Materials extracted from assembly drawings (ГОСТ BOM table + balloon detection)."""

    __tablename__ = "drawing_assembly_boms"

    drawing_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=False, index=True
    )
    item_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # Position number (matches balloon numbers on the drawing)
    designation: Mapped[str] = mapped_column(String(500), nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(20))
    material: Mapped[str | None] = mapped_column(String(300))
    drawing_number: Mapped[str | None] = mapped_column(String(200))
    # Reference to child part drawing number
    note: Mapped[str | None] = mapped_column(Text)
    balloon_coords: Mapped[list | None] = mapped_column(JSON)
    # [{x, y, radius}] — detected balloon positions on the drawing sheet
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    drawing: Mapped["Drawing"] = relationship(foreign_keys=[drawing_id])


class DrawingFeatureCorrection(UUIDPrimaryKey, TimestampMixin, Base):
    """User corrections for uncertain VLM feature predictions. Used for few-shot learning."""

    __tablename__ = "drawing_feature_corrections"
    __table_args__ = (Index("ix_dfc_drawing_type_corrected", "drawing_type", "corrected_type"),)

    drawing_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("drawings.id"), nullable=False, index=True
    )
    feature_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("drawing_features.id", ondelete="SET NULL"), nullable=True
    )
    original_type: Mapped[str] = mapped_column(String(100), nullable=False)
    corrected_type: Mapped[str] = mapped_column(String(100), nullable=False)
    original_name: Mapped[str] = mapped_column(String(300), nullable=False)
    corrected_name: Mapped[str | None] = mapped_column(String(300))
    confidence_at_correction: Mapped[float] = mapped_column(Float, nullable=False)
    drawing_type: Mapped[str] = mapped_column(String(50), nullable=False)
    source_view: Mapped[str | None] = mapped_column(String(50))
    context_json: Mapped[dict | None] = mapped_column(JSON)
    corrected_by: Mapped[str] = mapped_column(String(100), nullable=False)
    used_as_few_shot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)

    drawing: Mapped["Drawing"] = relationship(foreign_keys=[drawing_id])
    feature: Mapped["DrawingFeature | None"] = relationship(foreign_keys=[feature_id])


# ── Mailbox / Email Templates ─────────────────────────────────────────────────


class MailboxConfig(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "mailbox_configs"

    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(200))

    # IMAP
    imap_host: Mapped[str] = mapped_column(String(500), nullable=False)
    imap_port: Mapped[int] = mapped_column(Integer, default=993, nullable=False)
    imap_user: Mapped[str] = mapped_column(String(500), nullable=False)
    imap_password_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    imap_ssl: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    imap_folder: Mapped[str] = mapped_column(String(100), default="INBOX", nullable=False)

    # SMTP (optional)
    smtp_host: Mapped[str | None] = mapped_column(String(500))
    smtp_port: Mapped[int | None] = mapped_column(Integer, default=587)
    smtp_user: Mapped[str | None] = mapped_column(String(500))
    smtp_password_encrypted: Mapped[str | None] = mapped_column(Text)
    smtp_use_tls: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    smtp_from_address: Mapped[str | None] = mapped_column(String(500))
    smtp_from_name: Mapped[str | None] = mapped_column(String(200))

    # Routing
    default_doc_type: Mapped[str | None] = mapped_column(String(50))
    assigned_role: Mapped[str | None] = mapped_column(String(50))
    # Only for assigned_role="agent_ingress": who may command the agent by mail.
    # Empty/None = every active user of this system (matched by their address);
    # entries may be a full address or a bare domain. Without this, knowing the
    # address was enough to give the agent instructions.
    ingress_allowed_senders: Mapped[list | None] = mapped_column(JSON)
    # Ф6.1 — the mailbox's own automation policy.
    #
    # auto_process_attachments: send attachments of this mailbox straight to
    # recognition. This is what makes "счёт пришёл письмом → он в системе" work
    # at all; before Ф6.1 nothing queued extraction from the IMAP path, so an
    # invoice sat as an un-parsed Document forever unless a filter rule
    # happened to say run_extraction.
    #
    # auto_approve_invoices: let a confidently extracted invoice go all the way
    # to approved without a human. Deliberately OFF by default — the product
    # decision for mail is "auto up to Needs Review". Manual uploads keep using
    # the global auto_verify setting; this only overrides for e-mail.
    auto_process_attachments: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    auto_approve_invoices: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Ф6.4 — how much the agent may do with this mailbox's mail:
    #   "off"      — nothing (default for a personal mailbox without consent);
    #   "classify" — understand and label, no side effects;
    #   "full"     — also prepare drafts, link invoices, notify the responsible.
    # Never sends anything: outbound stays behind the approval gate.
    agent_triage_mode: Mapped[str] = mapped_column(String(20), default="classify", nullable=False)

    # Ф9 — per-mailbox overrides of the global mail policy. NULL = inherit
    # MailServerConfig, so a mailbox that never had an opinion keeps behaving
    # exactly as before. A single global switch made "автоответы для ящика
    # рекламаций" and "никаких автоответов из личной почты" the same setting.
    auto_send_enabled: Mapped[bool | None] = mapped_column(Boolean)
    auto_send_max_per_day: Mapped[int | None] = mapped_column(Integer)
    max_attachment_mb: Mapped[int | None] = mapped_column(Integer)

    # Ф8 — retention for the LETTERS themselves, not just attachment bytes.
    # 0 = keep forever, which stays the default: silently deleting a company's
    # correspondence is worse than storing it. Turning it on for a personal
    # mailbox is the owner's call; for a shared one, an admin's.
    body_retention_days: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0"
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_error: Mapped[str | None] = mapped_column(Text)

    # Personal mailboxes (owner_sub set, mailbox_type="personal") belong to one
    # user (admin view: backend/app/api/admin.py) and are swept by the same
    # triage sweep as shared/integration mailboxes (procurement/accounting/…).
    owner_sub: Mapped[str | None] = mapped_column(String(255), index=True)
    mailbox_type: Mapped[str] = mapped_column(String(20), default="shared", nullable=False)
    # Consent switch: may the agent read this mailbox? Shared mailboxes are swept
    # by definition; a personal one only after its owner opts in (/settings).
    sweep_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # IMAP UID watermark for mailboxes polled with BODY.PEEK (personal ones),
    # where marking \Seen would steal the owner's unread state.
    last_seen_uid: Mapped[int | None] = mapped_column(Integer)
    quota_mb: Mapped[int] = mapped_column(Integer, default=1024, nullable=False)

    # Auth method for both IMAP and SMTP on this mailbox: "password" (plain or
    # provider app-password, stored in *_password_encrypted above) or "oauth2"
    # (Gmail/Microsoft 365 no longer accept the account password for IMAP/SMTP
    # in most setups — see app/domain/oauth_mail.py + app/domain/mailbox_presets.py).
    auth_method: Mapped[str] = mapped_column(String(20), default="password", nullable=False)
    oauth_provider: Mapped[str | None] = mapped_column(String(20))  # "google" | "microsoft"
    oauth_refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    oauth_access_token_encrypted: Mapped[str | None] = mapped_column(Text)
    oauth_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    oauth_scope: Mapped[str | None] = mapped_column(String(500))
    # The address Google/Microsoft reported during consent — shown in the UI
    # even before imap_user/smtp_user are filled in from it.
    oauth_email: Mapped[str | None] = mapped_column(String(500))


class OAuthAppConfig(UUIDPrimaryKey, TimestampMixin, Base):
    """One row per OAuth provider ("google", "microsoft") — the app-level

    Client ID/Secret an admin registers once in that provider's developer
    console (see /admin/integrations). Individual mailboxes then each run
    their own consent flow against this app to get their own refresh token —
    the app credentials are shared, the resulting tokens are not.
    """

    __tablename__ = "oauth_app_configs"

    provider: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    client_id: Mapped[str | None] = mapped_column(String(500))
    client_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    # Must match, byte-for-byte, the redirect URI registered with the provider.
    redirect_uri: Mapped[str | None] = mapped_column(String(500))
    updated_by: Mapped[str | None] = mapped_column(String(100))


class MailServerConfig(UUIDPrimaryKey, TimestampMixin, Base):
    """Singleton mail settings: company domain, webmail link and mail policies.

    Read/written by backend/app/api/admin.py (domain, webmail) and
    backend/app/api/email.py (policies).
    """

    __tablename__ = "mail_server_config"

    singleton_key: Mapped[str] = mapped_column(
        String(50), default="default", unique=True, nullable=False
    )
    mail_domain: Mapped[str | None] = mapped_column(String(255))
    webmail_url: Mapped[str | None] = mapped_column(String(500))
    # Protected policy: may email filter rules send without a human? (admin-only)
    auto_send_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_max_per_day: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    attachment_retention_days: Mapped[int] = mapped_column(Integer, default=180, nullable=False)
    # Per-file cap for outbound attachments, MB. Enforced while streaming the
    # upload (never after buffering the whole file) and again on the total size
    # of one message before it is handed to SMTP.
    max_attachment_mb: Mapped[int] = mapped_column(Integer, default=25, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(100))


class UserNotificationSettings(TimestampMixin, Base):
    """Тихие часы и ежедневная сводка — одна строка на пользователя.

    Категории уведомлений (UserNotificationPref) отвечают на вопрос «о чём
    сообщать», а этот вопрос другой: «когда» и «поштучно или сводкой». Без
    него на производстве поток пингов выключают целиком — вместе с тем, ради
    чего его заводили.
    """

    __tablename__ = "user_notification_settings"

    user_sub: Mapped[str] = mapped_column(String(255), primary_key=True)
    #: Окно тишины в местном времени: 22 → 8 означает «с 22:00 до 08:00».
    quiet_from_hour: Mapped[int | None] = mapped_column(Integer)
    quiet_to_hour: Mapped[int | None] = mapped_column(Integer)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    digest_hour: Mapped[int] = mapped_column(Integer, default=9, nullable=False)
    last_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Часы выше — местные для пользователя. Сама зона живёт в профиле
    #: (``users.timezone``): это его свойство, а не настройка уведомлений, и
    #: по нему же показываются все даты в интерфейсе.


class UserNotificationPref(UUIDPrimaryKey, TimestampMixin, Base):
    """Per-user, per-type notification preferences.

    These used to live only in the browser's localStorage
    (frontend/app/settings/notifications/page.tsx), so the server never knew
    about them: a user who switched a category off still got a phone push for
    it, and there was no way to keep private mail off a lock screen at all.

    ``private_preview`` hides sender and subject from the PUSH payload only —
    the in-app notification, which is behind the session, keeps them.
    """

    __tablename__ = "user_notification_prefs"
    __table_args__ = (UniqueConstraint("user_sub", "type", name="uq_user_notification_pref"),)

    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    in_app: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    push: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    private_preview: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class EmailTemplateCategory(str, enum.Enum):
    payment = "payment"
    inquiry = "inquiry"
    confirmation = "confirmation"
    reminder = "reminder"
    request = "request"
    custom = "custom"


class EmailTemplateDB(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "email_templates"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    category: Mapped[EmailTemplateCategory] = mapped_column(
        Enum(EmailTemplateCategory), default=EmailTemplateCategory.custom, nullable=False
    )
    language: Mapped[str] = mapped_column(String(10), default="ru", nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    body_text: Mapped[str | None] = mapped_column(Text)
    variables: Mapped[list | None] = mapped_column(JSON)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    source_email_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("email_messages.id"), nullable=True
    )
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str | None] = mapped_column(String(100))


# ── Message Ratings ─────────────────────────────────────────────────────────


class MessageRating(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "message_ratings"

    session_id: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    message_id: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # +1 = thumbs up, -1 = thumbs down
    tools_used: Mapped[list | None] = mapped_column(JSON)
    # list of skill/tool names used in the rated turn
    comment: Mapped[str | None] = mapped_column(String(500))


# ── Organization, Users & API Keys ────────────────────────────────────────────


class Department(UUIDPrimaryKey, TimestampMixin, Base):
    """Organizational unit. Supports a tree via self-referencing parent_id."""

    __tablename__ = "departments"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("departments.id"), nullable=True, index=True
    )


class User(UUIDPrimaryKey, TimestampMixin, Base):
    """Persisted user record — synced from JWT claims on each login."""

    __tablename__ = "users"

    sub: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    preferred_username: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="viewer")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    preferences: Mapped[dict | None] = mapped_column(JSON)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Per-user section access: explicit allowlist of workspace section keys
    # (see app.domain.sections). NULL/absent → the user sees only base sections.
    # Admins bypass this entirely. Managed by admins via /api/admin/users/*.
    section_access: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # Organization placement (all nullable for backward compatibility).
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("departments.id"), nullable=True, index=True
    )
    # Direct manager, referenced by their `sub` (not a hard FK — managers may be
    # provisioned after their reports, and sub is the stable cross-system identity).
    manager_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    title: Mapped[str | None] = mapped_column(String(150), nullable=True)

    #: IANA-зона («Europe/Moscow»). Одна на человека: по ней считаются тихие
    #: часы и час сводки и по ней же интерфейс показывает даты. NULL — время
    #: сервера, как было до появления поля.
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ApiKey(UUIDPrimaryKey, TimestampMixin, Base):
    """Service-account API keys (SHA-256 of raw key stored, raw key shown once)."""

    __tablename__ = "api_keys"

    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    scopes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── Team Rooms (Chat) ─────────────────────────────────────────────────────────


class RoomType(str, enum.Enum):
    direct = "direct"  # 1-on-1 DM (auto-created on first interaction)
    group = "group"  # user-created group channel
    system = "system"  # system notifications channel (read-only for members)


class Room(UUIDPrimaryKey, TimestampMixin, Base):
    """Team chat room — direct message or group channel."""

    __tablename__ = "rooms"

    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    type: Mapped[RoomType] = mapped_column(String(20), nullable=False, default=RoomType.group)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    members: Mapped[list["RoomMember"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )
    messages: Mapped[list["RoomMessage"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )


class RoomMember(Base):
    """Membership record — links a user to a room."""

    __tablename__ = "room_members"

    room_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("rooms.id"), nullable=False)
    user_sub: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="member"
    )  # owner | member
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    room: Mapped["Room"] = relationship(back_populates="members")

    from sqlalchemy import PrimaryKeyConstraint

    __table_args__ = (PrimaryKeyConstraint("room_id", "user_sub"),)


class RoomMessage(UUIDPrimaryKey, Base):
    """Single message in a room — text, file, action card, or system event."""

    __tablename__ = "room_messages"

    room_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("rooms.id"), nullable=False, index=True
    )
    sender_sub: Mapped[str] = mapped_column(String(255), nullable=False)  # user sub or "sveta"
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    content_type: Mapped[str] = mapped_column(String(20), nullable=False, default="text")
    # text | file | action | system
    reply_to_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("room_messages.id"), nullable=True
    )
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON)
    # For action messages: {entity_type, entity_id, action, approval_id, ...}
    is_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    room: Mapped["Room"] = relationship(back_populates="messages")
    attachments: Mapped[list["RoomMessageAttachment"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )


class RoomMessageAttachment(UUIDPrimaryKey, Base):
    """File attachment on a room message."""

    __tablename__ = "room_message_attachments"

    message_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("room_messages.id"), nullable=False, index=True
    )
    file_name: Mapped[str] = mapped_column(String(500), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1000), nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True
    )
    thumbnail_key: Mapped[str | None] = mapped_column(String(1000))
    ingest_job_id: Mapped[str | None] = mapped_column(
        String(200)
    )  # Celery task ID after OCR dispatch
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    message: Mapped["RoomMessage"] = relationship(back_populates="attachments")


# ── Notifications ─────────────────────────────────────────────────────────────


class NotificationType(str, enum.Enum):
    approval_assigned = "approval_assigned"
    approval_decided = "approval_decided"
    mention = "mention"
    document_ready = "document_ready"
    handover = "handover"
    comment_reply = "comment_reply"
    anomaly_detected = "anomaly_detected"
    email_received = "email_received"
    system = "system"


class Notification(UUIDPrimaryKey, Base):
    """In-app notification for a specific user."""

    __tablename__ = "notifications"

    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    type: Mapped[NotificationType] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    action_url: Mapped[str | None] = mapped_column(String(500))
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    # Celery task name that created this notification (e.g.
    # "proactive.check_due_dates"), set only by the proactive beat tasks that
    # target a specific user. NULL for approvals/mentions/system notifications
    # and for the proactive tasks that broadcast org-wide (critical anomalies,
    # morning briefing, duplicate invoices) rather than notify one person —
    # those don't have a single recipient to calibrate against and are out of
    # scope for ProactiveTaskFeedback. See ProactiveTaskFeedback.beat_task_name.
    source_task: Mapped[str | None] = mapped_column(String(120), index=True)


class ProactiveTaskFeedback(UUIDPrimaryKey, TimestampMixin, Base):
    """A user's reaction (accept/dismiss/snooze) to one proactive notification.

    Feeds `app.domain.proactive_feedback.get_proactive_task_acceptance_rate`,
    which calibrates whether a given proactive beat task (due-date reminders,
    stale-approval nudges, ...) is actually wanted — see
    AGENT_AUTONOMY_ROADMAP.md Фаза 0.B. Only the proactive tasks that create a
    per-user Notification (source_task set) can be calibrated this way; the
    broadcast-style proactive tasks have no single recipient and are
    intentionally out of scope (documented on Notification.source_task).
    """

    __tablename__ = "proactive_task_feedback"

    beat_task_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("notifications.id", ondelete="SET NULL"), index=True
    )
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(GUID())
    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(20), nullable=False)  # accepted|dismissed|snoozed
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceRegistration(UUIDPrimaryKey, TimestampMixin, Base):
    """A mobile device subscription for push notifications (self-hosted ntfy/UnifiedPush).

    No document content is ever sent through the push channel — only a per-device
    random topic is stored, and pushes carry title/type/action_url/id only.
    """

    __tablename__ = "device_registrations"

    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # Per-device random ntfy topic (the secret); the device subscribes to it.
    ntfy_topic: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    # Optional full UnifiedPush endpoint URL (when a distributor is used instead of a bare topic).
    ntfy_endpoint: Mapped[str | None] = mapped_column(String(1000))
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="android")
    app_version: Mapped[str | None] = mapped_column(String(50))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceUnlockCredential(UUIDPrimaryKey, TimestampMixin, Base):
    """A durable per-device quick-login credential (fingerprint/PIN unlock).

    The device keeps an opaque random secret behind the OS biometric keystore
    (or PIN-encrypted in app storage) and presents it on launch to re-mint a
    fresh session without re-entering the password. Only a SHA-256 hash of the
    secret is stored server-side, so the row alone cannot log anyone in;
    revoking (or deleting) it immediately kills the device's quick-login.
    """

    __tablename__ = "device_unlock_credentials"

    # Public handle sent alongside the secret on redeem (not itself sensitive).
    handle: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    secret_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    # "biometric" | "pin" — how the device protects the secret (informational).
    method: Mapped[str] = mapped_column(String(20), nullable=False, default="biometric")
    label: Mapped[str | None] = mapped_column(String(120))
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="android")
    app_version: Mapped[str | None] = mapped_column(String(50))
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── Work Cases (Cockpit) ──────────────────────────────────────────────────────


class WorkCase(UUIDPrimaryKey, TimestampMixin, Base):
    """A work unit grouping documents, approvals, and audit for a technologist/accountant."""

    __tablename__ = "work_cases"

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    customer: Mapped[str | None] = mapped_column(String(300))
    task_description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", index=True)
    created_by: Mapped[str] = mapped_column(String(100), nullable=False, default="system")
    # Owning department for visibility (created_by acts as the owner_sub).
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("departments.id"), nullable=True, index=True
    )

    documents: Mapped[list["CaseDocument"]] = relationship(
        back_populates="case", cascade="all, delete-orphan"
    )


class CaseMember(UUIDPrimaryKey, Base):
    """Membership of a user in a work case — enables multi-user collaboration."""

    __tablename__ = "case_members"
    __table_args__ = (UniqueConstraint("case_id", "user_sub", name="uq_case_member"),)

    case_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_cases.id"), nullable=False, index=True
    )
    user_sub: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="collaborator"
    )  # owner | collaborator | watcher
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    added_by: Mapped[str | None] = mapped_column(String(255))


class CaseDocument(UUIDPrimaryKey, Base):
    """Join table: WorkCase ↔ Document."""

    __tablename__ = "case_documents"
    __table_args__ = (UniqueConstraint("case_id", "document_id", name="uq_case_document"),)

    case_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_cases.id"), nullable=False, index=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=False, index=True
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    added_by: Mapped[str | None] = mapped_column(String(100))

    case: Mapped["WorkCase"] = relationship(back_populates="documents")
    document: Mapped["Document"] = relationship()


# ── Agent Scenario Trace ───────────────────────────────────────────────────────


class ScenarioTrace(UUIDPrimaryKey, Base):
    """Records each scenario execution for observability and debugging."""

    __tablename__ = "scenario_traces"

    scenario_name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="running", index=True)
    trigger: Mapped[dict | None] = mapped_column(JSON)
    steps_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    steps_done: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    step_traces: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    triggered_by: Mapped[str] = mapped_column(String(100), default="system", nullable=False)


# ── AI Provider Instances ──────────────────────────────────────────────────────


class ProviderInstance(UUIDPrimaryKey, TimestampMixin, Base):
    """A single AI provider endpoint (node).

    Multiple rows may share the same ``kind`` — e.g. an Ollama server on the
    local host and another on a GPU box across the LAN. Cloud providers
    (anthropic/openrouter/…) store their API key encrypted in
    ``api_key_encrypted``. The static YAML registry (``model_registry.yaml``)
    provides defaults; these rows override/extend it and are editable in the UI.
    """

    __tablename__ = "provider_instances"
    __table_args__ = (
        UniqueConstraint("name", name="uq_provider_instances_name"),
        Index("ix_provider_instances_kind", "kind"),
    )

    kind: Mapped[str] = mapped_column(String(50), nullable=False)  # ProviderKind value
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(500))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_local: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    # "api_key" or "oauth" (signed in through the provider's site, see
    # app/ai/provider_oauth.py); oauth_encrypted holds the Fernet-encrypted
    # token state.
    auth_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="api_key", server_default="api_key"
    )
    oauth_encrypted: Mapped[str | None] = mapped_column(Text)
    extra: Mapped[dict | None] = mapped_column(JSON)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_error: Mapped[str | None] = mapped_column(Text)


class ModelCatalogRuntimeEntry(UUIDPrimaryKey, TimestampMixin, Base):
    """Runtime-discovered model catalog entries persisted outside Redis."""

    __tablename__ = "model_catalog_runtime_entries"
    __table_args__ = (
        UniqueConstraint("model_key", name="uq_model_catalog_runtime_entries_key"),
        Index("ix_model_catalog_runtime_entries_provider", "provider"),
    )

    model_key: Mapped[str] = mapped_column(String(240), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_model: Mapped[str] = mapped_column(String(500), nullable=False)
    capability: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source: Mapped[str] = mapped_column(String(50), nullable=False, default="discovered")
    verification_status: Mapped[str] = mapped_column(
        String(40), nullable=False, default="discovered"
    )


class StrataCatalogSnapshot(UUIDPrimaryKey, TimestampMixin, Base):
    """Validated official Strata model catalog tied to an installed image."""

    __tablename__ = "strata_catalog_snapshots"
    __table_args__ = (
        Index("ix_strata_catalog_snapshots_source_revision", "source_revision"),
        Index("ix_strata_catalog_snapshots_fetched_at", "fetched_at"),
    )

    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    source_revision: Mapped[str] = mapped_column(String(500), nullable=False)
    feed_revision: Mapped[str | None] = mapped_column(String(120))
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ModelRuntimeOverride(UUIDPrimaryKey, TimestampMixin, Base):
    """Per-model runtime overrides that used to live only in Redis."""

    __tablename__ = "model_runtime_overrides"
    __table_args__ = (
        UniqueConstraint("model_key", name="uq_model_runtime_overrides_key"),
        Index("ix_model_runtime_overrides_status", "verification_status"),
    )

    model_key: Mapped[str] = mapped_column(String(240), nullable=False)
    thinking_enabled: Mapped[bool | None] = mapped_column(Boolean)
    thinking_level: Mapped[str | None] = mapped_column(String(10))
    # Determined reasoning-effort levels for this model (live differential
    # probe or manual curation) — the sole source of truth for whether a
    # level has ever been DETERMINED, curated or not: NULL = never
    # determined via this override path (defer to catalog/derivation);
    # [] = determined, no support; ["low",...] = determined, supported.
    # This is what lets a probe result apply to a model_registry.yaml
    # entry too, unlike model_catalog_runtime_entries (which YAML always
    # wins over via setdefault).
    thinking_levels: Mapped[list | None] = mapped_column(JSON)
    preferred_instance: Mapped[str | None] = mapped_column(String(150))
    # Возможности, установленные ЖИВОЙ пробой: {"modalities": [...],
    # "supports_structured_output": bool, "checked_at": "YYYY-MM-DD"}.
    # Отдельно от model_catalog_runtime_entries по той же причине, что и
    # thinking_levels: тот оверлей применяется через setdefault и запись из
    # model_registry.yaml исправить не может.
    capabilities: Mapped[dict | None] = mapped_column(JSON)
    capabilities_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verification_status: Mapped[str] = mapped_column(
        String(40), nullable=False, default="discovered"
    )
    notes: Mapped[str | None] = mapped_column(Text)


class TaskRoutingOverride(UUIDPrimaryKey, TimestampMixin, Base):
    """Durable mirror of a per-task routing override (else Redis-only → resets)."""

    __tablename__ = "task_routing_overrides"
    __table_args__ = (UniqueConstraint("task", name="uq_task_routing_overrides_task"),)

    task: Mapped[str] = mapped_column(String(80), nullable=False)
    routing: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class AgentConfigStore(UUIDPrimaryKey, TimestampMixin, Base):
    """Durable mirror of the builtin agent config (orchestrator/worker/fast/…)."""

    __tablename__ = "agent_config_store"
    __table_args__ = (UniqueConstraint("singleton_key", name="uq_agent_config_store_singleton"),)

    singleton_key: Mapped[str] = mapped_column(String(50), default="default", nullable=False)
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ModelAssignmentRevision(UUIDPrimaryKey, TimestampMixin, Base):
    """Auditable assignment revision for model slot changes."""

    __tablename__ = "model_assignment_revisions"
    __table_args__ = (
        Index("ix_model_assignment_revisions_created_at", "created_at"),
        Index("ix_model_assignment_revisions_created_by", "created_by"),
    )

    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="system")
    before_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    after_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    diff: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    warnings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


# ── Image studio (ComfyUI generation/editing) ────────────────────────────────


class ImageGenStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    cancelled = "cancelled"
    done = "done"
    failed = "failed"


class StudioJobStatus(str, enum.Enum):
    queued = "queued"
    waiting_resource = "waiting_resource"
    running = "running"
    cancel_requested = "cancel_requested"
    cancelled = "cancelled"
    done = "done"
    failed = "failed"


class StudioJobKind(str, enum.Enum):
    image_generation = "image_generation"
    lora_training = "lora_training"


class ComfyWorkflow(UUIDPrimaryKey, TimestampMixin, Base):
    """Editable ComfyUI workflow template (the studio's workflow library).

    ``graph`` is the ComfyUI API-format JSON; ``inject_map`` maps logical keys
    (prompt/negative/image/mask/seed/width/height) to ``{node, input}`` targets so
    the engine can inject user values without the user touching the raw graph.
    Builtins are seeded from ``aiagent/config/comfyui_workflows/`` and may be
    duplicated/edited by users; user rows have ``is_builtin=False``.
    """

    __tablename__ = "comfyui_workflows"
    __table_args__ = (Index("ix_comfyui_workflows_category", "category"),)

    key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(60), nullable=False, default="edit")
    # edit | generate | inpaint | outpaint | process | compose
    operation: Mapped[str] = mapped_column(String(60), nullable=False, default="edit")
    graph: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    inject_map: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    params_schema: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    thumbnail_path: Mapped[str | None] = mapped_column(String(1000))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # Base-model family the graph is built for (qwen | flux2): a LoRA trained
    # on one family silently produces garbage when loaded into the other's
    # graph, so make-workflow matches on this.
    base_family: Mapped[str] = mapped_column(String(30), nullable=False, default="qwen")


class ImageGeneration(UUIDPrimaryKey, TimestampMixin, Base):
    """One generation/edit job + its result (draft-first version node).

    ``parent_id`` chains iterations (edit-of-result); ``accepted`` marks a draft
    the human kept. Files (sources, mask, result, thumbnail) live in MinIO and
    are referenced by storage path.
    """

    __tablename__ = "image_generations"
    __table_args__ = (Index("ix_image_generations_owner_status", "owner_sub", "status"),)

    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    operation: Mapped[str] = mapped_column(String(60), nullable=False, default="edit")
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("comfyui_workflows.id"), nullable=True
    )
    status: Mapped[ImageGenStatus] = mapped_column(
        Enum(ImageGenStatus), default=ImageGenStatus.queued, nullable=False, index=True
    )
    prompt: Mapped[str | None] = mapped_column(Text)
    negative_prompt: Mapped[str | None] = mapped_column(Text)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source_image_paths: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    mask_path: Mapped[str | None] = mapped_column(String(1000))
    result_path: Mapped[str | None] = mapped_column(String(1000))
    thumbnail_path: Mapped[str | None] = mapped_column(String(1000))
    comfyui_prompt_id: Mapped[str | None] = mapped_column(String(200))
    celery_task_id: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("image_generations.id"), nullable=True, index=True
    )
    accepted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    accepted_by: Mapped[str | None] = mapped_column(String(255))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_revision: Mapped[int | None] = mapped_column(Integer)
    quality_rating: Mapped[int | None] = mapped_column(SmallInteger)
    issue_tags: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    review_notes: Mapped[str | None] = mapped_column(Text)
    workflow_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("documents.id"), nullable=True, index=True
    )
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_cases.id"), nullable=True, index=True
    )


class CadIrRevision(UUIDPrimaryKey, TimestampMixin, Base):
    """One revision of a generation's CAD IR (engineering intermediate format).

    The IR JSON itself lives in MinIO (``ir_path``) — on large sheets it is
    megabytes. Every human/agent edit produces a new revision; renders
    (PNG/SVG/DXF) are regenerated deterministically from the referenced IR.
    """

    __tablename__ = "cad_ir_revisions"
    __table_args__ = (
        Index("ix_cad_ir_revisions_gen_rev", "generation_id", "revision", unique=True),
    )

    generation_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("image_generations.id"), nullable=False, index=True
    )
    engineering_graph_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("engineering_graph_revisions.id"), nullable=True, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ir_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(255))
    # auto — recognition pipeline; review — confirm/fix of recognized entities;
    # editor — manual drafting operations
    origin: Mapped[str] = mapped_column(String(30), nullable=False, default="auto")
    # counters + validation summary (entity counts, codes, coverage)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    ir_sha256: Mapped[str | None] = mapped_column(String(64))
    artifact_hashes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    approved_by: Mapped[str | None] = mapped_column(String(255))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CadElementRecord(UUIDPrimaryKey, TimestampMixin, Base):
    """Queryable, lossless DB projection of one entity from a CAD IR revision."""

    __tablename__ = "cad_element_records"
    __table_args__ = (
        Index(
            "ix_cad_element_records_revision_element",
            "cad_ir_revision_id",
            "element_id",
            unique=True,
        ),
    )

    cad_ir_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("cad_ir_revisions.id"), nullable=False, index=True
    )
    element_id: Mapped[str] = mapped_column(String(255), nullable=False)
    element_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    assurance: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_region: Mapped[dict | None] = mapped_column(JSON)
    evidence: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class CadRelationRecord(UUIDPrimaryKey, TimestampMixin, Base):
    """Normalized view/feature/dimension relation derived from a CAD revision."""

    __tablename__ = "cad_relation_records"
    __table_args__ = (
        Index(
            "ix_cad_relation_records_revision_relation",
            "cad_ir_revision_id",
            "relation_id",
            unique=True,
        ),
    )

    cad_ir_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("cad_ir_revisions.id"), nullable=False, index=True
    )
    relation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    relation_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    source_element_id: Mapped[str | None] = mapped_column(String(255))
    target_element_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    evidence: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class CadCertification(UUIDPrimaryKey, TimestampMixin, Base):
    """Two-person, revision-bound release certificate for exact digitization."""

    __tablename__ = "cad_certifications"

    cad_ir_revision_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("cad_ir_revisions.id"), nullable=False, unique=True, index=True
    )
    profile: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="draft", index=True)
    verification: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    drafter_approved_by: Mapped[str | None] = mapped_column(String(255))
    drafter_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    normcontrol_approved_by: Mapped[str | None] = mapped_column(String(255))
    normcontrol_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manifest_hash: Mapped[str | None] = mapped_column(String(64))


class StudioJob(UUIDPrimaryKey, TimestampMixin, Base):
    """Unified queue ledger for long-running studio work.

    Celery still performs execution, but this table is the product-facing source
    of queue position, ownership, cancellation and mobile push/deeplink state.
    """

    __tablename__ = "studio_jobs"
    __table_args__ = (
        Index("ix_studio_jobs_owner_status", "owner_sub", "status"),
        Index("ix_studio_jobs_resource_status", "resource", "status"),
        Index("ix_studio_jobs_priority_created", "priority", "created_at"),
    )

    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    kind: Mapped[StudioJobKind] = mapped_column(Enum(StudioJobKind), nullable=False, index=True)
    status: Mapped[StudioJobStatus] = mapped_column(
        Enum(StudioJobStatus), default=StudioJobStatus.queued, nullable=False, index=True
    )
    resource: Mapped[str] = mapped_column(String(80), nullable=False, default="comfyui", index=True)
    title: Mapped[str | None] = mapped_column(String(300))
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    generation_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("image_generations.id"), nullable=True, index=True
    )
    lora_run_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("lora_training_runs.id"), nullable=True, index=True
    )
    celery_task_id: Mapped[str | None] = mapped_column(String(200))
    progress: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    meta: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── LoRA training (studio "Обучение LoRA" tab) ──────────────────────────────


class LoraDatasetStatus(str, enum.Enum):
    preparing = "preparing"
    ready = "ready"
    failed = "failed"


class LoraRunStatus(str, enum.Enum):
    pending_approval = "pending_approval"
    queued = "queued"
    running = "running"
    stopping = "stopping"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


class LoraDataset(UUIDPrimaryKey, TimestampMixin, Base):
    """A prepared (control, target, caption) training set for an edit-model
    LoRA. Files live under the shared datasets volume; MinIO keeps preview
    pairs for the UI. ``params`` records the full preparation recipe so the
    dataset is reproducible; ``stats`` is the QA report (pair count, rejects,
    caption model used...)."""

    __tablename__ = "lora_datasets"

    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[LoraDatasetStatus] = mapped_column(
        Enum(LoraDatasetStatus), default=LoraDatasetStatus.preparing, nullable=False, index=True
    )
    preset: Mapped[str] = mapped_column(String(60), nullable=False, default="drawing_cleanup")
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source_paths: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    dataset_dir: Mapped[str | None] = mapped_column(String(1000))
    stats: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    preview_paths: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    celery_task_id: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)


class LoraTrainingRun(UUIDPrimaryKey, TimestampMixin, Base):
    """One training job over a LoraDataset, executed in the dedicated trainer
    container. Queued immediately on creation (the ``lora.train`` approval
    gate was removed 2026-07-05 by user decision — the panel shows a
    confirmation dialog instead; ``pending_approval`` stays in the enum for
    pre-existing rows). ``progress`` is updated live by the training task
    (step/total/loss/eta/samples); ``checkpoints`` lists saved LoRA files."""

    __tablename__ = "lora_training_runs"

    owner_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("lora_datasets.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[LoraRunStatus] = mapped_column(
        Enum(LoraRunStatus), default=LoraRunStatus.queued, nullable=False, index=True
    )
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Family of config["base_model"] (qwen | flux2), denormalized so deploy/
    # make-workflow can match ComfyUI workflows without the catalog.
    base_family: Mapped[str] = mapped_column(String(30), nullable=False, default="qwen")
    progress: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    checkpoints: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    sample_paths: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # MinIO paths of the control images the validation samples are generated
    # from — the UI shows them as the first column of the evolution grid.
    control_paths: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    output_dir: Mapped[str | None] = mapped_column(String(1000))
    container_id: Mapped[str | None] = mapped_column(String(200))
    celery_task_id: Mapped[str | None] = mapped_column(String(200))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


from app.db.fk_indexes import ensure_foreign_key_indexes

ensure_foreign_key_indexes(Base.metadata)
