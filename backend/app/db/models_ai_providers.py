"""AI provider instances, runtime model catalog, and routing overrides (ARCH-02)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKey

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
