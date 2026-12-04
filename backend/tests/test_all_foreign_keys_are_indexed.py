"""Contract tests for foreign-key indexing (DB-01) and work-dispatch partial indexes (DB-02)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import models  # noqa: F401
from app.db.base import Base
from app.db.fk_indexes import ensure_foreign_key_indexes

BACKEND_DIR = Path(__file__).resolve().parents[1]
MIGRATION_FILE = (
    BACKEND_DIR
    / "migrations"
    / "versions"
    / "20261203_0001_index_foreign_keys_and_work_dispatch.py"
)


def _alembic_config() -> AlembicConfig:
    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    return cfg


def _load_migration_module():
    spec = importlib.util.spec_from_file_location("mig_20261203_0001", MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_unindexed_fks_in_pg(conn: sa.Connection) -> list[tuple[str, str, list[int]]]:
    fk_rows = conn.execute(
        text(
            """
            SELECT
                cl.relname AS table_name,
                c.conname AS constraint_name,
                c.conkey::int2[] AS conkey
            FROM pg_constraint c
            JOIN pg_class cl ON cl.oid = c.conrelid
            JOIN pg_namespace ns ON ns.oid = cl.relnamespace
            WHERE c.contype = 'f'
              AND ns.nspname = 'public'
            ORDER BY cl.relname, c.conname
            """
        )
    ).all()

    idx_rows = conn.execute(
        text(
            """
            SELECT
                cl.relname AS table_name,
                string_to_array(i.indkey::text, ' ')::int2[] AS indkey,
                i.indnkeyatts AS indnkeyatts
            FROM pg_index i
            JOIN pg_class cl ON cl.oid = i.indrelid
            JOIN pg_namespace ns ON ns.oid = cl.relnamespace
            WHERE ns.nspname = 'public'
              AND i.indisvalid = true
              AND i.indpred IS NULL
            """
        )
    ).all()

    table_indexes: dict[str, list[list[int]]] = {}
    for table_name, indkey, indnkeyatts in idx_rows:
        key_cols = list(indkey[:indnkeyatts])
        table_indexes.setdefault(table_name, []).append(key_cols)

    unindexed: list[tuple[str, str, list[int]]] = []
    for table_name, constraint_name, conkey in fk_rows:
        fk_cols = list(conkey)
        indexes = table_indexes.get(table_name, [])
        if not any(idx_cols[: len(fk_cols)] == fk_cols for idx_cols in indexes):
            unindexed.append((table_name, constraint_name, fk_cols))
    return unindexed


def test_metadata_has_no_unindexed_foreign_keys() -> None:
    # Already applied on app.db.models import; repeated invocation must be a no-op.
    assert ensure_foreign_key_indexes(Base.metadata) == []

    missing: list[tuple[str, tuple[str, ...]]] = []
    for table_name, table in sorted(Base.metadata.tables.items()):
        covered: list[list[str]] = []
        for constraint in table.constraints:
            if isinstance(constraint, (sa.PrimaryKeyConstraint, sa.UniqueConstraint)):
                covered.append([col.name for col in constraint.columns])
        for idx in table.indexes:
            pg_where = idx.dialect_options.get("postgresql", {}).get("where")
            sqlite_where = idx.dialect_options.get("sqlite", {}).get("where")
            if pg_where is not None or sqlite_where is not None:
                continue
            cols = [expr.name for expr in idx.expressions if isinstance(expr, sa.Column)]
            if len(cols) == len(idx.expressions) and cols:
                covered.append(cols)

        for fk in table.foreign_key_constraints:
            fk_cols = [col.name for col in fk.columns]
            if not any(cov[: len(fk_cols)] == fk_cols for cov in covered):
                missing.append((table_name, tuple(fk_cols)))

    assert missing == [], f"Unindexed ForeignKeyConstraints in Base.metadata: {missing}"


def test_alembic_single_head() -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    heads = script.get_heads()
    assert heads == ["20261203_0001"]


@pytest.mark.asyncio
async def test_live_db_has_no_unindexed_foreign_keys(db_session: AsyncSession) -> None:
    fk_rows = (
        await db_session.execute(
            text(
                """
                SELECT
                    cl.relname AS table_name,
                    c.conname AS constraint_name,
                    c.conkey::int2[] AS conkey
                FROM pg_constraint c
                JOIN pg_class cl ON cl.oid = c.conrelid
                JOIN pg_namespace ns ON ns.oid = cl.relnamespace
                WHERE c.contype = 'f'
                  AND ns.nspname = 'public'
                ORDER BY cl.relname, c.conname
                """
            )
        )
    ).all()

    idx_rows = (
        await db_session.execute(
            text(
                """
                SELECT
                    cl.relname AS table_name,
                    string_to_array(i.indkey::text, ' ')::int2[] AS indkey,
                    i.indnkeyatts AS indnkeyatts
                FROM pg_index i
                JOIN pg_class cl ON cl.oid = i.indrelid
                JOIN pg_namespace ns ON ns.oid = cl.relnamespace
                WHERE ns.nspname = 'public'
                  AND i.indisvalid = true
                  AND i.indpred IS NULL
                """
            )
        )
    ).all()

    table_indexes: dict[str, list[list[int]]] = {}
    for table_name, indkey, indnkeyatts in idx_rows:
        table_indexes.setdefault(table_name, []).append(list(indkey[:indnkeyatts]))

    unindexed = [
        (table_name, constraint_name, list(conkey))
        for table_name, constraint_name, conkey in fk_rows
        if not any(
            idx_cols[: len(conkey)] == list(conkey)
            for idx_cols in table_indexes.get(table_name, [])
        )
    ]
    assert unindexed == [], f"Unindexed FKs in PostgreSQL schema public: {unindexed}"


def test_migration_20261203_0001_upgrade_and_idempotency(
    test_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    mig_mod = _load_migration_module()
    expected_fk_indexes = {mig_mod.fk_index_name(t, c) for t, c in mig_mod.FK_INDEX_COLUMNS}
    expected_partial_indexes = {name for name, _, _ in mig_mod.PARTIAL_DISPATCH_INDEXES}
    assert len(expected_fk_indexes) == 51
    assert all(len(name) <= 63 for name in expected_fk_indexes | expected_partial_indexes)

    admin_url = test_engine.url.set(drivername="postgresql")
    temp_db_name = "test_fk_mig_20261203_0001"
    mig_url = admin_url.set(database=temp_db_name)

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    mig_engine = sa.create_engine(mig_url)

    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {temp_db_name}"))
            conn.execute(text(f"CREATE DATABASE {temp_db_name}"))

        with mig_engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            Base.metadata.create_all(bind=conn)

        # Remove the target indexes so we start in the pre-migration 20261122_0001 state.
        with mig_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            for idx_name in sorted(expected_fk_indexes | expected_partial_indexes):
                conn.execute(text(f"DROP INDEX IF EXISTS {idx_name}"))

        with mig_engine.connect() as conn:
            assert len(_find_unindexed_fks_in_pg(conn)) >= 51

        monkeypatch.setattr(settings, "postgres_host", mig_url.host or "localhost")
        monkeypatch.setattr(settings, "postgres_port", mig_url.port or 5432)
        monkeypatch.setattr(settings, "postgres_user", mig_url.username or "test")
        monkeypatch.setattr(settings, "postgres_password", mig_url.password or "test")
        monkeypatch.setattr(settings, "postgres_db", temp_db_name)

        cfg = _alembic_config()
        alembic_command.stamp(cfg, "20261122_0001")
        alembic_command.upgrade(cfg, "head")

        # Repeated idempotent upgrade call must succeed cleanly.
        with mig_engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            with ctx.begin_transaction():
                with Operations.context(ctx):
                    mig_mod.upgrade()

        with mig_engine.connect() as conn:
            assert _find_unindexed_fks_in_pg(conn) == []
            pg_index_rows = conn.execute(
                text(
                    """
                    SELECT c.relname, i.indisvalid
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_namespace ns ON ns.oid = c.relnamespace
                    WHERE ns.nspname = 'public'
                    """
                )
            ).all()
            validity = {name: bool(valid) for name, valid in pg_index_rows}

        for idx_name in expected_fk_indexes | expected_partial_indexes:
            assert validity.get(idx_name) is True, f"Missing or invalid index: {idx_name}"
    finally:
        mig_engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": temp_db_name},
            )
            conn.execute(text(f"DROP DATABASE IF EXISTS {temp_db_name}"))
        admin_engine.dispose()
