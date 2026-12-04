"""Index all unindexed foreign keys and add partial work-dispatch indexes.

Revision ID: 20261203_0001
Revises: 20261122_0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect as sa_inspect

revision = "20261203_0001"
down_revision = "20261122_0001"
branch_labels = None
depends_on = None

# 51 foreign-key columns missing leading indexes on live databases (DB-01).
FK_INDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("action_receipts", "attempt_id"),
    ("agent_outbox", "destination_binding_id"),
    ("agent_tasks", "team_id"),
    ("approvals", "chain_root_id"),
    ("bom_lines", "canonical_item_id"),
    ("bom_lines", "norm_card_id"),
    ("boms", "document_id"),
    ("boms", "source_bom_id"),
    ("chat_logical_actions", "attempt_id"),
    ("collection_items", "collection_id"),
    ("comments", "parent_id"),
    ("document_extractions", "document_id"),
    ("document_links", "document_id"),
    ("document_versions", "document_id"),
    ("draft_actions", "approval_id"),
    ("drawing_feature_corrections", "feature_id"),
    ("durable_chat_runs", "result_message_id"),
    ("durable_chat_runs", "source_binding_id"),
    ("durable_chat_runs", "user_message_id"),
    ("email_auto_replies", "draft_id"),
    ("email_auto_replies", "in_reply_to_message_id"),
    ("email_contacts", "party_id"),
    ("email_messages", "thread_id"),
    ("email_rule_logs", "message_id"),
    ("email_templates", "source_email_id"),
    ("email_threads", "party_id"),
    ("email_triage_results", "work_order_id"),
    ("engineering_change_requests", "applied_revision_id"),
    ("engineering_change_requests", "supersedes_id"),
    ("export_jobs", "approval_id"),
    ("extraction_fields", "extraction_id"),
    ("image_generations", "workflow_id"),
    ("inventory_items", "canonical_item_id"),
    ("invoice_lines", "invoice_id"),
    ("invoices", "buyer_id"),
    ("invoices", "supplier_id"),
    ("price_history_entries", "invoice_id"),
    ("price_history_entries", "supplier_id"),
    ("purchase_requests", "approval_id"),
    ("purchase_requests", "compare_session_id"),
    ("reminders", "calendar_event_id"),
    ("room_message_attachments", "document_id"),
    ("room_messages", "reply_to_id"),
    ("supplier_contracts", "document_id"),
    ("telegram_approval_callbacks", "binding_id"),
    ("verified_commit_decisions", "event_id"),
    ("warehouse_receipt_lines", "inventory_item_id"),
    ("warehouse_receipt_lines", "invoice_line_id"),
    ("warehouse_receipts", "document_id"),
    ("warehouse_receipts", "invoice_id"),
    ("warehouse_receipts", "supplier_id"),
)

# Hot partial indexes for work.dispatch_ready scheduler polling (DB-02).
PARTIAL_DISPATCH_INDEXES: tuple[tuple[str, str, str], ...] = (
    (
        "ix_work_orders_active_dispatch",
        "work_orders",
        "(status, priority DESC, created_at ASC) "
        "WHERE status NOT IN ('completed', 'failed', 'canceled', 'cancelled')",
    ),
    (
        "ix_work_steps_active_dispatch",
        "work_steps",
        "(state, plan_id, work_order_id) "
        "WHERE state IN ('ready', 'running', 'succeeded', 'retry_scheduled')",
    ),
    (
        "ix_work_plans_active_order",
        "work_plans",
        "(work_order_id, id) WHERE status = 'active'",
    ),
)


def fk_index_name(table_name: str, column_name: str) -> str:
    """Return a deterministic PostgreSQL-safe index name (<= 63 chars)."""
    return f"ix_{table_name}_{column_name}"[:63]


def _all_index_names() -> list[str]:
    names = [fk_index_name(table, col) for table, col in FK_INDEX_COLUMNS]
    names.extend(idx_name for idx_name, _, _ in PARTIAL_DISPATCH_INDEXES)
    return names


def upgrade() -> None:
    ctx = op.get_context()
    if ctx.as_sql:
        for table, col in FK_INDEX_COLUMNS:
            idx_name = fk_index_name(table, col)
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({col})"))
        for idx_name, table, definition in PARTIAL_DISPATCH_INDEXES:
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} {definition}"))
        return

    bind = op.get_bind()
    existing_tables = set(sa_inspect(bind).get_table_names())
    if bind.dialect.name == "postgresql":
        with ctx.autocommit_block():
            for table, col in FK_INDEX_COLUMNS:
                if table not in existing_tables:
                    continue
                idx_name = fk_index_name(table, col)
                op.execute(
                    sa.text(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} ON {table} ({col})"
                    )
                )
            for idx_name, table, definition in PARTIAL_DISPATCH_INDEXES:
                if table not in existing_tables:
                    continue
                op.execute(
                    sa.text(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} "
                        f"ON {table} {definition}"
                    )
                )
    else:
        for table, col in FK_INDEX_COLUMNS:
            if table not in existing_tables:
                continue
            idx_name = fk_index_name(table, col)
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({col})"))
        for idx_name, table, definition in PARTIAL_DISPATCH_INDEXES:
            if table not in existing_tables:
                continue
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} {definition}"))


def downgrade() -> None:
    ctx = op.get_context()
    index_names = list(reversed(_all_index_names()))
    if ctx.as_sql:
        for idx_name in index_names:
            op.execute(sa.text(f"DROP INDEX IF EXISTS {idx_name}"))
        return

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with ctx.autocommit_block():
            for idx_name in index_names:
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}"))
    else:
        for idx_name in index_names:
            op.execute(sa.text(f"DROP INDEX IF EXISTS {idx_name}"))
