"""Regression tests for web page import into Documents (ARCH-01)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.api.documents import ImportUrlRequest, import_web_url
from app.api.web_search import WebFetchResponse
from app.auth.models import UserInfo, UserRole
from app.db.models import DocumentStatus
from app.domain.documents import DocumentIngestResponse


@pytest.mark.asyncio
async def test_import_web_url_sanitizes_cyrillic_title_without_name_error(monkeypatch):
    """Ensure `import_web_url` uses `re.sub` cleanly and forwards a safe `.md` filename."""
    captured: dict = {}

    async def fake_fetch_page(payload):
        return WebFetchResponse(
            url=payload.url,
            final_url="https://www.example.ru/catalog/item",
            status=200,
            title="Каталог: Фрезы & Сверла / ГОСТ 2026!",
            read_status="ok",
            text="Технические характеристики инструмента",
        )

    async def fake_ingest_document(
        *, file, source_channel, requested_doc_type, auto_process, db, current_user
    ):
        captured["filename"] = file.filename
        captured["source_channel"] = source_channel
        captured["body"] = (await file.read()).decode()
        return DocumentIngestResponse(
            id=uuid.uuid4(),
            file_name=file.filename,
            file_hash="abc123",
            file_size=len(captured["body"].encode()),
            mime_type="text/markdown",
            status=DocumentStatus.ingested,
            is_duplicate=False,
            pipeline_queued=True,
            created_at=datetime.now(UTC),
        )

    monkeypatch.setattr("app.api.web_search.fetch_page", fake_fetch_page)
    monkeypatch.setattr("app.api.documents.ingest_document", fake_ingest_document)

    user = UserInfo(
        sub="u-web",
        email="u@example.com",
        name="Web User",
        preferred_username="webuser",
        roles=[UserRole.engineer],
    )
    resp = await import_web_url(
        body=ImportUrlRequest(url="https://example.ru/catalog/item"),
        db=AsyncMock(),
        current_user=user,
    )

    assert captured["filename"] == "Каталог_Фрезы_Сверла_ГОСТ_2026.md"
    assert captured["source_channel"] == "web_import"
    assert "# Каталог: Фрезы & Сверла / ГОСТ 2026!" in captured["body"]
    assert "Технические характеристики инструмента" in captured["body"]
    assert resp.file_name == "Каталог_Фрезы_Сверла_ГОСТ_2026.md"
