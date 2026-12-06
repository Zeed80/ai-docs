"""ComfyUI studio, CAD IR revisions/elements, and LoRA training ORM models (ARCH-02)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import GUID, Base, TimestampMixin, UUIDPrimaryKey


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
    __table_args__ = (
        Index("ix_image_generations_owner_status", "owner_sub", "status"),
        Index("ix_image_generations_created_at", "created_at"),
        Index("ix_image_generations_owner_created_at", "owner_sub", "created_at"),
    )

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
