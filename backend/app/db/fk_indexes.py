"""Automatic safety net ensuring every ForeignKeyConstraint in SQLAlchemy
MetaData has a covering leading-column index."""

from __future__ import annotations

import hashlib

import sqlalchemy as sa

_PG_MAX_IDENTIFIER_LEN = 63


def _collect_existing_names(metadata: sa.MetaData) -> set[str]:
    names: set[str] = set()
    for table in metadata.tables.values():
        for idx in table.indexes:
            if idx.name:
                names.add(idx.name)
        for constraint in table.constraints:
            if constraint.name:
                names.add(constraint.name)
    return names


def _covering_column_lists(table: sa.Table) -> list[list[str]]:
    covered: list[list[str]] = []
    for constraint in table.constraints:
        if isinstance(constraint, (sa.PrimaryKeyConstraint, sa.UniqueConstraint)):
            covered.append([col.name for col in constraint.columns])
    for idx in table.indexes:
        pg_where = idx.dialect_options.get("postgresql", {}).get("where")
        sqlite_where = idx.dialect_options.get("sqlite", {}).get("where")
        if pg_where is not None or sqlite_where is not None:
            continue
        col_names: list[str] = []
        for expr in idx.expressions:
            if isinstance(expr, sa.Column):
                col_names.append(expr.name)
            else:
                col_names = []
                break
        if col_names:
            covered.append(col_names)
    return covered


def _make_index_name(table_name: str, fk_cols: list[str], used_names: set[str]) -> str:
    base = f"ix_{table_name}_{'_'.join(fk_cols)}"
    if len(base) <= _PG_MAX_IDENTIFIER_LEN and base not in used_names:
        return base
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
    prefix_len = _PG_MAX_IDENTIFIER_LEN - 1 - len(digest)
    candidate = f"{base[:prefix_len]}_{digest}"
    counter = 1
    while candidate in used_names:
        suffix = f"_{digest}_{counter}"
        candidate = f"{base[: _PG_MAX_IDENTIFIER_LEN - len(suffix)]}{suffix}"
        counter += 1
    return candidate


def ensure_foreign_key_indexes(metadata: sa.MetaData) -> list[str]:
    """Attach a deterministic btree Index to every unindexed ForeignKeyConstraint.

    Returns the names of indexes added by this call.
    """
    used_names = _collect_existing_names(metadata)
    created: list[str] = []

    for table_name in sorted(metadata.tables):
        table = metadata.tables[table_name]
        covered = _covering_column_lists(table)
        fks = sorted(
            table.foreign_key_constraints,
            key=lambda fk: tuple(col.name for col in fk.columns),
        )
        for fk in fks:
            fk_cols = [col.name for col in fk.columns]
            if not fk_cols:
                continue
            if any(cov[: len(fk_cols)] == fk_cols for cov in covered):
                continue
            idx_name = _make_index_name(table_name, fk_cols, used_names)
            sa.Index(idx_name, *(table.c[col] for col in fk_cols))
            used_names.add(idx_name)
            covered.append(fk_cols)
            created.append(idx_name)

    return created
