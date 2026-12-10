"""Document API — skills: doc.ingest, doc.get, doc.list, doc.update, doc.link"""

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.service import add_timeline_event, log_action
from app.auth.jwt import get_current_user, require_role
from app.auth.models import UserInfo, UserRole
from app.chat.store import append_chat_attachment
from app.config import settings
from app.db.models import (
    Document,
    DocumentArtifact,
    DocumentChunk,
    DocumentExtraction,
    DocumentLink,
    DocumentProcessingJob,
    DocumentStatus,
    DocumentType,
    EvidenceSpan,
    FileExtensionAllowlist,
    GraphBuildStatus,
    GraphReviewItem,
    KnowledgeEdge,
    KnowledgeNode,
    MemoryEmbeddingRecord,
    NTDCheckFinding,
    NTDCheckRun,
    QuarantineEntry,
)
from app.db.session import get_db
from app.domain.access import (
    document_visibility_filter,
    document_visible_to,
    path_object_guard,
)  # noqa: E402
from app.domain.document_deletion import (
    hard_delete_document,
    hard_delete_documents,
    purge_all_development_data,
    purge_warehouse_data,
)
from app.domain.documents import (
    DevelopmentPurgeRequest,
    DevelopmentPurgeResponse,
    DocumentBatchActionResponse,
    DocumentBatchActionResult,
    DocumentBatchRequest,
    DocumentBulkDeleteRequest,
    DocumentBulkDeleteResponse,
    DocumentDeleteResult,
    DocumentDependenciesResponse,
    DocumentIngestResponse,
    DocumentLinkCreate,
    DocumentLinkOut,
    DocumentLinkUpdate,
    DocumentListResponse,
    DocumentManagementSummary,
    DocumentOut,
    DocumentPipelineStatus,
    DocumentSummary,
    DocumentSummaryAI,
    DocumentUpdate,
    DocumentWorkspaceItem,
    DocumentWorkspaceResponse,
    FieldCorrectionRequest,
    FieldCorrectionResponse,
    TaskResponse,
    WarehousePurgeRequest,
    WarehousePurgeResponse,
)

# Every /{document_id} route checks the row's visibility first (E40).
router = APIRouter(
    dependencies=[Depends(path_object_guard("document_id", document_visible_to, "Document"))]
)
logger = structlog.get_logger()

# Unambiguous vector/CAD formats that auto-route to the drawing-analysis pipeline
# on ingest. Raster/PDF are deliberately EXCLUDED — they are ambiguous (usually
# invoices/letters) and must be classified first; classify_document creates a
# drawing only when it detects doc_type=drawing. (Auto-routing every raster/PDF
# here funnelled all uploaded invoices into heavy VLM drawing analysis, which
# monopolised the single-flight GPU lane and stalled OCR.)
DRAWING_AUTO_ROUTE_EXTENSIONS = {"dwg", "dxf", "step", "stp", "iges", "igs", "svg"}

# ── Fast type detection (no AI, instant) ─────────────────────────────────────

_EXT_TO_DOC_TYPE: dict[str, str] = {
    # Technical drawings & 3D CAD (unambiguous)
    ".dwg": "drawing",
    ".dxf": "drawing",
    ".svg": "drawing",
    ".step": "drawing",
    ".stp": "drawing",
    ".iges": "drawing",
    ".igs": "drawing",
    ".ifc": "drawing",
    ".stl": "drawing",
    ".brep": "drawing",
    ".brp": "drawing",
    ".fcstd": "drawing",
    # Spreadsheet-based financials
    ".xlsx": "invoice",
    ".xls": "invoice",
    ".xlsm": "invoice",
    ".ods": "invoice",
    # Office documents
    ".docx": "letter",
    ".doc": "letter",
    ".odt": "letter",
    ".rtf": "letter",
    # Email
    ".eml": "letter",
    ".msg": "letter",
}

_MIME_TO_DOC_TYPE: dict[str, str] = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "invoice",
    "application/vnd.ms-excel": "invoice",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "letter",
    "application/msword": "letter",
    "message/rfc822": "letter",
}


def _quick_detect_doc_type(filename: str, mime_type: str) -> tuple[str | None, str | None]:
    """
    Return (doc_type, source) based on file extension and MIME type alone.
    No AI call — instantaneous.

    Returns (None, None) when detection is ambiguous (e.g. PDF, images, CSV).
    """
    ext = Path(filename).suffix.lower()
    if ext in _EXT_TO_DOC_TYPE:
        return _EXT_TO_DOC_TYPE[ext], "extension"
    if mime_type in _MIME_TO_DOC_TYPE:
        return _MIME_TO_DOC_TYPE[mime_type], "mime"
    return None, None


# Moved to app.domain.file_types so the e-mail ingest path shares it.
from app.domain.file_types import DEFAULT_ALLOWED_EXTENSIONS  # noqa: E402
from app.domain.pipeline import PIPELINE_STEP_DEFINITIONS  # noqa: E402


def _delete_result_payload(result: dict) -> DocumentDeleteResult:
    return DocumentDeleteResult(
        document_id=uuid.UUID(str(result["document_id"])),
        deleted=int(result.get("deleted") or 0),
        missing=int(result.get("missing") or 0),
        storage_deleted=int(result.get("storage_deleted") or 0),
        details={k: v for k, v in result.items() if k not in {"document_id"}},
    )


async def _count_for(db: AsyncSession, entity, *conditions) -> int:
    query = select(func.count()).select_from(entity)
    if conditions:
        query = query.where(*conditions)
    return (await db.execute(query)).scalar() or 0


