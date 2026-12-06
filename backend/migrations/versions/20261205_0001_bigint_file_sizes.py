"""Widen file size columns to BigInteger to support multi-GB engineering files.

Revision ID: 20261205_0001
Revises: 20261203_0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect as sa_inspect

revision = "20261205_0001"
down_revision = "20261203_0001"
branch_labels = None
depends_on = None

_TARGETS: tuple[tuple[str, str, bool], ...] = (
    ("documents", "file_size", False),
    ("room_message_attachments", "file_size", False),
    ("work_artifacts", "size_bytes", True),
    ("chat_attachments", "size_bytes", True),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    existing_tables = set(inspector.get_table_names())
    for table, column, nullable in _TARGETS:
        if table not in existing_tables:
            continue
        cols = {c["name"] for c in inspector.get_columns(table)}
        if column not in cols:
            continue
        op.alter_column(
            table,
            column,
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=nullable,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa_inspect(bind)
    existing_tables = set(inspector.get_table_names())
    for table, column, nullable in _TARGETS:
        if table not in existing_tables:
            continue
        cols = {c["name"] for c in inspector.get_columns(table)}
        if column not in cols:
            continue
        op.alter_column(
            table,
            column,
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            existing_nullable=nullable,
        )
