"""Engineering & office workbench API — isolated gVisor Python execution and file generation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.acting import get_effective_user
from app.auth.models import UserInfo
from app.config import settings
from app.core.chat_bus import chat_bus
from app.db.models import Document, DocumentStatus
from app.db.session import get_db
from app.domain.access import document_visibility_filter
from app.domain.script_broker import _looks_executable
from app.domain.script_runs import SupervisorClient
from app.domain.workbench_files import build_workbench_file
from app.domain.workspace import upsert_workspace_block

router = APIRouter()
logger = structlog.get_logger()

_FLAT_NAME_RE = re.compile(r"[^\w.\-]+", re.ASCII)


class WorkbenchPythonRequest(BaseModel):
    code: str = Field(min_length=1, max_length=200_000)
    document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=25)
    data: dict[str, Any] | None = None
    timeout_seconds: int = Field(90, ge=5, le=300)
    publish_to_workspace: bool = True


class WorkbenchCreateFileRequest(BaseModel):
    file_name: str = Field(min_length=1, max_length=180)
    format: Literal["docx", "xlsx", "pdf", "md", "csv", "txt", "json", "dxf", "nc"] | None = None
    title: str = ""
    content: str = ""
    sections: list[dict[str, Any]] = Field(default_factory=list)
    sheets: list[dict[str, Any]] = Field(default_factory=list)
    publish_to_workspace: bool = True


def _flat_sandbox_name(raw_name: str, used: set[str], index: int) -> str:
    """Create a collision-free flat filename accepted by agent-script-supervisor."""
    p = Path((raw_name or f"input_{index}").replace("\\", "/"))
    stem = _FLAT_NAME_RE.sub("_", p.stem).strip("._") or f"input_{index}"
    ext = _FLAT_NAME_RE.sub("", p.suffix).lower()[:12]
    candidate = f"{stem[:80]}{ext}"
    if candidate in {"main.py", "data.json", "inputs_manifest.json"} or candidate in used:
        candidate = f"doc_{index}_{stem[:60]}{ext}"
    used.add(candidate)
    return candidate


async def _persist_generated_document(
    db: AsyncSession,
    *,
    owner_sub: str,
    file_name: str,
    raw_bytes: bytes,
    mime_type: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store a generated file in MinIO and register it as a user-owned Document."""
    from app.storage import upload_file

    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    storage_path = f"documents/{file_hash[:2]}/{file_hash[2:4]}/{file_hash}"
    await asyncio.to_thread(upload_file, raw_bytes, storage_path, mime_type)

    doc = Document(
        file_name=file_name,
        file_hash=file_hash,
        file_size=len(raw_bytes),
        mime_type=mime_type[:100],
        storage_path=storage_path,
        source_channel="agent_generated",
        status=DocumentStatus.approved,
        owner_sub=owner_sub,
        metadata_={"generated_by": "workbench", **(metadata or {})},
    )
    db.add(doc)
    await db.flush()
    return {
        "document_id": str(doc.id),
        "file_name": doc.file_name,
        "file_size": doc.file_size,
        "mime_type": doc.mime_type,
        "download_url": f"/api/documents/{doc.id}/download",
    }


async def _publish_generated_files_block(files: list[dict[str, Any]], title: str) -> None:
    if not files:
        return
    rows = [
        {
            "index": idx,
            "file_name": item["file_name"],
            "file_size": f"{max(1, round(item['file_size'] / 1024))} КБ",
            "mime_type": item["mime_type"],
            "download": {
                "href": item["download_url"],
                "label": "Скачать",
            },
        }
        for idx, item in enumerate(files, start=1)
    ]
    block = {
        "id": "agent:generated-files",
        "type": "table",
        "title": title,
        "columns": [
            {"key": "index", "header": "№", "type": "number", "width": 56},
            {"key": "file_name", "header": "Файл", "type": "text"},
            {"key": "file_size", "header": "Размер", "type": "text", "width": 110},
            {"key": "download", "header": "Скачать", "type": "download", "width": 120},
        ],
        "rows": rows,
        "source": "workbench",
    }
    stored = upsert_workspace_block("agent:generated-files", block)
    await chat_bus.publish(
        {
            "type": "workspace.updated",
            "canvas_id": "agent:generated-files",
            "block": stored,
        }
    )


