"""Contract tests for Stage 3A tooling, Python 3.12, psycopg v3, and React Compiler."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from app.config import Settings, sync_pg_scheme, to_async_db_url, to_sync_db_url

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
FRONTEND_DIR = REPO_ROOT / "frontend"

_SAMPLE_SCHEMES = (
    "postgresql://",
    "postgresql+asyncpg://",
    "postgresql+psycopg://",
    "postgresql+psycopg2://",
)


@pytest.mark.parametrize("scheme", _SAMPLE_SCHEMES)
def test_to_async_db_url_normalizes_all_pg_schemes(scheme: str) -> None:
    url = f"{scheme}user:pass@db.internal:5432/appdb"
    assert to_async_db_url(url) == "postgresql+asyncpg://user:pass@db.internal:5432/appdb"


@pytest.mark.parametrize("scheme", _SAMPLE_SCHEMES)
def test_to_sync_db_url_normalizes_all_pg_schemes(scheme: str) -> None:
    url = f"{scheme}user:pass@db.internal:5432/appdb"
    expected_scheme = sync_pg_scheme()
    assert expected_scheme in {"postgresql+psycopg", "postgresql+psycopg2"}
    assert to_sync_db_url(url) == f"{expected_scheme}://user:pass@db.internal:5432/appdb"


def test_sync_pg_scheme_prefers_psycopg3_and_falls_back_to_psycopg2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_pg_scheme.cache_clear()
    try:
        monkeypatch.setattr(
            importlib.util, "find_spec", lambda name: object() if name == "psycopg" else None
        )
        assert sync_pg_scheme() == "postgresql+psycopg"
        assert to_sync_db_url("postgresql://u:p@h:5432/d") == "postgresql+psycopg://u:p@h:5432/d"

        sync_pg_scheme.cache_clear()
        monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
        assert sync_pg_scheme() == "postgresql+psycopg2"
        assert to_sync_db_url("postgresql+asyncpg://u:p@h:5432/d") == (
            "postgresql+psycopg2://u:p@h:5432/d"
        )
        cfg = Settings(
            app_env="test",
            postgres_user="u",
            postgres_password="p",
            postgres_host="h",
            postgres_port=5432,
            postgres_db="d",
        )
        assert cfg.database_url_sync == "postgresql+psycopg2://u:p@h:5432/d"
    finally:
        sync_pg_scheme.cache_clear()


def test_uv_lock_exists_and_is_non_empty() -> None:
    uv_lock = BACKEND_DIR / "uv.lock"
    assert uv_lock.is_file(), "backend/uv.lock must exist"
    content = uv_lock.read_text(encoding="utf-8")
    assert len(content.strip()) > 0
    assert 'name = "psycopg"' in content
    assert 'name = "sqlalchemy"' in content


def test_dockerfile_uses_python_312_and_uv_sync_frozen() -> None:
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    from_lines = re.findall(r"^FROM\s+([^\s]+)", dockerfile, flags=re.MULTILINE)
    assert len(from_lines) == 2
    assert all(img == "python:3.12-slim" for img in from_lines)
    assert "uv sync --frozen --no-dev" in dockerfile


def test_frontend_next_config_enables_react_compiler() -> None:
    next_config = (FRONTEND_DIR / "next.config.ts").read_text(encoding="utf-8")
    assert re.search(r"reactCompiler\s*:\s*true", next_config), (
        "frontend/next.config.ts must enable reactCompiler: true"
    )
