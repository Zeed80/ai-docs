"""Add created_at indexes on image_generations to eliminate 89 MB external disk sorts.

Revision ID: 20261205_0002
Revises: 20261205_0001
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import inspect as sa_inspect

revision = "20261205_0002"
down_revision = "20261205_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    if "image_generations" not in set(inspector.get_table_names()):
        return
    existing = {idx["name"] for idx in inspector.get_indexes("image_generations")}
    if "ix_image_generations_created_at" not in existing:
        op.create_index("ix_image_generations_created_at", "image_generations", ["created_at"])
    if "ix_image_generations_owner_created_at" not in existing:
        op.create_index(
            "ix_image_generations_owner_created_at",
            "image_generations",
            ["owner_sub", "created_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    if "image_generations" not in set(inspector.get_table_names()):
        return
    existing = {idx["name"] for idx in inspector.get_indexes("image_generations")}
    if "ix_image_generations_owner_created_at" in existing:
        op.drop_index("ix_image_generations_owner_created_at", table_name="image_generations")
    if "ix_image_generations_created_at" in existing:
        op.drop_index("ix_image_generations_created_at", table_name="image_generations")