@router.post("/run-python")
async def run_python_workbench(
    payload: WorkbenchPythonRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_effective_user),
) -> dict[str, Any]:
    """Skill: workbench.run_python — Run Python inside isolated gVisor sandbox."""
    if not settings.script_runs_enabled:
        raise HTTPException(
            status_code=503,
            detail="Isolated Python workbench is disabled (SCRIPT_RUNS_ENABLED=false)",
        )

    files_b64: dict[str, str] = {
        "main.py": base64.b64encode(payload.code.encode("utf-8")).decode("ascii")
    }
    used_names: set[str] = {"main.py"}
    manifest: list[dict[str, str]] = []

    if payload.document_ids:
        from app.storage import download_file

        visibility = await document_visibility_filter(db, current_user)
        for idx, doc_id in enumerate(payload.document_ids, start=1):
            stmt = select(Document).where(Document.id == doc_id)
            if visibility is not None:
                stmt = stmt.where(visibility)
            doc = (await db.execute(stmt)).scalar_one_or_none()
            if doc is None:
                raise HTTPException(status_code=404, detail=f"Document not found: {doc_id}")
            raw_bytes = await asyncio.to_thread(download_file, doc.storage_path)
            safe_name = _flat_sandbox_name(doc.file_name, used_names, idx)
            files_b64[safe_name] = base64.b64encode(raw_bytes).decode("ascii")
            manifest.append(
                {
                    "document_id": str(doc.id),
                    "original_name": doc.file_name,
                    "path": f"/tmp/work/{safe_name}",
                    "filename": safe_name,
                }
            )
        files_b64["inputs_manifest.json"] = base64.b64encode(
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii")

    if payload.data is not None:
        files_b64["data.json"] = base64.b64encode(
            json.dumps(payload.data, ensure_ascii=False, default=str).encode("utf-8")
        ).decode("ascii")

    run_id = f"wb-{uuid.uuid4().hex[:20]}"
    request_body = {
        "run_id": run_id,
        "owner_key": current_user.sub,
        "work_order_id": "workbench",
        "step_id": "workbench",
        "attempt_id": run_id,
        "runtime": "python3.11",
        "files": files_b64,
        "timeout_seconds": payload.timeout_seconds,
        "extended_time_authorized": payload.timeout_seconds > 60,
        "expires_at": int(time.time()) + payload.timeout_seconds + 120,
    }

    client = SupervisorClient()
    try:
        remote = await client.submit(request_body, timeout=payload.timeout_seconds + 30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("workbench_supervisor_error", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail=f"Python sandbox supervisor unavailable: {exc}",
        ) from exc

    generated_files: list[dict[str, Any]] = []
    rejected_outputs: list[str] = []
    if remote.get("status") == "succeeded":
        for item in remote.get("output_artifacts") or []:
            out_name = Path(str(item.get("name") or "")).name
            if not out_name or out_name.startswith("."):
                continue
            raw_out = base64.b64decode(item.get("content_b64") or "")
            if _looks_executable(out_name, raw_out):
                rejected_outputs.append(out_name)
                continue
            mime = mimetypes.guess_type(out_name)[0] or "application/octet-stream"
            persisted = await _persist_generated_document(
                db,
                owner_sub=current_user.sub,
                file_name=out_name,
                raw_bytes=raw_out,
                mime_type=mime,
                metadata={"run_id": run_id},
            )
            generated_files.append(persisted)
        if generated_files:
            await db.commit()
            if payload.publish_to_workspace:
                await _publish_generated_files_block(
                    generated_files, "Файлы, созданные инженером-агентом"
                )

    return {
        "status": remote.get("status", "failed"),
        "run_id": run_id,
        "exit_code": remote.get("exit_code"),
        "stdout": remote.get("stdout", ""),
        "stderr": remote.get("stderr", ""),
        "duration_ms": remote.get("duration_ms"),
        "reason": remote.get("reason"),
        "generated_files": generated_files,
        "rejected_outputs": rejected_outputs,
    }


@router.post("/create-file")
async def create_workbench_file(
    payload: WorkbenchCreateFileRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_effective_user),
) -> dict[str, Any]:
    """Skill: workbench.create_file — Generate a downloadable DOCX/XLSX/PDF/CSV/MD/DXF/NC file."""
    try:
        safe_name, raw_bytes, mime_type = build_workbench_file(
            file_name=payload.file_name,
            fmt=payload.format,
            title=payload.title,
            content=payload.content,
            sections=payload.sections,
            sheets=payload.sheets,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    persisted = await _persist_generated_document(
        db,
        owner_sub=current_user.sub,
        file_name=safe_name,
        raw_bytes=raw_bytes,
        mime_type=mime_type,
        metadata={"title": payload.title},
    )
    await db.commit()
    if payload.publish_to_workspace:
        await _publish_generated_files_block([persisted], f"Создан файл: {safe_name}")

    return {
        "status": "ok",
        **persisted,
        "generated_files": [persisted],
    }
