"""Bridge connecting Document / Drawing ingestion with CAD vectorization (ImageGeneration + cad_trace).

Supports both async (FastAPI ingest / drawing upload) and sync (Celery extraction) callers,
and parses multi-page PDF page specs ('1', '1-3', 'all').
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog

logger = structlog.get_logger()


def parse_pdf_pages_spec(
    spec: str | None,
    total_pages: int = 1,
    *,
    max_pages: int = 10,
) -> list[int]:
    """Parse 1-based page spec ('1', '1-3,5', 'all') into sorted 0-based page indices."""
    total = max(1, int(total_pages or 1))
    raw = (spec or "").strip().lower()
    if not raw or raw == "1":
        return [0]
    if raw in ("all", "*"):
        return list(range(min(total, max_pages)))
    pages: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            bounds = token.split("-", 1)
            try:
                start = max(1, int(bounds[0].strip()))
                end = min(total, int(bounds[1].strip()))
                for p in range(start, end + 1):
                    pages.add(p - 1)
            except ValueError:
                continue
        else:
            try:
                p = int(token)
                if 1 <= p <= total:
                    pages.add(p - 1)
            except ValueError:
                continue
    if not pages:
        return [0]
    return sorted(pages)[:max_pages]


def _enqueue_cad_trace_task(
    generation_id: str,
    *,
    vectorize_method: str | None = None,
    digitization_type: str | None = None,
) -> str | None:
    try:
        from app.ai.cad_digitization_type import is_non_agent_3d_digitization_type
        from app.config import settings
        from app.tasks.celery_app import celery_app

        if settings.app_env == "test" and celery_app.conf.task_always_eager:
            return None
        eff_method = vectorize_method or "auto"
        non_agent_type = eff_method in ("auto", "cad_agent") and is_non_agent_3d_digitization_type(
            digitization_type
        )
        if eff_method in ("auto", "cad_agent", "cad_agent_2d") and not non_agent_type:
            from app.tasks.cad_trace import run_cad_agent

            task = run_cad_agent.apply_async(args=[generation_id], queue="celery")
        else:
            from app.tasks.cad_trace import run_cad_trace

            task = run_cad_trace.apply_async(args=[generation_id], queue="celery")
        return str(task.id) if task else None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "cad_vectorize_bridge_enqueue_failed",
            generation_id=generation_id,
            error=str(exc),
        )
        return None


async def enqueue_drawing_vectorization_async(
    db,  # AsyncSession
    *,
    storage_path: str | None,
    filename: str,
    owner_sub: str,
    source_document_id: uuid.UUID | None = None,
    drawing_id: uuid.UUID | None = None,
    vectorize_method: str = "auto",
    digitization_type: str = "auto",
    sheet_format: str | None = None,
    pdf_dpi: int = 300,
    pdf_pages: str | None = None,
    auto_upscale: bool | None = None,
    seed_cad_3d_spec: dict[str, Any] | None = None,
) -> tuple[Any | None, str | None]:
    """Create ImageGeneration(operation='vectorize') + StudioJob and enqueue cad_trace."""
    if not storage_path:
        return None, None

    from app.db.models import Document, Drawing, ImageGeneration, ImageGenStatus
    from app.services import studio_queue

    is_pdf = filename.lower().endswith(".pdf")
    page_indices = (
        parse_pdf_pages_spec(pdf_pages, total_pages=10 if is_pdf else 1) if is_pdf else [0]
    )

    first_gen = None
    first_task_id: str | None = None
    gen_ids: list[str] = []

    for page_idx in page_indices:
        params: dict[str, Any] = {
            "quality_mode": "exact_or_refuse",
            "vectorize_method": vectorize_method or "auto",
            "requested_vectorize_method": vectorize_method or "auto",
            "digitization_type": digitization_type or "auto",
            "source_filename": filename,
            "pdf_page": page_idx,
            "pdf_dpi": int(pdf_dpi or 300),
        }
        if sheet_format:
            params["sheet_format"] = sheet_format
        if auto_upscale is not None:
            params["auto_upscale"] = bool(auto_upscale)
        if drawing_id is not None:
            params["drawing_id"] = str(drawing_id)
        if seed_cad_3d_spec:
            params["seed_cad_3d_spec"] = seed_cad_3d_spec

        title = f"{filename} (стр. {page_idx + 1})" if len(page_indices) > 1 else filename
        gen = ImageGeneration(
            owner_sub=owner_sub,
            operation="vectorize",
            status=ImageGenStatus.queued,
            prompt=title,
            params=params,
            source_image_paths=[storage_path],
            source_document_id=source_document_id,
        )
        db.add(gen)
        await db.flush()
        job = await studio_queue.create_image_job(db, gen, title=title)
        task_id = _enqueue_cad_trace_task(
            str(gen.id),
            vectorize_method=vectorize_method,
            digitization_type=digitization_type,
        )
        if task_id:
            gen.celery_task_id = task_id
            job.celery_task_id = task_id
        gen_ids.append(str(gen.id))
        if first_gen is None:
            first_gen = gen
            first_task_id = task_id

    if first_gen is not None and source_document_id is not None:
        doc = await db.get(Document, source_document_id)
        if doc is not None:
            doc.metadata_ = {
                **(doc.metadata_ or {}),
                "cad_generation_id": str(first_gen.id),
                "cad_generation_ids": gen_ids,
                "cad_vectorization": {
                    "status": "queued",
                    "generation_id": str(first_gen.id),
                    "requested_method": vectorize_method or "auto",
                },
            }

    if first_gen is not None and drawing_id is not None:
        drw = await db.get(Drawing, drawing_id)
        if drw is not None:
            drw.metadata_ = {
                **(drw.metadata_ or {}),
                "cad_generation_id": str(first_gen.id),
                "cad_generation_ids": gen_ids,
            }

    await db.commit()
    if first_gen is not None:
        await db.refresh(first_gen)
    return first_gen, first_task_id


def enqueue_drawing_vectorization_sync(
    db,  # Sync SQLAlchemy Session
    *,
    storage_path: str | None,
    filename: str,
    owner_sub: str,
    source_document_id: uuid.UUID | None = None,
    drawing_id: uuid.UUID | None = None,
    vectorize_method: str = "auto",
    digitization_type: str = "auto",
    sheet_format: str | None = None,
    pdf_dpi: int = 300,
    pdf_pages: str | None = None,
    auto_upscale: bool | None = None,
    seed_cad_3d_spec: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Synchronous Celery-worker version of enqueue_drawing_vectorization_async."""
    if not storage_path:
        return None, None

    from app.db.models import (
        Document,
        Drawing,
        ImageGeneration,
        ImageGenStatus,
        StudioJob,
        StudioJobKind,
        StudioJobStatus,
    )

    is_pdf = filename.lower().endswith(".pdf")
    page_indices = (
        parse_pdf_pages_spec(pdf_pages, total_pages=10 if is_pdf else 1) if is_pdf else [0]
    )

    first_gen_id: str | None = None
    first_task_id: str | None = None
    gen_ids: list[str] = []

    for page_idx in page_indices:
        params: dict[str, Any] = {
            "quality_mode": "exact_or_refuse",
            "vectorize_method": vectorize_method or "auto",
            "requested_vectorize_method": vectorize_method or "auto",
            "digitization_type": digitization_type or "auto",
            "source_filename": filename,
            "pdf_page": page_idx,
            "pdf_dpi": int(pdf_dpi or 300),
        }
        if sheet_format:
            params["sheet_format"] = sheet_format
        if auto_upscale is not None:
            params["auto_upscale"] = bool(auto_upscale)
        if drawing_id is not None:
            params["drawing_id"] = str(drawing_id)
        if seed_cad_3d_spec:
            params["seed_cad_3d_spec"] = seed_cad_3d_spec

        title = f"{filename} (стр. {page_idx + 1})" if len(page_indices) > 1 else filename
        gen = ImageGeneration(
            owner_sub=owner_sub or "system",
            operation="vectorize",
            status=ImageGenStatus.queued,
            prompt=title,
            params=params,
            source_image_paths=[storage_path],
            source_document_id=source_document_id,
        )
        db.add(gen)
        db.flush()

        job = StudioJob(
            owner_sub=owner_sub or "system",
            kind=StudioJobKind.image_generation,
            status=StudioJobStatus.queued,
            title=title[:200],
            generation_id=gen.id,
        )
        db.add(job)
        db.flush()

        task_id = _enqueue_cad_trace_task(
            str(gen.id),
            vectorize_method=vectorize_method,
            digitization_type=digitization_type,
        )
        if task_id:
            gen.celery_task_id = task_id
            job.celery_task_id = task_id

        gen_ids.append(str(gen.id))
        if first_gen_id is None:
            first_gen_id = str(gen.id)
            first_task_id = task_id

    if first_gen_id and source_document_id is not None:
        doc = db.get(Document, source_document_id)
        if doc is not None:
            doc.metadata_ = {
                **(doc.metadata_ or {}),
                "cad_generation_id": first_gen_id,
                "cad_generation_ids": gen_ids,
                "cad_vectorization": {
                    "status": "queued",
                    "generation_id": first_gen_id,
                    "requested_method": vectorize_method or "auto",
                },
            }

    if first_gen_id and drawing_id is not None:
        drw = db.get(Drawing, drawing_id)
        if drw is not None:
            drw.metadata_ = {
                **(drw.metadata_ or {}),
                "cad_generation_id": first_gen_id,
                "cad_generation_ids": gen_ids,
            }

    db.commit()
    return first_gen_id, first_task_id