async def _document_text_for_memory(db: AsyncSession, doc: Document) -> str:
    chunks = (
        (
            await db.execute(
                select(DocumentChunk.text)
                .where(DocumentChunk.document_id == doc.id)
                .order_by(DocumentChunk.chunk_index.asc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    if chunks:
        return "\n\n".join(chunks)

    extraction = (
        await db.execute(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == doc.id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if extraction and extraction.raw_output:
        return str(extraction.raw_output)

    return doc.file_name


async def _pipeline_status_for_document(
    db: AsyncSession,
    document_id: uuid.UUID,
) -> DocumentPipelineStatus:
    latest_job = (
        await db.execute(
            select(DocumentProcessingJob)
            .where(DocumentProcessingJob.document_id == document_id)
            .order_by(DocumentProcessingJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    latest_graph = (
        await db.execute(
            select(GraphBuildStatus)
            .where(GraphBuildStatus.document_id == document_id)
            .order_by(GraphBuildStatus.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    return DocumentPipelineStatus(
        processing_status=latest_job.status if latest_job else None,
        current_step=latest_job.current_step if latest_job else None,
        processing_error=latest_job.error if latest_job else None,
        pipeline_steps=latest_job.pipeline_steps if latest_job else [],
        extraction_count=await _count_for(
            db,
            DocumentExtraction,
            DocumentExtraction.document_id == document_id,
        ),
        artifact_count=await _count_for(
            db,
            DocumentArtifact,
            DocumentArtifact.document_id == document_id,
        ),
        graph_status=latest_graph.status if latest_graph else None,
        graph_scope=latest_graph.build_scope if latest_graph else None,
        graph_error=latest_graph.error if latest_graph else None,
        memory_chunks=await _count_for(db, DocumentChunk, DocumentChunk.document_id == document_id),
        evidence_spans=await _count_for(db, EvidenceSpan, EvidenceSpan.document_id == document_id),
        graph_nodes=await _count_for(
            db,
            KnowledgeNode,
            KnowledgeNode.source_document_id == document_id,
        ),
        graph_edges=await _count_for(
            db,
            KnowledgeEdge,
            KnowledgeEdge.source_document_id == document_id,
        ),
        graph_review_pending=await _count_for(
            db,
            GraphReviewItem,
            GraphReviewItem.document_id == document_id,
            GraphReviewItem.status == "pending",
        ),
        embedding_records=await _count_for(
            db,
            MemoryEmbeddingRecord,
            MemoryEmbeddingRecord.document_id == document_id,
        ),
        ntd_checks=await _count_for(db, NTDCheckRun, NTDCheckRun.document_id == document_id),
        ntd_open_findings=await _count_for(
            db,
            NTDCheckFinding,
            NTDCheckFinding.document_id == document_id,
            NTDCheckFinding.status == "open",
        ),
    )


async def _batch_pipeline_status(
    db: AsyncSession,
    doc_ids: list[uuid.UUID],
) -> dict[uuid.UUID, "DocumentPipelineStatus"]:
    """Return pipeline status for multiple documents in 12 queries total (vs N×12).

    N documents that each triggered 12 individual SELECTs now cost exactly 12 queries
    regardless of batch size, making the workspace endpoint scale to thousands of docs.
    """
    if not doc_ids:
        return {}

    # 1. Latest processing job per document (single query via correlated subquery)
    latest_job_subq = (
        select(
            DocumentProcessingJob.document_id,
            func.max(DocumentProcessingJob.created_at).label("max_created"),
        )
        .where(DocumentProcessingJob.document_id.in_(doc_ids))
        .group_by(DocumentProcessingJob.document_id)
        .subquery()
    )
    jobs_rows = (
        (
            await db.execute(
                select(DocumentProcessingJob).join(
                    latest_job_subq,
                    and_(
                        DocumentProcessingJob.document_id == latest_job_subq.c.document_id,
                        DocumentProcessingJob.created_at == latest_job_subq.c.max_created,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    jobs_by_doc = {j.document_id: j for j in jobs_rows}

    # 2. Latest graph build status per document
    latest_graph_subq = (
        select(
            GraphBuildStatus.document_id,
            func.max(GraphBuildStatus.created_at).label("max_created"),
        )
        .where(GraphBuildStatus.document_id.in_(doc_ids))
        .group_by(GraphBuildStatus.document_id)
        .subquery()
    )
    graphs_rows = (
        (
            await db.execute(
                select(GraphBuildStatus).join(
                    latest_graph_subq,
                    and_(
                        GraphBuildStatus.document_id == latest_graph_subq.c.document_id,
                        GraphBuildStatus.created_at == latest_graph_subq.c.max_created,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    graphs_by_doc = {g.document_id: g for g in graphs_rows}

    def _counts(rows) -> dict[uuid.UUID, int]:
        return {row[0]: int(row[1]) for row in rows}

    # 3–12. Grouped COUNT queries (one roundtrip each)
    extraction_counts = _counts(
        (
            await db.execute(
                select(DocumentExtraction.document_id, func.count())
                .where(DocumentExtraction.document_id.in_(doc_ids))
                .group_by(DocumentExtraction.document_id)
            )
        ).all()
    )
    artifact_counts = _counts(
        (
            await db.execute(
                select(DocumentArtifact.document_id, func.count())
                .where(DocumentArtifact.document_id.in_(doc_ids))
                .group_by(DocumentArtifact.document_id)
            )
        ).all()
    )
    chunk_counts = _counts(
        (
            await db.execute(
                select(DocumentChunk.document_id, func.count())
                .where(DocumentChunk.document_id.in_(doc_ids))
                .group_by(DocumentChunk.document_id)
            )
        ).all()
    )
    evidence_counts = _counts(
        (
            await db.execute(
                select(EvidenceSpan.document_id, func.count())
                .where(EvidenceSpan.document_id.in_(doc_ids))
                .group_by(EvidenceSpan.document_id)
            )
        ).all()
    )
    node_counts = _counts(
        (
            await db.execute(
                select(KnowledgeNode.source_document_id, func.count())
                .where(KnowledgeNode.source_document_id.in_(doc_ids))
                .group_by(KnowledgeNode.source_document_id)
            )
        ).all()
    )
    edge_counts = _counts(
        (
            await db.execute(
                select(KnowledgeEdge.source_document_id, func.count())
                .where(KnowledgeEdge.source_document_id.in_(doc_ids))
                .group_by(KnowledgeEdge.source_document_id)
            )
        ).all()
    )
    graph_review_counts = _counts(
        (
            await db.execute(
                select(GraphReviewItem.document_id, func.count())
                .where(
                    GraphReviewItem.document_id.in_(doc_ids),
                    GraphReviewItem.status == "pending",
                )
                .group_by(GraphReviewItem.document_id)
            )
        ).all()
    )
    embedding_counts = _counts(
        (
            await db.execute(
                select(MemoryEmbeddingRecord.document_id, func.count())
                .where(MemoryEmbeddingRecord.document_id.in_(doc_ids))
                .group_by(MemoryEmbeddingRecord.document_id)
            )
        ).all()
    )
    ntd_check_counts = _counts(
        (
            await db.execute(
                select(NTDCheckRun.document_id, func.count())
                .where(NTDCheckRun.document_id.in_(doc_ids))
                .group_by(NTDCheckRun.document_id)
            )
        ).all()
    )
    ntd_finding_counts = _counts(
        (
            await db.execute(
                select(NTDCheckFinding.document_id, func.count())
                .where(
                    NTDCheckFinding.document_id.in_(doc_ids),
                    NTDCheckFinding.status == "open",
                )
                .group_by(NTDCheckFinding.document_id)
            )
        ).all()
    )

    result: dict[uuid.UUID, DocumentPipelineStatus] = {}
    for doc_id in doc_ids:
        job = jobs_by_doc.get(doc_id)
        graph = graphs_by_doc.get(doc_id)
        result[doc_id] = DocumentPipelineStatus(
            processing_status=job.status if job else None,
            current_step=job.current_step if job else None,
            processing_error=job.error if job else None,
            pipeline_steps=job.pipeline_steps if job else [],
            extraction_count=extraction_counts.get(doc_id, 0),
            artifact_count=artifact_counts.get(doc_id, 0),
            graph_status=graph.status if graph else None,
            graph_scope=graph.build_scope if graph else None,
            graph_error=graph.error if graph else None,
            memory_chunks=chunk_counts.get(doc_id, 0),
            evidence_spans=evidence_counts.get(doc_id, 0),
            graph_nodes=node_counts.get(doc_id, 0),
            graph_edges=edge_counts.get(doc_id, 0),
            graph_review_pending=graph_review_counts.get(doc_id, 0),
            embedding_records=embedding_counts.get(doc_id, 0),
            ntd_checks=ntd_check_counts.get(doc_id, 0),
            ntd_open_findings=ntd_finding_counts.get(doc_id, 0),
        )
    return result


def _initial_pipeline_steps(*, memory_seed_done: bool = False) -> list[dict]:
    steps = []
    for key, label in PIPELINE_STEP_DEFINITIONS:
        status = "pending"
        if key == "store":
            status = "done"
        elif key == "memory_seed" and memory_seed_done:
            status = "done"
        steps.append({"key": key, "label": label, "status": status})
    return steps


def _mark_pipeline_step(steps: list[dict], key: str, status: str) -> list[dict]:
    return [{**step, "status": status} if step.get("key") == key else step for step in steps]


async def _create_processing_job(
    db: AsyncSession,
    doc: Document,
    *,
    status: str,
    current_step: str | None,
    memory_seed_done: bool = False,
) -> DocumentProcessingJob:
    steps = _initial_pipeline_steps(memory_seed_done=memory_seed_done)
    if current_step:
        step_status = status if status == "queued" else "running"
        steps = _mark_pipeline_step(steps, current_step, step_status)
    job = DocumentProcessingJob(
        document_id=doc.id,
        status=status,
        pipeline_steps=steps,
        current_step=current_step,
        started_at=datetime.now(UTC) if status == "running" else None,
    )
    db.add(job)
    await db.flush()
    return job


async def _ingest_eml_attachments(
    db: AsyncSession,
    parent_doc: Document,
    content: bytes,
    *,
    owner_sub: str | None,
    department_id: uuid.UUID | None,
) -> list[Document]:
    """Best-effort: store each .eml attachment as a linked, auto-processed Document.

    Attachments are extracted by the shared parser registry (same MIME parser as
    IMAP polling). Each allowed attachment becomes a child Document linked to the
    parent email via a ``email_attachment`` :class:`DocumentLink`, deduplicated by
    SHA-256. Never raises — failures are logged and skipped so the parent ingest
    always succeeds.
    """
    import asyncio

    from app.ai.parsers import parse_document
    from app.storage import file_exists, upload_file

    parsed = parse_document(content, parent_doc.file_name, parent_doc.mime_type)
    attachments = parsed.meta.get("attachments") or []
    new_children: list[Document] = []
    for att in attachments:
        try:
            att_bytes = att.get("content") or b""
            att_name = att.get("filename") or "attachment"
            if not att_bytes:
                continue
            ext = Path(att_name).suffix.lower()
            if ext not in DEFAULT_ALLOWED_EXTENSIONS:
                logger.info("eml_attachment_skipped_ext", filename=att_name, ext=ext)
                continue
            att_hash = att.get("sha256") or hashlib.sha256(att_bytes).hexdigest()
            existing = await db.execute(select(Document).where(Document.file_hash == att_hash))
            if existing.scalar_one_or_none() is not None:
                continue  # already ingested elsewhere; skip duplicate

            storage_path = f"documents/{att_hash[:2]}/{att_hash[2:4]}/{att_hash}"
            exists = await asyncio.to_thread(file_exists, storage_path)
            if not exists:
                await asyncio.to_thread(
                    upload_file, att_bytes, storage_path, att.get("content_type")
                )
            dt, src = _quick_detect_doc_type(att_name, att.get("content_type") or "")
            child = Document(
                file_name=att_name,
                file_hash=att_hash,
                file_size=len(att_bytes),
                mime_type=att.get("content_type") or "application/octet-stream",
                storage_path=storage_path,
                source_channel="email",
                status="ingested",
                doc_type=dt,
                doc_type_confidence=0.9 if dt else None,
                owner_sub=owner_sub,
                department_id=department_id,
                metadata_={"doc_type_source": src} if src else None,
            )
            db.add(child)
            await db.flush()
            await _create_processing_job(db, child, status="queued", current_step="classification")
            db.add(
                DocumentLink(
                    document_id=child.id,
                    linked_entity_type="document",
                    linked_entity_id=parent_doc.id,
                    link_type="email_attachment",
                )
            )
            new_children.append(child)
        except Exception as exc:
            logger.warning("eml_attachment_ingest_failed", error=str(exc))
    return new_children


# ── doc.download + presigned URL ─────────────────────────────────────────────


@router.get("/{document_id}/download")
async def download_document(
    document_id: uuid.UUID,
    inline: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Download original file from MinIO. inline=true for browser display."""
    from fastapi.responses import Response

    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    try:
        from app.storage import download_file

        content = download_file(doc.storage_path)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Storage unavailable: {e}")

    safe_name = quote(doc.file_name)
    disposition = "inline" if inline else f"attachment; filename*=UTF-8''{safe_name}"
    return Response(
        content=content,
        media_type=doc.mime_type,
        headers={"Content-Disposition": disposition},
    )


@router.get("/{document_id}/presigned-url")
async def get_document_presigned_url(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get a presigned URL for direct browser access to the file."""
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    try:
        from app.storage import get_presigned_url

        url = get_presigned_url(doc.storage_path)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Storage unavailable: {e}")

    return {"url": url, "file_name": doc.file_name, "mime_type": doc.mime_type}


# ── doc.ingest ───────────────────────────────────────────────────────────────


class ImportArtifactRequest(BaseModel):
    artifact_id: uuid.UUID
    requested_doc_type: DocumentType | None = None
    auto_process: bool = True


class ImportUrlRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)
    title: str | None = Field(default=None, max_length=240)
    requested_doc_type: DocumentType | None = None
    auto_process: bool = True


@router.post("/import-artifact", response_model=DocumentIngestResponse)
async def import_browser_artifact(
    body: ImportArtifactRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Bridge browser_download / script WorkArtifact directly into Workspace Documents."""
    import io

    from starlette.datastructures import UploadFile as StarletteUploadFile

    from app.domain.script_broker import BrokerRefused, ScriptInputRef, materialize_inputs
    from app.models.work_order import WorkArtifact

    artifact = await db.get(WorkArtifact, body.artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    try:
        files = await materialize_inputs(
            db,
            owner_key=current_user.sub,
            refs=[
                ScriptInputRef(
                    artifact_id=artifact.id,
                    sha256=artifact.content_hash,
                    name=artifact.name,
                )
            ],
        )
    except BrokerRefused as refused:
        raise HTTPException(status_code=403, detail=refused.reason) from refused
    raw = files.get(artifact.name) or next(iter(files.values()), b"")
    upload = StarletteUploadFile(filename=artifact.name, file=io.BytesIO(raw))
    return await ingest_document(
        file=upload,
        source_channel="browser_download",
        requested_doc_type=body.requested_doc_type,
        auto_process=body.auto_process,
        db=db,
        current_user=current_user,
    )


@router.post("/import-url", response_model=DocumentIngestResponse)
async def import_web_url(
    body: ImportUrlRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Fetch a web page/document via the safe browser sidecar and save it into Documents."""
    import io
    from urllib.parse import urlparse

    from starlette.datastructures import UploadFile as StarletteUploadFile

    from app.api.web_search import WebFetchRequest, fetch_page

    page = await fetch_page(
        WebFetchRequest(url=body.url, max_chars=200000, include_links=False, ocr=True)
    )
    if not (page.text or "").strip():
        raise HTTPException(
            status_code=422,
            detail=f"Не удалось извлечь текст со страницы ({page.read_status})",
        )
    host = (urlparse(page.final_url or body.url).hostname or "web").removeprefix("www.")
    base_title = (body.title or page.title or host).strip()
    safe_name = re.sub(r"[^\wА-Яа-яЁё.-]+", "_", base_title)[:80].strip("_") or host
    filename = f"{safe_name}.md"
    md_content = (
        f"# {body.title or page.title or host}\n\n"
        f"- Источник: {page.final_url or body.url}\n"
        f"- Статус чтения: {page.read_status}\n\n"
        f"{page.text}\n"
    ).encode()
    upload = StarletteUploadFile(filename=filename, file=io.BytesIO(md_content))
    return await ingest_document(
        file=upload,
        source_channel="web_import",
        requested_doc_type=body.requested_doc_type,
        auto_process=body.auto_process,
        db=db,
        current_user=current_user,
    )


def _extract_archive_entries_sync(
    content: bytes,
    archive_name: str,
    ext: str,
    max_files: int,
    max_total_bytes: int,
) -> list[tuple[str, bytes]]:
    """Safely extract allowed child files from .zip/.tar/.tgz/.gz/.bz2/.xz/.7z archives.

    Runs in a worker thread via asyncio.to_thread. Rejects path traversal, symlinks,
    nested archives, and oversized payloads.
    """
    import bz2
    import gzip
    import io as _io
    import lzma
    import shutil
    import subprocess
    import tarfile
    import tempfile
    import zipfile

    from app.domain.file_types import ARCHIVE_UNPACK_EXTENSIONS as _ARCH_EXTS
    from app.domain.file_types import DEFAULT_ALLOWED_EXTENSIONS as _ALLOWED_EXTS

    entries: list[tuple[str, bytes]] = []
    total_bytes = 0

    def _safe_name(raw_name: str) -> str | None:
        if not raw_name or "__MACOSX" in raw_name or raw_name.startswith("/"):
            return None
        if ".." in Path(raw_name).parts:
            return None
        base_name = Path(raw_name).name
        if not base_name or base_name.startswith("."):
            return None
        child_ext = Path(base_name).suffix.lower()
        if child_ext in _ARCH_EXTS or child_ext not in _ALLOWED_EXTS:
            return None
        return base_name

    if ext == ".zip":
        with zipfile.ZipFile(_io.BytesIO(content)) as zf:
            for info in zf.infolist():
                if len(entries) >= max_files:
                    break
                if info.is_dir():
                    continue
                base_name = _safe_name(info.filename)
                if not base_name:
                    continue
                if info.file_size <= 0 or total_bytes + info.file_size > max_total_bytes:
                    continue
                data = zf.read(info)
                if not data or total_bytes + len(data) > max_total_bytes:
                    continue
                total_bytes += len(data)
                entries.append((base_name, data))
        return entries

    if ext in {".tar", ".tgz", ".gz", ".bz2", ".xz"}:
        # First try tarfile (handles .tar, .tgz, .tar.gz, .tar.bz2, .tar.xz).
        try:
            with tarfile.open(fileobj=_io.BytesIO(content), mode="r:*") as tf:
                for member in tf.getmembers():
                    if len(entries) >= max_files:
                        break
                    if not member.isfile():
                        continue
                    base_name = _safe_name(member.name)
                    if not base_name:
                        continue
                    if member.size <= 0 or total_bytes + member.size > max_total_bytes:
                        continue
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    data = fobj.read(max_total_bytes - total_bytes + 1)
                    if not data or total_bytes + len(data) > max_total_bytes:
                        continue
                    total_bytes += len(data)
                    entries.append((base_name, data))
            return entries
        except tarfile.TarError:
            pass

        # Single compressed file fallback (e.g. invoice.xml.gz, spec.csv.bz2).
        inner_name = Path(archive_name).stem
        base_name = _safe_name(inner_name)
        if base_name and ext in {".gz", ".bz2", ".xz"}:
            decompress_fn = {
                ".gz": gzip.decompress,
                ".bz2": bz2.decompress,
                ".xz": lzma.decompress,
            }[ext]
            data = decompress_fn(content)
            if 0 < len(data) <= max_total_bytes:
                entries.append((base_name, data))
        return entries

    if ext == ".7z":
        try:
            import py7zr

            with tempfile.TemporaryDirectory(prefix="ingest_7z_") as tmpdir:
                with py7zr.SevenZipFile(_io.BytesIO(content), mode="r") as z7:
                    z7.extractall(path=tmpdir)
                for path in sorted(Path(tmpdir).rglob("*")):
                    if len(entries) >= max_files:
                        break
                    if not path.is_file() or path.is_symlink():
                        continue
                    rel = str(path.relative_to(tmpdir))
                    base_name = _safe_name(rel)
                    if not base_name:
                        continue
                    size = path.stat().st_size
                    if size <= 0 or total_bytes + size > max_total_bytes:
                        continue
                    data = path.read_bytes()
                    total_bytes += len(data)
                    entries.append((base_name, data))
            return entries
        except ImportError:
            pass

        bin_7z = shutil.which("7z") or shutil.which("7za")
        if bin_7z:
            with tempfile.TemporaryDirectory(prefix="ingest_7z_cli_") as tmpdir:
                src = Path(tmpdir) / "input.7z"
                out_dir = Path(tmpdir) / "out"
                out_dir.mkdir()
                src.write_bytes(content)
                proc = subprocess.run(
                    [bin_7z, "x", "-y", f"-o{out_dir}", str(src)],
                    capture_output=True,
                    timeout=60,
                )
                if proc.returncode == 0:
                    for path in sorted(out_dir.rglob("*")):
                        if len(entries) >= max_files:
                            break
                        if not path.is_file() or path.is_symlink():
                            continue
                        rel = str(path.relative_to(out_dir))
                        base_name = _safe_name(rel)
                        if not base_name:
                            continue
                        size = path.stat().st_size
                        if size <= 0 or total_bytes + size > max_total_bytes:
                            continue
                        data = path.read_bytes()
                        total_bytes += len(data)
                        entries.append((base_name, data))
    return entries


async def _create_spec_table_from_upload(
    *,
    db: AsyncSession,
    doc: Document,
    content: bytes,
    owner_sub: str,
) -> uuid.UUID | None:
    """Create a live workspace UserTable from an uploaded spreadsheet/CSV (best-effort)."""
    import asyncio
    import csv
    import io as _io

    from app.db.models import UserTable, UserTableRow

    ext = Path(doc.file_name or "").suffix.lower()
    raw_bytes = content
    if not raw_bytes and doc.storage_path:
        from app.storage import download_file

        raw_bytes = await asyncio.to_thread(download_file, doc.storage_path)
    if not raw_bytes:
        return None

    rows: list[list[str]] = []
    if ext in {".csv", ".tsv"}:
        from app.ai.universal_file_reader import decode_text_bytes

        text = decode_text_bytes(raw_bytes)
        delim = "\t" if ext == ".tsv" else (";" if text.count(";") > text.count(",") else ",")
        reader = csv.reader(_io.StringIO(text), delimiter=delim)
        for idx, row in enumerate(reader):
            if idx >= 500:
                break
            if any(cell.strip() for cell in row):
                rows.append([cell.strip() for cell in row])
    else:
        try:
            import aidocs_fastcore

            _sheets, rs_rows, _total = aidocs_fastcore.read_spreadsheet_rows(
                raw_bytes, None, 1, 500
            )
            rows = [[str(c).strip() for c in r] for r in rs_rows if any(str(c).strip() for c in r)]
        except Exception as exc:
            logger.debug("spec_table_fastcore_fallback", error=str(exc))

    if len(rows) < 2:
        return None

    headers = [h or f"Колонка {i + 1}" for i, h in enumerate(rows[0])]
    columns = [{"key": f"c{i}", "label": h, "type": "text"} for i, h in enumerate(headers)]
    table = UserTable(
        name=Path(doc.file_name or "Таблица").stem[:120],
        description=f"Импортировано из документа {doc.file_name}",
        columns=columns,
        created_by=owner_sub,
    )
    db.add(table)
    await db.flush()
    for r_idx, row in enumerate(rows[1:500]):
        data = {f"c{i}": (row[i] if i < len(row) else "") for i in range(len(headers))}
        db.add(UserTableRow(table_id=table.id, position=r_idx, data=data))
    await db.flush()
    return table.id


@router.post("/ingest", response_model=DocumentIngestResponse)
async def ingest_document(
    file: UploadFile = File(...),
    source_channel: str = Query("upload"),
    chat_session_id: uuid.UUID | None = Query(None),
    requested_doc_type: DocumentType | None = Query(None),
    auto_process: bool = Query(True),
    auto_verify: bool | None = Query(None),
    manual_doc_type_override: bool = Query(False),
    project: str | None = Query(None, description="Project name to bind (get-or-create)"),
    site_object: str | None = Query(None, description="Object/site name to bind (get-or-create)"),
    unpack_archives: bool = Query(
        True, description="Unpack archive/email attachments into linked child documents"
    ),
    vectorize_drawing: bool = Query(
        False, description="Auto-run CAD vectorization for raster/PDF drawings"
    ),
    vectorize_method: str = Query(
        "auto",
        description="Vectorization mode: auto (vector PDF->2D DXF, raster->views+3D) | flat_svg | views | trace",
    ),
    sheet_format: str | None = Query(None, description="Optional GOST sheet format hint: A4..A0"),
    pdf_dpi: int = Query(300, ge=72, le=600),
    pdf_pages: str | None = Query(
        None, description="Optional 1-based page or range, e.g. '1' or '1-3' or 'all'"
    ),
    auto_upscale: bool | None = Query(None),
    run_ntd_check: bool = Query(
        False, description="Run GOST/NTD compliance check after extraction"
    ),
    check_prices: bool = Query(
        False, description="Run price/catalog anomaly check on extracted invoice"
    ),
    create_spec_table: bool = Query(
        False, description="Create a live Spec-table for uploaded spreadsheet/CSV"
    ),
    supplier_id: uuid.UUID | None = Query(
        None, description="Optional supplier UUID for supplier_catalog ingestion"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.ingest — Accept file, store, create Document record."""
    import asyncio
    import tempfile

    from fastapi.params import Param as _FastApiParam

    # Unwrap FastAPI Query(...) defaults when ingest_document is called directly from Python
    # (e.g., import_web_url / import_browser_artifact).
    def _unwrap(val, default):
        return default if isinstance(val, _FastApiParam) else val

    chat_session_id = _unwrap(chat_session_id, None)
    requested_doc_type = _unwrap(requested_doc_type, None)
    auto_process = _unwrap(auto_process, True)
    auto_verify = _unwrap(auto_verify, None)
    manual_doc_type_override = _unwrap(manual_doc_type_override, False)
    project = _unwrap(project, None)
    site_object = _unwrap(site_object, None)
    unpack_archives = _unwrap(unpack_archives, True)
    vectorize_drawing = _unwrap(vectorize_drawing, False)
    vectorize_method = _unwrap(vectorize_method, "auto")
    sheet_format = _unwrap(sheet_format, None)
    pdf_dpi = _unwrap(pdf_dpi, 300)
    pdf_pages = _unwrap(pdf_pages, None)
    auto_upscale = _unwrap(auto_upscale, None)
    run_ntd_check = _unwrap(run_ntd_check, False)
    check_prices = _unwrap(check_prices, False)
    create_spec_table = _unwrap(create_spec_table, False)
    supplier_id = _unwrap(supplier_id, None)

    # Stream upload in 4 MB chunks into a spooled temp file while computing SHA-256
    # and enforcing the configurable upload cap (0 = unlimited).
    max_bytes = (
        settings.max_upload_size_mb * 1024 * 1024
        if settings.max_upload_size_mb and settings.max_upload_size_mb > 0
        else 0
    )
    hasher = hashlib.sha256()
    file_size = 0
    spool = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    try:
        while True:
            chunk = await file.read(4 * 1024 * 1024)
            if not chunk:
                break
            file_size += len(chunk)
            if max_bytes and file_size > max_bytes:
                spool.close()
                raise HTTPException(
                    status_code=413,
                    detail={
                        "stage": "validation",
                        "file_name": file.filename or "unknown",
                        "error": f"File too large: {file_size // (1024 * 1024)} MB exceeds limit of {settings.max_upload_size_mb} MB",
                    },
                )
            hasher.update(chunk)
            spool.write(chunk)
    except HTTPException:
        raise
    except Exception:
        spool.close()
        raise

    if file_size == 0:
        spool.close()
        raise HTTPException(
            status_code=422,
            detail={
                "stage": "validation",
                "file_name": file.filename or "unknown",
                "error": "Empty file is not allowed",
            },
        )

    file_hash = hasher.hexdigest()

    # Read in-memory bytes only for files <= 50 MB (ClamAV stream cap & inline archive/eml helpers).
    _INLINE_LIMIT = 50 * 1024 * 1024
    content: bytes = b""
    if file_size <= _INLINE_LIMIT:
        spool.seek(0)
        content = spool.read()

    # ClamAV antivirus scan (offloaded to thread pool so event loop stays responsive)
    if file_size <= _INLINE_LIMIT:
        from app.security.clamav import scan_bytes

        scan = await asyncio.to_thread(scan_bytes, content)
        if not scan.is_clean:
            spool.close()
            raise HTTPException(
                status_code=422,
                detail=f"File rejected by antivirus scanner: {scan.threat}",
            )
        if not scan.skipped:
            logger.info("clamav_scan_clean", file_hash=file_hash)
    else:
        logger.info("clamav_skipped_large_file", file_hash=file_hash, file_size=file_size)

    # SHA-256 dedup check
    existing = await db.execute(select(Document).where(Document.file_hash == file_hash))
    duplicate = existing.scalar_one_or_none()
    if duplicate:
        spool.close()
        logger.info("duplicate_detected", file_hash=file_hash, original_id=str(duplicate.id))
        return DocumentIngestResponse(
            id=duplicate.id,
            file_name=duplicate.file_name,
            file_hash=duplicate.file_hash,
            file_size=duplicate.file_size,
            mime_type=duplicate.mime_type,
            status=duplicate.status,
            is_duplicate=True,
            duplicate_of=duplicate.id,
            pipeline_queued=False,
            created_at=duplicate.created_at,
        )

    # Extension allowlist check
    ext = Path(file.filename or "").suffix.lower()
    allowed_result = await db.execute(
        select(FileExtensionAllowlist).where(
            FileExtensionAllowlist.extension == ext,
            FileExtensionAllowlist.is_allowed,
        )
    )
    is_allowed = (
        allowed_result.scalar_one_or_none() is not None or ext in DEFAULT_ALLOWED_EXTENSIONS
    )

    # Store to MinIO (streaming for large files so RAM is not doubled)
    storage_path = f"documents/{file_hash[:2]}/{file_hash[2:4]}/{file_hash}"
    try:
        from app.storage import upload_file, upload_stream

        if file_size <= _INLINE_LIMIT:
            await asyncio.to_thread(
                upload_file,
                content,
                storage_path,
                file.content_type or "application/octet-stream",
            )
        else:
            await asyncio.to_thread(
                upload_stream,
                spool,
                file_size,
                storage_path,
                file.content_type or "application/octet-stream",
            )
    except Exception as e:
        logger.warning("minio_upload_failed", error=str(e), path=storage_path)
    finally:
        spool.close()

    # Fast type detection: extension → MIME → manual override (in that priority order)
    mime_type_str = file.content_type or "application/octet-stream"
    fast_type, fast_source = _quick_detect_doc_type(file.filename or "", mime_type_str)

    # Determine the effective doc_type to persist immediately:
    # 1. Manual override (user explicitly chose) → highest priority
    # 2. Requested type without override (user pre-filled from extension) → use it
    # 3. Fast detection from extension → set without override flag
    # 4. None → AI will classify later
    effective_doc_type: str | None = None
    effective_confidence: float | None = None
    effective_source: str | None = None

    if requested_doc_type and manual_doc_type_override:
        effective_doc_type = requested_doc_type
        effective_confidence = 1.0
        effective_source = "manual"
    elif requested_doc_type:
        effective_doc_type = requested_doc_type
        effective_confidence = 0.85
        effective_source = "suggested"
    elif fast_type:
        effective_doc_type = fast_type
        effective_confidence = 0.9
        effective_source = fast_source

    # Resolve optional project / construction-object tags to canonical rows.
    project_id = None
    object_id = None
    if project or site_object:
        from app.domain.projects import get_or_create_object, get_or_create_project

        project_id = await get_or_create_project(db, project)
        object_id = await get_or_create_object(db, site_object, project_id=project_id)

    initial_status = DocumentStatus.ingested if is_allowed else DocumentStatus.suspicious
    initial_metadata: dict | None = None
    meta_draft: dict = {}
    if requested_doc_type and manual_doc_type_override:
        meta_draft["manual_doc_type_override"] = True
    # Preserve explicit True OR False from UI; omit only when caller did not pass auto_verify (None).
    if auto_verify is not None:
        meta_draft["auto_verify"] = bool(auto_verify)
    if effective_source:
        meta_draft["doc_type_source"] = effective_source
    if vectorize_drawing:
        meta_draft["vectorize_drawing"] = True
        meta_draft["vectorize_method"] = vectorize_method or "auto"
        meta_draft["pdf_dpi"] = pdf_dpi
        if sheet_format:
            meta_draft["sheet_format"] = sheet_format
        if pdf_pages:
            meta_draft["pdf_pages"] = pdf_pages
        if auto_upscale is not None:
            meta_draft["auto_upscale"] = bool(auto_upscale)
    if run_ntd_check:
        meta_draft["run_ntd_check"] = True
    if check_prices:
        meta_draft["check_prices"] = True
    if create_spec_table:
        meta_draft["create_spec_table"] = True
    if supplier_id is not None:
        meta_draft["supplier_id"] = str(supplier_id)
    if not unpack_archives:
        meta_draft["unpack_archives"] = False
    if meta_draft:
        initial_metadata = meta_draft

    doc = Document(
        file_name=file.filename or "unknown",
        file_hash=file_hash,
        file_size=file_size,
        mime_type=mime_type_str,
        storage_path=storage_path,
        source_channel=source_channel,
        status=initial_status,
        doc_type=effective_doc_type,
        doc_type_confidence=effective_confidence,
        metadata_=initial_metadata,
        owner_sub=current_user.sub,
        project_id=project_id,
        object_id=object_id,
    )
    db.add(doc)
    await db.flush()

    if not is_allowed:
        quarantine_entry = QuarantineEntry(
            document_id=doc.id,
            reason="extension_not_allowed",
            original_filename=file.filename or "unknown",
            detected_mime=file.content_type,
        )
        db.add(quarantine_entry)
        await log_action(
            db,
            action="doc.quarantine",
            entity_type="document",
            entity_id=doc.id,
            details={
                "filename": doc.file_name,
                "extension": ext,
                "reason": "extension_not_allowed",
            },
        )
        await add_timeline_event(
            db,
            entity_type="document",
            entity_id=doc.id,
            event_type="quarantined",
            summary=f"Файл помещён в карантин: {doc.file_name} (расширение {ext} не разрешено)",
            actor="system",
        )
        await db.commit()
        logger.info("document_quarantined", doc_id=str(doc.id), ext=ext)
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=202,
            content={
                "quarantined": True,
                "document_id": str(doc.id),
                "reason": "extension_not_allowed",
                "extension": ext,
            },
        )

    await log_action(db, action="doc.ingest", entity_type="document", entity_id=doc.id)
    if source_channel == "chat" and chat_session_id is not None:
        await append_chat_attachment(
            db,
            session_id=chat_session_id,
            message_id=None,
            document_id=doc.id,
            file_name=doc.file_name,
            mime_type=doc.mime_type,
            size_bytes=doc.file_size,
            metadata={"source": "ingest"},
        )
    await add_timeline_event(
        db,
        entity_type="document",
        entity_id=doc.id,
        event_type="ingested",
        summary=f"Document ingested: {doc.file_name}",
        actor="system",
    )

    memory_seed_done = False
    try:
        from app.domain.memory_builder import build_document_memory_async

        memory_result = await build_document_memory_async(db, doc, text=doc.file_name)
        memory_seed_done = True
        await add_timeline_event(
            db,
            entity_type="document",
            entity_id=doc.id,
            event_type="memory_indexed",
            summary="Document added to graph memory",
            actor="system",
            details=memory_result.__dict__,
        )
    except Exception as e:
        logger.warning("memory_index_failed", doc_id=str(doc.id), error=str(e))

    pipeline_queued = False
    processing_job: DocumentProcessingJob | None = None
    if auto_process:
        processing_job = await _create_processing_job(
            db,
            doc,
            status="queued",
            current_step="classification",
            memory_seed_done=memory_seed_done,
        )
    else:
        # auto_process=False: only embedding runs; mark full pipeline steps as skipped
        processing_job = await _create_processing_job(
            db,
            doc,
            status="queued",
            current_step="embedding",
            memory_seed_done=memory_seed_done,
        )
        skip_keys = {"classification", "extraction", "sql_records", "memory_graph"}
        if not memory_seed_done:
            skip_keys.add("memory_seed")
        processing_job.pipeline_steps = [
            {**step, "status": "skipped"} if step.get("key") in skip_keys else step
            for step in (processing_job.pipeline_steps or [])
        ]

    await db.commit()

    logger.info("document_ingested", doc_id=str(doc.id), file_name=doc.file_name)

    file_ext_lower = Path(doc.file_name or "").suffix.lower()
    child_document_ids: list[uuid.UUID] = []
    created_drawing_id: uuid.UUID | None = None
    created_cad_generation_id: uuid.UUID | None = None
    created_spec_table_id: uuid.UUID | None = None
    archive_unpacked_container = False

    # Inherited batch metadata propagated to child documents extracted from archives/emails
    inherited_child_meta: dict = {}
    for opt_key in (
        "auto_verify",
        "vectorize_drawing",
        "vectorize_method",
        "sheet_format",
        "pdf_dpi",
        "pdf_pages",
        "auto_upscale",
        "run_ntd_check",
        "check_prices",
    ):
        if doc.metadata_ and opt_key in doc.metadata_:
            inherited_child_meta[opt_key] = doc.metadata_[opt_key]

    # .eml / .msg → split out embedded attachments as linked child documents
    if unpack_archives and file_ext_lower in {".eml", ".msg"}:
        try:
            children = await _ingest_eml_attachments(
                db,
                doc,
                content,
                owner_sub=doc.owner_sub,
                department_id=doc.department_id,
            )
            if children:
                for child in children:
                    if project_id and not child.project_id:
                        child.project_id = project_id
                    if object_id and not child.object_id:
                        child.object_id = object_id
                    if inherited_child_meta:
                        child.metadata_ = {**(child.metadata_ or {}), **inherited_child_meta}
                    child_document_ids.append(child.id)
                await db.commit()
                if auto_process:
                    from app.tasks.extraction import process_document as _process_doc

                    for child in children:
                        try:
                            _process_doc.delay(str(child.id))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "eml_attachment_queue_failed",
                                doc_id=str(child.id),
                                error=str(exc),
                            )
                logger.info(
                    "eml_attachments_ingested",
                    doc_id=str(doc.id),
                    count=len(children),
                )
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            logger.warning("eml_attachment_split_failed", doc_id=str(doc.id), error=str(exc))

    # Archives (.zip, .tar, .tgz, .gz, .bz2, .xz, .7z) → safely unpack entries as linked child documents
    from app.domain.file_types import ARCHIVE_UNPACK_EXTENSIONS as _ARCHIVE_EXTS

    if unpack_archives and file_ext_lower in _ARCHIVE_EXTS:
        try:
            import mimetypes as _mimetypes

            from app.storage import upload_file as _upload_file

            max_files = 100
            max_total_bytes = max(512, settings.max_upload_size_mb or 512) * 1024 * 1024
            if not content and doc.storage_path:
                from app.storage import download_file as _download_file

                content = await asyncio.to_thread(_download_file, doc.storage_path)

            extracted_entries = await asyncio.to_thread(
                _extract_archive_entries_sync,
                content,
                doc.file_name or "",
                file_ext_lower,
                max_files,
                max_total_bytes,
            )

            archive_children: list[Document] = []
            for base_name, child_bytes in extracted_entries:
                child_hash = hashlib.sha256(child_bytes).hexdigest()
                existing_child = (
                    await db.execute(select(Document).where(Document.file_hash == child_hash))
                ).scalar_one_or_none()
                if existing_child:
                    child_document_ids.append(existing_child.id)
                    continue
                child_mime = _mimetypes.guess_type(base_name)[0] or "application/octet-stream"
                child_id = uuid.uuid4()
                child_path = f"documents/{child_hash[:2]}/{child_hash[2:4]}/{child_hash}"
                try:
                    await asyncio.to_thread(
                        _upload_file, child_bytes, child_path, content_type=child_mime
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "archive_child_upload_failed",
                        parent_doc_id=str(doc.id),
                        file_name=base_name,
                        error=str(exc),
                    )
                child_fast_type, child_fast_source = _quick_detect_doc_type(base_name, child_mime)
                child_meta = {
                    "extracted_from_archive": str(doc.id),
                    "extracted_from_zip": str(doc.id),
                    **inherited_child_meta,
                }
                if child_fast_source:
                    child_meta["doc_type_source"] = child_fast_source
                child_doc = Document(
                    id=child_id,
                    file_name=base_name,
                    file_hash=child_hash,
                    file_size=len(child_bytes),
                    mime_type=child_mime,
                    storage_path=child_path,
                    source_channel=doc.source_channel,
                    owner_sub=doc.owner_sub,
                    department_id=doc.department_id,
                    project_id=project_id,
                    object_id=object_id,
                    doc_type=child_fast_type,
                    doc_type_confidence=0.9 if child_fast_type else None,
                    status=DocumentStatus.ingested,
                    metadata_=child_meta,
                )
                db.add(child_doc)
                db.add(
                    DocumentLink(
                        document_id=child_id,
                        linked_entity_type="document",
                        linked_entity_id=doc.id,
                        link_type="attachment",
                    )
                )
                archive_children.append(child_doc)
                child_document_ids.append(child_id)

            if archive_children or child_document_ids:
                archive_unpacked_container = True
                doc.status = DocumentStatus.approved
                doc.metadata_ = {
                    **(doc.metadata_ or {}),
                    "zip_extracted_count": len(archive_children),
                    "archive_extracted_count": len(archive_children),
                }
                if processing_job is not None:
                    processing_job.status = "done"
                    processing_job.current_step = "done"
                    processing_job.finished_at = datetime.now(UTC)
                    processing_job.pipeline_steps = [
                        {**step, "status": "done"}
                        if step.get("key") in {"store", "memory_seed"}
                        else {**step, "status": "skipped"}
                        for step in (processing_job.pipeline_steps or [])
                    ]
                await db.commit()
                if auto_process and archive_children:
                    from app.tasks.extraction import process_document as _process_doc

                    for child in archive_children:
                        try:
                            _process_doc.delay(str(child.id))
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "archive_child_queue_failed", doc_id=str(child.id), error=str(exc)
                            )
                    pipeline_queued = True
                logger.info(
                    "archive_entries_ingested",
                    doc_id=str(doc.id),
                    ext=file_ext_lower,
                    count=len(archive_children),
                )
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            logger.warning(
                "archive_unpack_failed", doc_id=str(doc.id), ext=file_ext_lower, error=str(exc)
            )

    # Only unambiguous vector/CAD formats auto-route to drawing creation (see
    # DRAWING_AUTO_ROUTE_EXTENSIONS). When auto_process=True, process_document ->
    # extract_drawing_document owns the single GPU analysis run (avoid double VLM run).
    fmt = file_ext_lower.lstrip(".")
    if fmt in DRAWING_AUTO_ROUTE_EXTENSIONS:
        try:
            from app.services.drawing_service import create_and_analyze_drawing

            file_bytes = content
            if not file_bytes and doc.storage_path:
                from app.storage import download_file

                file_bytes = await asyncio.to_thread(download_file, doc.storage_path)
            drawing, drawing_task_id = await create_and_analyze_drawing(
                file_bytes=file_bytes,
                filename=doc.file_name or "",
                fmt=fmt,
                db=db,
                document_id=doc.id,
                is_confidential=True,
                allow_cloud=False,
                max_views=6,
                created_by="document_ingest",
                existing_storage_path=doc.storage_path,
                enqueue_analysis=not auto_process,
            )
            created_drawing_id = drawing.id
            logger.info(
                "drawing_record_created_on_ingest",
                doc_id=str(doc.id),
                drawing_id=str(drawing.id),
                task_id=drawing_task_id,
                enqueued=not auto_process,
            )
        except Exception as e:
            logger.warning("drawing_auto_queue_failed", doc_id=str(doc.id), error=str(e))

    # Optional live Spec-table creation for uploaded spreadsheets/CSV
    from app.domain.file_types import TABULAR_SPEC_EXTENSIONS as _TABULAR_EXTS

    if create_spec_table and file_ext_lower in _TABULAR_EXTS:
        try:
            spec_id = await _create_spec_table_from_upload(
                db=db,
                doc=doc,
                content=content,
                owner_sub=current_user.sub,
            )
            if spec_id is not None:
                created_spec_table_id = spec_id
                doc.metadata_ = {**(doc.metadata_ or {}), "spec_table_id": str(spec_id)}
                await db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ingest_spec_table_failed", doc_id=str(doc.id), error=str(exc))

    # When user pinned type=drawing and enabled vectorize_drawing on a raster/PDF,
    # kick off CAD vectorization immediately so UI receives cad_generation_id right away.
    from app.domain.file_types import is_vectorizable_drawing_filename as _is_vec_drawing

    if (
        vectorize_drawing
        and effective_doc_type == "drawing"
        and manual_doc_type_override
        and _is_vec_drawing(doc.file_name)
    ):
        try:
            from app.services.drawing_vectorize_bridge import enqueue_drawing_vectorization_async

            gen, _task_id = await enqueue_drawing_vectorization_async(
                db,
                storage_path=doc.storage_path,
                filename=doc.file_name or "drawing",
                owner_sub=current_user.sub,
                source_document_id=doc.id,
                drawing_id=created_drawing_id,
                vectorize_method=vectorize_method or "auto",
                sheet_format=sheet_format,
                pdf_dpi=pdf_dpi,
                pdf_pages=pdf_pages,
                auto_upscale=auto_upscale,
            )
            if gen is not None:
                created_cad_generation_id = gen.id
        except Exception as exc:  # noqa: BLE001
            logger.warning("ingest_vectorize_enqueue_failed", doc_id=str(doc.id), error=str(exc))

    if auto_process and not archive_unpacked_container:
        # Auto-trigger extraction pipeline
        try:
            from app.tasks.extraction import process_document

            task = process_document.delay(str(doc.id))
            if processing_job:
                processing_job.celery_task_id = str(task.id) if task else None
                await db.commit()
            pipeline_queued = True
            logger.info("extraction_queued", doc_id=str(doc.id))
        except Exception as e:
            if processing_job:
                processing_job.status = "failed"
                processing_job.error = str(e)
                processing_job.pipeline_steps = _mark_pipeline_step(
                    processing_job.pipeline_steps,
                    "classification",
                    "failed",
                )
                processing_job.finished_at = datetime.now(UTC)
                processing_job.current_step = "classification"
                await db.commit()
            logger.warning("extraction_queue_failed", doc_id=str(doc.id), error=str(e))

    # Embedding is triggered at the END of extraction to avoid loading both OCR and
    # embedding models simultaneously. Schedule here when extraction does not run
    # (auto_process=False or unpacked archive container whose children run instead).
    if not auto_process or archive_unpacked_container:
        try:
            from app.tasks.embedding import embed_document

            embed_document.delay(str(doc.id))
        except Exception as e:
            logger.warning("embed_queue_failed", doc_id=str(doc.id), error=str(e))

    return DocumentIngestResponse(
        id=doc.id,
        file_name=doc.file_name,
        file_hash=doc.file_hash,
        file_size=doc.file_size,
        mime_type=doc.mime_type,
        status=doc.status,
        pipeline_queued=pipeline_queued,
        created_at=doc.created_at,
        detected_type=effective_doc_type,
        detected_type_source=effective_source,
        child_document_ids=child_document_ids,
        drawing_id=created_drawing_id,
        cad_generation_id=created_cad_generation_id,
        spec_table_id=created_spec_table_id,
    )


# ── doc.list / doc.workspace ─────────────────────────────────────────────────


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    status: DocumentStatus | None = None,
    doc_type: DocumentType | None = None,
    source_channel: str | None = None,
    search: str | None = None,
    offset: int = 0,
    limit: int = Query(50, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.list — List documents with filters."""
    query = select(Document)

    if status:
        query = query.where(Document.status == status)
    if doc_type:
        query = query.where(Document.doc_type == doc_type)
    if source_channel:
        query = query.where(Document.source_channel == source_channel)
    if search:
        query = query.where(Document.file_name.ilike(f"%{search}%"))

    # Row-level visibility: hide other departments' owned documents from non-managers.
    clause = await document_visibility_filter(db, current_user)
    if clause is not None:
        query = query.where(clause)

    # Count
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    # Fetch
    query = query.order_by(Document.created_at.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    items = result.scalars().all()

    return DocumentListResponse(items=items, total=total, offset=offset, limit=limit)


@router.get("/workspace", response_model=DocumentWorkspaceResponse)
async def list_document_workspace(
    status: DocumentStatus | None = None,
    doc_type: DocumentType | None = None,
    source_channel: str | None = None,
    search: str | None = None,
    sort_by: str = Query("created_desc", pattern="^(created_desc|created_asc|updated_desc)$"),
    offset: int = 0,
    limit: int = Query(50, le=2000),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.workspace — List documents with compact pipeline summaries.

    sort_by:
      created_desc — newest uploaded first (default, registry view)
      created_asc  — oldest uploaded first (processing-queue order, FIFO)
      updated_desc — most recently changed first (active processing bubbles up)
    """
    query = select(Document)

    if status:
        query = query.where(Document.status == status)
    if doc_type:
        query = query.where(Document.doc_type == doc_type)
    if source_channel:
        query = query.where(Document.source_channel == source_channel)
    if search:
        query = query.where(
            or_(
                Document.file_name.ilike(f"%{search}%"),
                Document.file_hash.ilike(f"%{search}%"),
            )
        )

    clause = await document_visibility_filter(db, current_user)
    if clause is not None:
        query = query.where(clause)

    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0

    order_col = {
        "created_asc": Document.created_at.asc(),
        "updated_desc": Document.updated_at.desc(),
    }.get(sort_by, Document.created_at.desc())

    result = await db.execute(query.order_by(order_col).offset(offset).limit(limit))
    docs = result.scalars().all()

    # status_counts и type_counts скоупированы под те же фильтры + visibility
    base_subq = query.subquery()
    status_counts_result = await db.execute(
        select(base_subq.c.status, func.count()).select_from(base_subq).group_by(base_subq.c.status)
    )
    status_counts = {
        s.value if hasattr(s, "value") else str(s): int(count)
        for s, count in status_counts_result.all()
    }
    type_counts_result = await db.execute(
        select(base_subq.c.doc_type, func.count())
        .select_from(base_subq)
        .where(base_subq.c.doc_type.is_not(None))
        .group_by(base_subq.c.doc_type)
    )
    doc_type_counts = {
        dt.value if hasattr(dt, "value") else str(dt): int(count)
        for dt, count in type_counts_result.all()
    }

    doc_ids = [doc.id for doc in docs]
    pipeline_by_id = await _batch_pipeline_status(db, doc_ids)
    items = [DocumentWorkspaceItem(document=doc, pipeline=pipeline_by_id[doc.id]) for doc in docs]
    return DocumentWorkspaceResponse(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        status_counts=status_counts,
        doc_type_counts=doc_type_counts,
    )


# ── doc.pipeline-current ─────────────────────────────────────────────────────


@router.get("/pipeline-current")
async def get_pipeline_current(
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(get_current_user),
):
    """Return the document currently being processed on the GPU.

    Finds the running job with the most recently updated timestamp —
    this is the task that last committed (i.e. holds the GPU right now).
    Returns null when nothing is being processed.
    """
    result = await db.execute(
        select(Document, DocumentProcessingJob)
        .join(DocumentProcessingJob, DocumentProcessingJob.document_id == Document.id)
        .where(
            Document.status.in_(["extracting", "classifying"]),
            DocumentProcessingJob.status == "running",
        )
        .order_by(DocumentProcessingJob.updated_at.desc())
        .limit(1)
    )
    row = result.first()
    if not row:
        return {"document": None, "pipeline": None}
    doc, job = row
    pipeline = await _pipeline_status_for_document(db, doc.id)
    return {
        "document": {
            "id": str(doc.id),
            "file_name": doc.file_name,
            "status": doc.status.value if hasattr(doc.status, "value") else doc.status,
            "doc_type": doc.doc_type.value
            if doc.doc_type and hasattr(doc.doc_type, "value")
            else doc.doc_type,
        },
        "pipeline": pipeline,
    }


# ── doc.all-ids ──────────────────────────────────────────────────────────────


@router.get("/all-ids")
async def list_all_document_ids(
    status: DocumentStatus | None = None,
    doc_type: DocumentType | None = None,
    source_channel: str | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Return all document UUIDs matching the given filters (max 5 000).

    Used by the frontend 'select all' feature to select beyond the page limit
    without loading full document objects.
    """
    query = select(Document.id)
    if status:
        query = query.where(Document.status == status)
    if doc_type:
        query = query.where(Document.doc_type == doc_type)
    if source_channel:
        query = query.where(Document.source_channel == source_channel)
    if search:
        query = query.where(
            or_(
                Document.file_name.ilike(f"%{search}%"),
                Document.file_hash.ilike(f"%{search}%"),
            )
        )
    clause = await document_visibility_filter(db, current_user)
    if clause is not None:
        query = query.where(clause)
    result = await db.execute(query.order_by(Document.created_at.desc()).limit(5000))
    ids = [str(row) for row in result.scalars().all()]
    return {"ids": ids, "total": len(ids)}


# ── doc.invoice ──────────────────────────────────────────────────────────────


@router.get("/{document_id}/invoice")
async def get_document_invoice(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Return invoice with line items for a document."""
    from sqlalchemy.orm import selectinload as _sil

    from app.db.models import Invoice, InvoiceLine  # noqa: F401

    # Try direct FK first (invoice.document_id), then via DocumentLink
    inv_result = await db.execute(
        select(Invoice).where(Invoice.document_id == document_id).options(_sil(Invoice.lines))
    )
    invoice = inv_result.scalar_one_or_none()

    if not invoice:
        link_result = await db.execute(
            select(DocumentLink).where(
                DocumentLink.document_id == document_id,
                DocumentLink.linked_entity_type == "invoice",
            )
        )
        link = link_result.scalar_one_or_none()
        if link:
            inv_result2 = await db.execute(
                select(Invoice)
                .where(Invoice.id == link.linked_entity_id)
                .options(_sil(Invoice.lines))
            )
            invoice = inv_result2.scalar_one_or_none()

    if invoice:
        return {
            "id": str(invoice.id),
            "preview": False,
            "invoice_number": invoice.invoice_number,
            "invoice_date": invoice.invoice_date.date().isoformat()
            if invoice.invoice_date
            else None,
            "due_date": invoice.due_date.date().isoformat() if invoice.due_date else None,
            "currency": invoice.currency,
            "subtotal": float(invoice.subtotal) if invoice.subtotal is not None else None,
            "tax_amount": float(invoice.tax_amount) if invoice.tax_amount is not None else None,
            "total_amount": float(invoice.total_amount)
            if invoice.total_amount is not None
            else None,
            "status": invoice.status.value if invoice.status else None,
            "lines": [
                {
                    "id": str(ln.id),
                    "line_number": ln.line_number,
                    "sku": ln.sku,
                    "description": ln.description,
                    "quantity": float(ln.quantity) if ln.quantity is not None else None,
                    "unit": ln.unit,
                    "unit_price": float(ln.unit_price) if ln.unit_price is not None else None,
                    "amount": float(ln.amount) if ln.amount is not None else None,
                    "tax_rate": float(ln.tax_rate) if ln.tax_rate is not None else None,
                    "tax_amount": float(ln.tax_amount) if ln.tax_amount is not None else None,
                    "confidence": float(ln.confidence) if ln.confidence is not None else None,
                }
                for ln in sorted(invoice.lines, key=lambda x: x.line_number)
            ],
        }

    # No confirmed Invoice yet — return preview from extraction structured_data
    ext_result = await db.execute(
        select(DocumentExtraction)
        .where(DocumentExtraction.document_id == document_id)
        .order_by(DocumentExtraction.created_at.desc())
        .limit(1)
    )
    extraction = ext_result.scalar_one_or_none()
    if not extraction or not extraction.structured_data:
        raise HTTPException(status_code=404, detail="No invoice found for this document")

    data = extraction.structured_data
    lines_raw = data.get("lines") or []
    return {
        "id": None,
        "preview": True,
        "invoice_number": data.get("invoice_number"),
        "invoice_date": data.get("invoice_date"),
        "due_date": data.get("due_date"),
        "currency": data.get("currency"),
        "subtotal": data.get("subtotal"),
        "tax_amount": data.get("tax_amount"),
        "total_amount": data.get("total_amount"),
        "status": "preview",
        "lines": [
            {
                "id": None,
                "line_number": ln.get("line_number", i + 1),
                "sku": ln.get("sku"),
                "description": ln.get("description"),
                "quantity": ln.get("quantity"),
                "unit": ln.get("unit"),
                "unit_price": ln.get("unit_price"),
                "amount": ln.get("amount"),
                "tax_rate": ln.get("tax_rate"),
                "tax_amount": ln.get("tax_amount"),
                "confidence": None,
            }
            for i, ln in enumerate(lines_raw)
        ],
    }


# ── doc.get ──────────────────────────────────────────────────────────────────


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.get — Get document with extractions and links."""
    visibility = await document_visibility_filter(db, current_user)
    stmt = (
        select(Document)
        .where(Document.id == document_id)
        .options(
            selectinload(Document.extractions).selectinload(DocumentExtraction.fields),
            selectinload(Document.links),
        )
    )
    if visibility is not None:
        stmt = stmt.where(visibility)
    result = await db.execute(stmt)
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    out = DocumentOut.model_validate(doc)
    preview = await _stored_text(db, doc.id)
    if preview:
        out.text_preview = preview[:_PREVIEW_CHARS]
        if len(preview) > _PREVIEW_CHARS:
            out.text_hint = "Начало текста; весь текст — documents.read (offset/limit)."
    else:
        out.text_hint = "Текст — documents.read; повторная обработка (extract) не нужна."
    return out


_PREVIEW_CHARS = 1500


async def _stored_text(db: AsyncSession, document_id: uuid.UUID) -> str:
    """Text the pipeline already stored: OCR chunks, else the extraction's text."""
    chunks = list(
        await db.scalars(
            select(DocumentChunk.text)
            .where(DocumentChunk.document_id == document_id)
            .order_by(DocumentChunk.chunk_index)
        )
    )
    text = "\n\n".join(c for c in chunks if c)
    if text.strip():
        return text
    extraction = await db.scalar(
        select(DocumentExtraction)
        .where(DocumentExtraction.document_id == document_id)
        .order_by(DocumentExtraction.created_at.desc())
        .limit(1)
    )
    raw = extraction.raw_output if extraction is not None else None
    if isinstance(raw, dict) and isinstance(raw.get("text"), str):
        return raw["text"]
    return ""


class DocumentTextOut(BaseModel):
    document_id: uuid.UUID
    file_name: str
    source: str
    total_chars: int
    offset: int
    text: str
    next_offset: int | None
    pages_total: int | None = None
    # Pages with no text layer (scans): their content is not in ``text``.
    pages_without_text: list[int] = []
    warning: str | None = None


@router.get("/{document_id}/text", response_model=DocumentTextOut)
async def read_document_text(
    document_id: uuid.UUID,
    offset: int = Query(0, ge=0),
    limit: int = Query(12000, ge=200, le=100000),
    page: int | None = Query(None, ge=1, description="1-based page number to read"),
    page_from: int | None = Query(None, ge=1, description="1-based start page"),
    page_to: int | None = Query(None, ge=1, description="1-based end page (inclusive)"),
    query: str | None = Query(None, description="Search term to jump to matching passages"),
    sheet: str | None = Query(None, description="Excel sheet name to read"),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.read — Read a document's text (PDF text layer, OCR chunks or extraction).

    Supports character offset/limit, 1-based page selection (``page`` or
    ``page_from..page_to``), and within-document passage search (``query``).
    Merges OCR chunks when a PDF mixes text and scanned pages.
    """
    visibility = await document_visibility_filter(db, current_user)
    stmt = select(Document).where(Document.id == document_id)
    if visibility is not None:
        stmt = stmt.where(visibility)
    doc = (await db.execute(stmt)).scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")

    text, source = "", "none"
    pages_total: int | None = None
    blank_pages: list[int] = []
    pdf_pages: list[tuple[int, str]] = []
    if doc.mime_type == "application/pdf":
        try:
            from app.ai.pdf_processor import extract_pdf
            from app.storage import download_file

            pdf = extract_pdf(download_file(doc.storage_path), render_pages=False)
            text = pdf.full_text or ""
            source = "pdf_text_layer" if text.strip() else source
            pages_total = pdf.page_count
            blank_pages = [p.page_number + 1 for p in pdf.pages if not p.text.strip()]
            pdf_pages = [(p.page_number + 1, p.text or "") for p in pdf.pages]
        except Exception:  # noqa: BLE001 — fall through to stored text
            text = ""
    elif not (doc.mime_type or "").startswith("image/") and getattr(doc, "storage_path", None):
        try:
            from app.ai.universal_file_reader import extract_universal_document_text
            from app.storage import download_file

            universal = extract_universal_document_text(
                download_file(doc.storage_path),
                file_name=doc.file_name or "",
                mime_type=doc.mime_type or "",
                sheet=sheet,
            )
            if universal.text.strip():
                text = universal.text
                source = f"universal:{universal.detected_format}"
                pages_total = universal.pages_or_sheets
        except Exception:  # noqa: BLE001 — fall through to stored chunks/extraction
            text = ""

    # Load stored OCR chunks / cached OCR text if text is empty OR if PDF has blank scanned pages
    ocr_text = ""
    if not text.strip() or blank_pages:
        chunks = list(
            await db.scalars(
                select(DocumentChunk.text)
                .where(DocumentChunk.document_id == document_id)
                .order_by(DocumentChunk.chunk_index)
            )
        )
        ocr_text = "\n\n".join(c for c in chunks if c)
        if not ocr_text.strip() and getattr(doc, "storage_path", None):
            try:
                from app.storage import download_file

                raw_cache = download_file(f"{doc.storage_path}.ocr.txt")
                if raw_cache:
                    ocr_text = raw_cache.decode("utf-8", errors="replace").strip()
            except Exception:
                pass

    if not text.strip() and ocr_text.strip() and ocr_text.strip() != (doc.file_name or "").strip():
        text = ocr_text
        source = "ocr_chunks"
    elif source == "pdf_text_layer" and blank_pages and len(ocr_text.strip()) > len(text.strip()):
        # Mixed text+scan PDF where OCR captured the scanned pages too
        text = ocr_text
        source = "ocr_chunks"
        blank_pages = []

    if not text.strip():
        extraction = await db.scalar(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == document_id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        )
        raw = extraction.raw_output if extraction is not None else None
        if isinstance(raw, dict) and isinstance(raw.get("text"), str):
            text = raw["text"]
        elif raw:
            text = json.dumps(raw, ensure_ascii=False)
        source = "extraction" if text.strip() else source
    if not text.strip() and getattr(doc, "storage_path", None):
        try:
            from app.ai.universal_file_reader import extract_universal_document_text
            from app.storage import download_file

            raw_bytes = download_file(doc.storage_path)
            universal = extract_universal_document_text(
                raw_bytes,
                file_name=doc.file_name,
                mime_type=doc.mime_type,
                sheet=sheet,
            )
            if universal and universal.text.strip():
                text = universal.text
                source = universal.source
                if pages_total is None and universal.pages_total is not None:
                    pages_total = universal.pages_total
        except Exception:  # noqa: BLE001 — fall through to 422
            pass
    if not text.strip():
        raise HTTPException(status_code=422, detail="No text available for this document")

    # Page-range selection when PDF pages are available
    if (
        (page is not None or page_from is not None or page_to is not None)
        and pdf_pages
        and source == "pdf_text_layer"
    ):
        p_start = page if page is not None else (page_from or 1)
        p_end = page if page is not None else (page_to or len(pdf_pages))
        selected = [
            f"--- Стр. {pnum} ---\n{ptxt}" for pnum, ptxt in pdf_pages if p_start <= pnum <= p_end
        ]
        if selected:
            text = "\n\n".join(selected)

    # Within-document passage search when `query` is provided
    if query and query.strip():
        import re as _re

        needle = query.strip()
        matches = [m.start() for m in _re.finditer(_re.escape(needle), text, flags=_re.IGNORECASE)]
        if matches:
            snippets: list[str] = []
            used_until = -1
            for pos in matches:
                s = max(0, pos - 350)
                e = min(len(text), pos + len(needle) + 450)
                if s < used_until:
                    continue
                snippets.append(text[s:e].strip())
                used_until = e
                if sum(len(x) for x in snippets) >= limit:
                    break
            text = "\n\n[...]\n\n".join(snippets)
            offset = 0

    slice_text = text[offset : offset + limit]
    end = offset + len(slice_text)
    warning = None
    if source == "pdf_text_layer" and blank_pages:
        warning = (
            f"Страницы {', '.join(map(str, blank_pages))} из {pages_total} — сканы без "
            "текстового слоя: их содержимого в этом тексте нет. Если ответ может быть "
            "там, скажи об этом пользователю, а не делай вывод, что в документе этого нет."
        )
    return DocumentTextOut(
        document_id=doc.id,
        file_name=doc.file_name,
        source=source,
        total_chars=len(text),
        offset=offset,
        text=slice_text,
        next_offset=end if end < len(text) else None,
        pages_total=pages_total,
        pages_without_text=blank_pages if source == "pdf_text_layer" else [],
        warning=warning,
    )


@router.delete("/bulk-delete", response_model=DocumentBulkDeleteResponse)
async def bulk_delete_documents(
    payload: DocumentBulkDeleteRequest,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.manager)),
):
    """Skill: doc.bulk_delete — Hard-delete selected documents and derived records."""
    result = await hard_delete_documents(
        db,
        payload.document_ids,
        delete_files=payload.delete_files,
    )
    for item in result["results"]:
        if int(item.get("deleted") or 0):
            await log_action(
                db,
                action="doc.delete",
                entity_type="document",
                entity_id=uuid.UUID(str(item["document_id"])),
                details={k: v for k, v in item.items() if isinstance(v, int)},
            )
    await db.commit()
    return DocumentBulkDeleteResponse(
        deleted=int(result["deleted"]),
        missing=int(result["missing"]),
        results=[_delete_result_payload(item) for item in result["results"]],
    )


@router.post("/batch/process", response_model=DocumentBatchActionResponse)
async def batch_process_documents(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.batch_process — Trigger full processing for selected documents."""
    from app.tasks.extraction import process_document

    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        doc = await db.get(Document, document_id)
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        if doc.status == DocumentStatus.suspicious:
            results.append(
                DocumentBatchActionResult(
                    document_id=document_id,
                    status="skipped",
                    detail="quarantined",
                )
            )
            continue
        job = await _create_processing_job(
            db,
            doc,
            status="queued",
            current_step="classification",
            memory_seed_done=True,
        )
        task = process_document.delay(str(document_id), payload.force)
        job.celery_task_id = str(task.id) if task else None
        await db.commit()
        results.append(
            DocumentBatchActionResult(
                document_id=document_id,
                status="queued",
                task_id=task.id,
            )
        )
    return DocumentBatchActionResponse(action="process", results=results)


@router.post("/batch/classify", response_model=DocumentBatchActionResponse)
async def batch_classify_documents(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.batch_classify — Trigger classification for selected documents."""
    from app.tasks.extraction import classify_document as classify_task

    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        doc = await db.get(Document, document_id)
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        job = await _create_processing_job(
            db,
            doc,
            status="queued",
            current_step="classification",
            memory_seed_done=True,
        )
        task = classify_task.delay(str(document_id), payload.force)
        job.celery_task_id = str(task.id) if task else None
        await db.commit()
        results.append(
            DocumentBatchActionResult(
                document_id=document_id,
                status="queued",
                task_id=task.id,
            )
        )
    return DocumentBatchActionResponse(action="classify", results=results)


@router.post("/batch/embeddings-reindex", response_model=DocumentBatchActionResponse)
async def batch_reindex_document_embeddings(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.batch_embeddings_reindex — Queue embedding rebuild for selected documents."""
    from app.tasks.embedding import embed_document

    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        doc = await db.get(Document, document_id)
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        task = embed_document.delay(str(document_id))
        results.append(
            DocumentBatchActionResult(
                document_id=document_id,
                status="queued",
                task_id=task.id,
            )
        )
    return DocumentBatchActionResponse(action="embeddings-reindex", results=results)


@router.post("/batch/memory-rebuild", response_model=DocumentBatchActionResponse)
async def batch_rebuild_document_memory(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.batch_memory_rebuild — Rebuild graph memory for selected documents."""
    from app.domain.memory_builder import build_document_memory_async

    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        doc = await db.get(Document, document_id)
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        try:
            text = await _document_text_for_memory(db, doc)
            await build_document_memory_async(
                db,
                doc,
                text=text,
                build_scope=payload.build_scope,
                actor="user",
                rebuild=True,
            )
            await db.commit()
            results.append(DocumentBatchActionResult(document_id=document_id, status="completed"))
        except Exception as exc:
            await db.rollback()
            results.append(
                DocumentBatchActionResult(
                    document_id=document_id,
                    status="failed",
                    detail=str(exc),
                )
            )
    return DocumentBatchActionResponse(action="memory-rebuild", results=results)


@router.post("/batch/approve", response_model=DocumentBatchActionResponse)
async def batch_approve_documents(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Bulk-approve documents in needs_review (or ingested) and queue post-approval processing."""
    from app.tasks.extraction import process_approved_document

    visibility = await document_visibility_filter(db, current_user)
    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        stmt = select(Document).where(Document.id == document_id)
        if visibility is not None:
            stmt = stmt.where(visibility)
        doc = (await db.execute(stmt)).scalar_one_or_none()
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        if doc.status == DocumentStatus.approved:
            results.append(DocumentBatchActionResult(document_id=document_id, status="skipped"))
            continue
        doc.status = DocumentStatus.approved
        await add_timeline_event(
            db,
            entity_type="document",
            entity_id=document_id,
            event_type="approved",
            summary="Документ утверждён (массовое утверждение)",
            actor=current_user.sub or "user",
        )
        await db.commit()
        try:
            process_approved_document.delay(str(document_id))
            results.append(DocumentBatchActionResult(document_id=document_id, status="queued"))
        except Exception as exc:
            results.append(
                DocumentBatchActionResult(document_id=document_id, status="failed", detail=str(exc))
            )
    return DocumentBatchActionResponse(action="approve", results=results)


@router.post("/batch/ntd-check", response_model=DocumentBatchActionResponse)
async def batch_run_ntd_checks(
    payload: DocumentBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.batch_ntd_check — Run manual NTD checks for selected documents."""
    from app.api.ntd import _run_ntd_check
    from app.domain.ntd import NTDCheckRunRequest

    results: list[DocumentBatchActionResult] = []
    for document_id in payload.document_ids:
        doc = await db.get(Document, document_id)
        if not doc:
            results.append(DocumentBatchActionResult(document_id=document_id, status="missing"))
            continue
        try:
            await _run_ntd_check(
                db,
                NTDCheckRunRequest(
                    document_id=document_id,
                    triggered_by="manual",
                    actor="user",
                ),
            )
            results.append(DocumentBatchActionResult(document_id=document_id, status="completed"))
        except Exception as exc:
            await db.rollback()
            results.append(
                DocumentBatchActionResult(
                    document_id=document_id,
                    status="failed",
                    detail=str(exc),
                )
            )
    return DocumentBatchActionResponse(action="ntd-check", results=results)


@router.post("/dev/purge-all", response_model=DevelopmentPurgeResponse)
async def purge_all_documents_for_development(
    payload: DevelopmentPurgeRequest,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
):
    """Admin hard purge of all documents and every derived DB record.

    Gated by the ``admin`` role plus an exact confirmation phrase — those two
    checks are the authorization for this destructive data-management action, so
    it is available in every environment (the admin "Полная очистка" tool is
    surfaced in production settings).
    """
    if payload.confirm != "DELETE ALL DOCUMENT DATA":
        raise HTTPException(
            status_code=400,
            detail='Confirmation must equal "DELETE ALL DOCUMENT DATA"',
        )

    result = await purge_all_development_data(db, delete_files=payload.delete_files)
    await db.commit()
    return DevelopmentPurgeResponse(
        deleted=int(result["deleted"]),
        missing=int(result["missing"]),
        documents_seen=int(result["documents_seen"]),
        results=[_delete_result_payload(item) for item in result["results"]],
        warehouse={k: int(v) for k, v in (result.get("warehouse") or {}).items()},
    )


@router.post("/dev/purge-warehouse", response_model=WarehousePurgeResponse)
async def purge_warehouse(
    payload: WarehousePurgeRequest,
    db: AsyncSession = Depends(get_db),
    _user: UserInfo = Depends(require_role(UserRole.admin)),
):
    """Admin hard purge of all warehouse data (stock items, movements, receipts).

    Gated by the ``admin`` role plus an exact confirmation phrase. Leaves
    documents and the normalization catalog (canonical_items) untouched.
    """
    if payload.confirm != "DELETE ALL WAREHOUSE DATA":
        raise HTTPException(
            status_code=400,
            detail='Confirmation must equal "DELETE ALL WAREHOUSE DATA"',
        )

    counts = await purge_warehouse_data(db)
    await db.commit()
    return WarehousePurgeResponse(
        deleted=sum(counts.values()),
        counts={k: int(v) for k, v in counts.items()},
    )


# ── doc.management ──────────────────────────────────────────────────────────


@router.get("/{document_id}/management", response_model=DocumentManagementSummary)
async def get_document_management_summary(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.management — Read document pipeline, memory, graph and NTD status."""
    visibility = await document_visibility_filter(db, current_user)
    stmt = select(Document).where(Document.id == document_id).options(selectinload(Document.links))
    if visibility is not None:
        stmt = stmt.where(visibility)
    result = await db.execute(stmt)
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    pipeline = await _pipeline_status_for_document(db, document_id)
    return DocumentManagementSummary(document=doc, pipeline=pipeline, links=doc.links)


# ── doc.update ───────────────────────────────────────────────────────────────


@router.patch("/{document_id}", response_model=DocumentSummary)
async def update_document(
    document_id: uuid.UUID,
    payload: DocumentUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.update — Update document fields."""
    visibility = await document_visibility_filter(db, current_user)
    stmt = select(Document).where(Document.id == document_id)
    if visibility is not None:
        stmt = stmt.where(visibility)
    result = await db.execute(stmt)
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    update_data = payload.model_dump(exclude_unset=True)
    manual_override = update_data.pop("manual_doc_type_override", None)
    reject_reason = update_data.pop("reject_reason", None)
    for field, value in update_data.items():
        if field == "metadata_":
            doc.metadata_ = value
        else:
            setattr(doc, field, value)

    if reject_reason is not None:
        metadata = dict(doc.metadata_ or {})
        metadata["reject_reason"] = str(reject_reason).strip()
        doc.metadata_ = metadata

    if manual_override is not None:
        metadata = dict(doc.metadata_ or {})
        metadata["manual_doc_type_override"] = bool(manual_override)
        doc.metadata_ = metadata
    if "doc_type" in update_data and doc.doc_type and manual_override is not False:
        doc.doc_type_confidence = 1.0
        metadata = dict(doc.metadata_ or {})
        metadata["manual_doc_type_override"] = True
        doc.metadata_ = metadata

    await log_action(
        db,
        action="doc.update",
        entity_type="document",
        entity_id=doc.id,
        details=update_data,
    )
    await db.commit()
    await db.refresh(doc)

    # On approval: create Invoice/Party records, build memory graph, queue embeddings
    if update_data.get("status") == "approved":
        try:
            from app.db.models import DocumentExtraction
            from app.tasks.extraction import extract_invoice, process_approved_document

            extraction_row = (
                await db.execute(
                    select(DocumentExtraction)
                    .where(DocumentExtraction.document_id == doc.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            doc_type_val = (
                doc.doc_type.value
                if doc.doc_type and hasattr(doc.doc_type, "value")
                else (doc.doc_type or "")
            )
            if not extraction_row and doc_type_val == "invoice":
                # Extraction was interrupted (e.g. worker restart) — re-trigger it.
                # auto_verify will call process_approved_document after it succeeds.
                extract_invoice.delay(str(doc.id))
                logger.info("post_approve_re_extract", document_id=str(doc.id))
            else:
                process_approved_document.delay(str(doc.id))
                logger.info("post_approve_queued", document_id=str(doc.id))
        except Exception as e:
            logger.warning("post_approve_queue_failed", document_id=str(doc.id), error=str(e))

    return doc


# ── doc.link ─────────────────────────────────────────────────────────────────


@router.post("/{document_id}/links", response_model=DocumentLinkOut, status_code=201)
async def link_document(
    document_id: uuid.UUID,
    payload: DocumentLinkCreate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.link — Link document to an entity."""
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if not payload.allow_duplicate:
        # E52 run 3: linked without a type, then again with one — two links
        # where one was asked for.
        existing = await db.scalar(
            select(DocumentLink).where(
                DocumentLink.document_id == document_id,
                DocumentLink.linked_entity_type == payload.linked_entity_type,
                DocumentLink.linked_entity_id == payload.linked_entity_id,
            )
        )
        if existing is not None:
            raise HTTPException(
                409,
                {
                    "code": "already_exists",
                    "message": (
                        "Документ уже связан с этой записью; второй связи не создаю. "
                        "Сменить тип связи — documents.link_update."
                    ),
                    "link": DocumentLinkOut.model_validate(existing).model_dump(mode="json"),
                },
            )
    link = DocumentLink(
        document_id=document_id,
        linked_entity_type=payload.linked_entity_type,
        linked_entity_id=payload.linked_entity_id,
        link_type=payload.link_type,
    )
    db.add(link)

    await log_action(
        db,
        action="doc.link",
        entity_type="document",
        entity_id=document_id,
        details={
            "linked_entity_type": payload.linked_entity_type,
            "linked_entity_id": str(payload.linked_entity_id),
        },
    )
    await db.commit()
    await db.refresh(link)
    return link


@router.patch("/{document_id}/links/{link_id}", response_model=DocumentLinkOut)
async def update_document_link(
    document_id: uuid.UUID,
    link_id: uuid.UUID,
    payload: DocumentLinkUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.link_update — Edit an explicit document dependency link."""
    result = await db.execute(
        select(DocumentLink).where(
            DocumentLink.id == link_id,
            DocumentLink.document_id == document_id,
        )
    )
    link = result.scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=404, detail="Document link not found")

    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(link, field, value)

    await log_action(
        db,
        action="doc.link_update",
        entity_type="document",
        entity_id=document_id,
        details={"link_id": str(link_id), **{k: str(v) for k, v in update_data.items()}},
    )
    await db.commit()
    await db.refresh(link)
    return link


@router.delete("/{document_id}/links/{link_id}", status_code=204)
async def delete_document_link(
    document_id: uuid.UUID,
    link_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.link_delete — Remove an explicit document dependency link."""
    result = await db.execute(
        select(DocumentLink).where(
            DocumentLink.id == link_id,
            DocumentLink.document_id == document_id,
        )
    )
    link = result.scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=404, detail="Document link not found")

    await db.delete(link)
    await log_action(
        db,
        action="doc.link_delete",
        entity_type="document",
        entity_id=document_id,
        details={"link_id": str(link_id)},
    )
    await db.commit()


@router.get("/{document_id}/dependencies", response_model=DocumentDependenciesResponse)
async def get_document_dependencies(
    document_id: uuid.UUID,
    query: str | None = None,
    edge_type: str | None = None,
    depth: int = Query(1, ge=1, le=3),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.dependencies — Search explicit links and graph dependencies for a document."""
    from app.domain.graph_access import GraphAccess

    access = GraphAccess(db, current_user)
    result = await db.execute(
        select(Document).where(Document.id == document_id).options(selectinload(Document.links))
    )
    doc = result.scalar_one_or_none()
    if not doc or not await access.document_visible(doc.id):
        raise HTTPException(status_code=404, detail="Document not found")

    pattern = f"%{query.strip()}%" if query and query.strip() else None
    node_query = select(KnowledgeNode).where(KnowledgeNode.source_document_id == document_id)
    if pattern:
        node_query = node_query.where(
            or_(
                KnowledgeNode.title.ilike(pattern),
                KnowledgeNode.summary.ilike(pattern),
                KnowledgeNode.canonical_key.ilike(pattern),
            )
        )
    node_result = await db.execute(
        node_query.order_by(KnowledgeNode.created_at.desc()).limit(limit)
    )
    nodes = list(node_result.scalars().all())

    node_ids = {node.id for node in nodes}
    frontier = set(node_ids)
    edge_ids: set[uuid.UUID] = set()
    for _ in range(depth):
        edge_query = select(KnowledgeEdge).where(
            or_(
                KnowledgeEdge.source_document_id == document_id,
                KnowledgeEdge.source_node_id.in_(frontier) if frontier else False,
                KnowledgeEdge.target_node_id.in_(frontier) if frontier else False,
            )
        )
        if edge_type:
            edge_query = edge_query.where(KnowledgeEdge.edge_type == edge_type)
        if pattern:
            edge_query = edge_query.where(
                or_(
                    KnowledgeEdge.edge_type.ilike(pattern),
                    KnowledgeEdge.reason.ilike(pattern),
                )
            )
        edge_result = await db.execute(edge_query.limit(limit))
        # The walk leaves this document through shared nodes: only what the
        # user may see is followed (E40).
        found_edges = await access.visible_edges(edge_result.scalars().all())
        next_frontier: set[uuid.UUID] = set()
        for edge in found_edges:
            if edge.id in edge_ids:
                continue
            edge_ids.add(edge.id)
            for candidate_id in (edge.source_node_id, edge.target_node_id):
                if candidate_id not in node_ids:
                    node_ids.add(candidate_id)
                    next_frontier.add(candidate_id)
        if not next_frontier:
            break
        frontier = next_frontier

    edges = []
    if edge_ids:
        edge_result = await db.execute(select(KnowledgeEdge).where(KnowledgeEdge.id.in_(edge_ids)))
        edges = list(edge_result.scalars().all())
    if node_ids:
        nodes_result = await db.execute(select(KnowledgeNode).where(KnowledgeNode.id.in_(node_ids)))
        nodes = list(nodes_result.scalars().all())
        visible = await access.visible_nodes(nodes)
        nodes = [node for node in nodes if node.id in visible]

    return DocumentDependenciesResponse(
        document_id=document_id,
        query=query,
        nodes=nodes,
        edges=edges,
        links=doc.links,
        total_nodes=len(nodes),
        total_edges=len(edges),
    )


# ── doc.classify ────────────────────────────────────────────────────────────


@router.post("/{document_id}/classify", response_model=TaskResponse)
async def classify_document(
    document_id: uuid.UUID,
    force: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.classify — Trigger document classification via AI."""
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if not force and doc.status not in (DocumentStatus.ingested, DocumentStatus.needs_review):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot classify document in status {doc.status.value}",
        )

    from app.tasks.extraction import classify_document as classify_task

    job = await _create_processing_job(
        db,
        doc,
        status="queued",
        current_step="classification",
        memory_seed_done=True,
    )
    await log_action(
        db,
        action="doc.classify",
        entity_type="document",
        entity_id=document_id,
    )
    await add_timeline_event(
        db,
        entity_type="document",
        entity_id=document_id,
        event_type="classify_started",
        summary="Document classification started",
        actor="system",
    )
    # Commit before the task is queued: a durable caller's effect fence
    # decides at this commit (E24), and a refused one must not leave a
    # classification already running.
    await db.commit()
    task = classify_task.delay(str(document_id), force)
    job.celery_task_id = str(task.id) if task else None
    await db.commit()

    logger.info("classify_triggered", document_id=str(document_id), task_id=task.id)
    return TaskResponse(
        task_id=task.id,
        document_id=document_id,
        status="queued",
    )


# ── doc.extract ─────────────────────────────────────────────────────────────


@router.post("/{document_id}/extract", response_model=TaskResponse)
async def extract_document(
    document_id: uuid.UUID,
    force: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.extract — Trigger full extraction pipeline (classify → extract → validate)."""
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    # The agent re-ran the whole pipeline on processed documents just to read
    # them, and its run stopped on the queued job (E50 live run). Re-processing
    # stays a person's decision (or an explicit force); reading is doc.read.
    if getattr(user, "via_agent", False) and not force and await _stored_text(db, doc.id):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "already_processed",
                "message": (
                    "Документ уже обработан: текст — documents.read, поля — documents.get. "
                    "Повторная обработка — только по просьбе человека."
                ),
            },
        )

    from app.tasks.extraction import process_document

    job = await _create_processing_job(
        db,
        doc,
        status="queued",
        current_step="classification",
        memory_seed_done=True,
    )
    await log_action(
        db,
        action="doc.extract",
        entity_type="document",
        entity_id=document_id,
    )
    await add_timeline_event(
        db,
        entity_type="document",
        entity_id=document_id,
        event_type="extraction_started",
        summary="Document extraction pipeline started",
        actor="system",
    )
    # Commit BEFORE dispatching to broker so celery always finds the queued job
    await db.commit()

    task = process_document.delay(
        str(document_id), force, True
    )  # priority=True → gpu_priority queue
    if task and task.id:
        from sqlalchemy import update as _sa_upd

        await db.execute(
            _sa_upd(DocumentProcessingJob)
            .where(DocumentProcessingJob.id == job.id)
            .values(celery_task_id=str(task.id))
        )
        await db.commit()

    logger.info(
        "extract_triggered", document_id=str(document_id), task_id=getattr(task, "id", None)
    )
    return TaskResponse(
        task_id=task.id,
        document_id=document_id,
        status="queued",
    )


# ── doc.memory_rebuild ──────────────────────────────────────────────────────


@router.post("/{document_id}/memory/rebuild", response_model=DocumentPipelineStatus)
async def rebuild_document_memory(
    document_id: uuid.UUID,
    build_scope: str | None = Query(None, pattern="^(compact|extended|ntd|drawing)$"),
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.memory_rebuild — Rebuild graph memory for one document."""
    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    text = await _document_text_for_memory(db, doc)
    try:
        from app.domain.memory_builder import build_document_memory_async

        memory_result = await build_document_memory_async(
            db,
            doc,
            text=text,
            build_scope=build_scope,
            actor="user",
            clear_existing=True,
        )
        await add_timeline_event(
            db,
            entity_type="document",
            entity_id=doc.id,
            event_type="memory_rebuilt",
            summary="Document memory and graph links rebuilt",
            actor="user",
            details=memory_result.__dict__,
        )
        await log_action(
            db,
            action="doc.memory_rebuild",
            entity_type="document",
            entity_id=doc.id,
            details=memory_result.__dict__,
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Memory rebuild failed: {exc}") from exc

    return (await get_document_management_summary(document_id, db)).pipeline


# ── doc.delete ──────────────────────────────────────────────────────────────


@router.delete("/{document_id}", response_model=DocumentDeleteResult)
async def delete_document_hard(
    document_id: uuid.UUID,
    delete_files: bool = True,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.delete — Hard-delete a document and all derived records."""
    result = await hard_delete_document(db, document_id, delete_files=delete_files)
    if int(result.get("missing") or 0):
        raise HTTPException(status_code=404, detail="Document not found")
    # E44: the deletion is audited with ids and counts only — never a copy of
    # the text being erased.
    await log_action(
        db,
        action="doc.delete",
        entity_type="document",
        entity_id=document_id,
        details={k: v for k, v in result.items() if isinstance(v, int)},
    )
    await db.commit()
    return _delete_result_payload(result)


# ── doc.correct_field ───────────────────────────────────────────────────────


@router.post("/{document_id}/correct-field", response_model=FieldCorrectionResponse)
async def correct_extraction_field(
    document_id: uuid.UUID,
    payload: FieldCorrectionRequest,
    db: AsyncSession = Depends(get_db),
):
    """Skill: doc.correct_field — Human correction of an extracted field."""
    from app.db.models import DocumentExtraction, ExtractionField

    # Get latest extraction for this document
    result = await db.execute(
        select(DocumentExtraction)
        .where(DocumentExtraction.document_id == document_id)
        .order_by(DocumentExtraction.created_at.desc())
        .limit(1)
    )
    extraction = result.scalar_one_or_none()
    if not extraction:
        raise HTTPException(status_code=404, detail="No extraction found for document")

    # Find the field
    result = await db.execute(
        select(ExtractionField).where(
            ExtractionField.extraction_id == extraction.id,
            ExtractionField.field_name == payload.field_name,
        )
    )
    field = result.scalar_one_or_none()
    if not field:
        raise HTTPException(
            status_code=404,
            detail=f"Field '{payload.field_name}' not found in extraction",
        )

    old_value = field.field_value
    field.human_corrected = True
    field.corrected_value = payload.corrected_value

    # Sync human corrections of GOST drawing title-block fields back to the linked Drawing row
    _DRAWING_TB_SYNC = {
        "drawing.part_name": "title",
        "drawing.designation": "drawing_number",
        "drawing.material": "material",
        "drawing.scale": "scale",
    }
    if payload.field_name in _DRAWING_TB_SYNC or payload.field_name == "drawing.mass_kg":
        from app.db.models import Drawing

        drw_res = await db.execute(
            select(Drawing)
            .where(Drawing.document_id == document_id)
            .order_by(Drawing.created_at.desc())
            .limit(1)
        )
        linked_drw = drw_res.scalar_one_or_none()
        if linked_drw is not None:
            tb = dict(linked_drw.title_block or {})
            if payload.field_name == "drawing.mass_kg":
                import re as _re_mass

                m = _re_mass.search(r"\d+(?:[.,]\d+)?", payload.corrected_value or "")
                if m:
                    tb["mass_kg"] = float(m.group(0).replace(",", "."))
            else:
                tb_key = _DRAWING_TB_SYNC[payload.field_name]
                tb[tb_key] = payload.corrected_value
                if tb_key == "drawing_number":
                    linked_drw.drawing_number = payload.corrected_value
            linked_drw.title_block = tb

    await log_action(
        db,
        action="doc.correct_field",
        entity_type="document",
        entity_id=document_id,
        details={
            "field_name": payload.field_name,
            "old_value": old_value,
            "corrected_value": payload.corrected_value,
        },
    )
    await add_timeline_event(
        db,
        entity_type="document",
        entity_id=document_id,
        event_type="field_corrected",
        summary=f"Field '{payload.field_name}' corrected by human",
        actor="user",
    )
    await db.commit()

    # Keep Qdrant vector index in sync with human field corrections
    try:
        from app.tasks.embedding import embed_document

        embed_document.delay(str(document_id))
    except Exception as exc:
        logger.warning(
            "correct_field_embed_queue_failed", document_id=str(document_id), error=str(exc)
        )

    return FieldCorrectionResponse(
        field_name=payload.field_name,
        old_value=old_value,
        corrected_value=payload.corrected_value,
        extraction_id=extraction.id,
    )


# ── doc.summarize ───────────────────────────────────────────────────────────


@router.post("/{document_id}/summarize", response_model=DocumentSummaryAI)
async def summarize_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.summarize — Generate AI summary of a document."""
    visibility = await document_visibility_filter(db, current_user)
    stmt = select(Document).where(Document.id == document_id)
    if visibility is not None:
        stmt = stmt.where(visibility)
    result = await db.execute(stmt)
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    # Get document text (PDF text layer → stored OCR chunks → extraction raw_output)
    text = ""
    if doc.mime_type == "application/pdf":
        try:
            from app.ai.pdf_processor import extract_pdf
            from app.storage import download_file

            content = download_file(doc.storage_path)
            pdf_data = extract_pdf(content, render_pages=False)
            text = pdf_data.full_text
        except Exception:
            pass

    if not text.strip():
        chunks = list(
            await db.scalars(
                select(DocumentChunk.text)
                .where(DocumentChunk.document_id == document_id)
                .order_by(DocumentChunk.chunk_index)
            )
        )
        text = "\n\n".join(c for c in chunks if c)

    if not text.strip():
        # Try from latest extraction raw output
        from app.db.models import DocumentExtraction

        ext_result = await db.execute(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == document_id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        )
        ext = ext_result.scalar_one_or_none()
        if ext and ext.raw_output:
            text = str(ext.raw_output)

    if not text.strip():
        raise HTTPException(status_code=422, detail="No text available for summarization")

    from app.ai.router import ai_router

    summary_data = await ai_router.summarize_document(text[:24000])

    await log_action(
        db,
        action="doc.summarize",
        entity_type="document",
        entity_id=document_id,
    )
    await db.commit()

    return DocumentSummaryAI(
        document_id=document_id,
        summary=summary_data.get("summary", ""),
        key_facts=summary_data.get("key_facts", []),
        action_required=summary_data.get("action_required"),
        urgency=summary_data.get("urgency", "low"),
    )


# ── POST /api/documents/{id}/snooze ──────────────────────────────────────────


class SnoozeRequest(BaseModel):
    until: datetime
    reason: str | None = None


@router.post("/{document_id}/snooze", status_code=204)
async def snooze_document(
    document_id: uuid.UUID,
    payload: SnoozeRequest,
    db: AsyncSession = Depends(get_db),
):
    """Snooze a document — hide from inbox until the given datetime."""
    from app.db.models import Snooze

    result = await db.execute(select(Document).where(Document.id == document_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")

    snooze = Snooze(
        entity_type="document",
        entity_id=document_id,
        user_id="system",
        until=payload.until,
        reason=payload.reason,
    )
    db.add(snooze)
    await log_action(
        db,
        action="doc.snooze",
        entity_type="document",
        entity_id=document_id,
        details={"until": payload.until.isoformat(), "reason": payload.reason},
    )
    await db.commit()
