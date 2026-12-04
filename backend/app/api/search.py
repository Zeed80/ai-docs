"""Search API — skills: doc.search, search.nl_to_query, search.hybrid, search.similar"""

import uuid
from datetime import datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import get_current_user
from app.auth.models import UserInfo
from app.db.models import (
    Document,
    DocumentChunk,
    DocumentExtraction,
    DocumentStatus,
    DocumentType,
    ExtractionField,
    SavedQuery,
)
from app.db.session import get_db
from app.db.text_search import (
    is_postgresql_session,
    postgres_fts_any_condition,
    postgres_fts_any_rank,
    text_search_condition,
    text_search_rank,
)
from app.domain.access import document_visibility_filter
from app.domain.documents import DocumentSummary

router = APIRouter()
logger = structlog.get_logger()


async def _visible_documents(statement, db: AsyncSession, user: UserInfo):
    """The visibility rule of the document list. Search had none: a contract
    of another department showed up by name, and documents.read on it said
    404 — the agent kept searching for a document it could not open (E52)."""
    clause = await document_visibility_filter(db, user)
    return statement if clause is None else statement.where(clause)


# ── Schemas ─────────────────────────────────────────────────────────────────


class NLQueryRequest(BaseModel):
    query: str
    limit: int = 20


class StructuredFilter(BaseModel):
    doc_type: str | None = None
    status: str | None = None
    source_channel: str | None = None
    search_text: str | None = None
    supplier_name: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    min_amount: float | None = None
    max_amount: float | None = None


class NLQueryResponse(BaseModel):
    original_query: str
    structured_filter: StructuredFilter
    results: list[DocumentSummary]
    total: int
    interpretation: str


class HybridSearchRequest(BaseModel):
    query: str
    doc_type: str | None = None
    status: str | None = None
    limit: int = 20


# ── doc.search ──────────────────────────────────────────────────────────────


class DocumentSearchBody(BaseModel):
    """JSON body form of the search parameters.

    This endpoint is a POST whose parameters were query-string only, while the
    capability dispatcher sends every POST argument as JSON — so the agent's
    search silently arrived empty and failed validation. Accept both shapes,
    and both spellings (`q` from the GUI, `query` from capabilities.yml).
    """

    q: str | None = None
    query: str | None = None
    limit: int | None = None
    doc_type: str | None = None
    # The agent sends its narrowing as "filters"; doc_type there was dropped
    # without a word (E52: "письма о новых адресах" searched every document).
    filters: dict | None = None


@router.post("/documents", response_model=list[DocumentSummary])
async def search_documents(
    q: str | None = Query(None, min_length=1),
    # Named query_text, exposed as `query`: the function body already uses the
    # name `query` for its SQLAlchemy statement, and shadowing it here returned
    # the parameter tuple instead of the documents.
    query_text: str | None = Query(None, alias="query", min_length=1),
    limit: int = Query(20, le=100),
    doc_type: str | None = Query(
        None, description="Тип документа: invoice, letter, contract, act, …"
    ),
    body: DocumentSearchBody | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: doc.search — Hybrid search: Postgres FTS + ILIKE fallback.

    Documents with all the words come first; when they are fewer than the
    limit, documents with some of the words follow, ranked by how many. E52:
    "новый адрес доставки заказов" missed a letter saying "заказы принимаем на
    orders@…" — every word had to match. With doc_type and no words, every
    document of that type.
    """
    filters = (body.filters if body and isinstance(body.filters, dict) else None) or {}
    q = (
        q
        or query_text
        or (body.q if body else None)
        or (body.query if body else None)
        or str(filters.get("query") or filters.get("q") or "")
    ).strip()
    doc_type = doc_type or (body.doc_type if body else None) or filters.get("doc_type")
    status_filter = body.filters.get("status") if body and isinstance(body.filters, dict) else None
    date_from = filters.get("date_from")
    date_to = filters.get("date_to")
    offset = int(filters.get("offset") or 0)
    requested_limit = (body.limit if body and body.limit else None) or filters.get("limit")
    if requested_limit:
        limit = min(int(requested_limit), 100)
    if not q and not doc_type and not status_filter:
        raise HTTPException(
            status_code=422, detail="Укажите строку поиска (q или query) или doc_type"
        )
    if doc_type:
        try:
            doc_type = DocumentType(str(doc_type).strip().lower())
        except ValueError as exc:
            allowed = ", ".join(t.value for t in DocumentType)
            raise HTTPException(
                422, f"doc_type «{doc_type}» неизвестен; допустимо: {allowed}"
            ) from exc
    parsed_status = None
    if status_filter:
        try:
            parsed_status = DocumentStatus(str(status_filter).strip().lower())
        except ValueError:
            parsed_status = None
    columns = [
        Document.file_name,
        DocumentChunk.text,
        ExtractionField.field_name,
        ExtractionField.field_value,
        ExtractionField.corrected_value,
    ]

    visibility = await document_visibility_filter(db, current_user)

    def base():
        statement = (
            select(Document)
            .outerjoin(DocumentChunk, DocumentChunk.document_id == Document.id)
            .outerjoin(DocumentExtraction, DocumentExtraction.document_id == Document.id)
            .outerjoin(ExtractionField, ExtractionField.extraction_id == DocumentExtraction.id)
        )
        if doc_type:
            statement = statement.where(Document.doc_type == doc_type)
        if parsed_status:
            statement = statement.where(Document.status == parsed_status)
        if date_from:
            try:
                from datetime import datetime as _dt

                statement = statement.where(
                    Document.created_at >= _dt.fromisoformat(str(date_from))
                )
            except ValueError:
                pass
        if date_to:
            try:
                from datetime import datetime as _dt

                statement = statement.where(Document.created_at <= _dt.fromisoformat(str(date_to)))
            except ValueError:
                pass
        if visibility is not None:
            statement = statement.where(visibility)
        return statement

    target_count = limit + max(offset, 0)

    async def collect(statement, seen: dict) -> None:
        # PostgreSQL requires ORDER BY expressions in the SELECT list with
        # DISTINCT: fetch enough joined rows to avoid multi-chunk starvation.
        fetch_cap = max(target_count * 12, 200)
        for doc in (await db.execute(statement.limit(fetch_cap))).scalars().all():
            if len(seen) >= target_count:
                return
            seen.setdefault(doc.id, doc)

    seen: dict = {}
    if not q:
        await collect(base().order_by(Document.created_at.desc()), seen)
        return list(seen.values())[offset : offset + limit]
    rank = text_search_rank(db, columns, q)
    exact = base().where(text_search_condition(db, columns, q))
    exact = (
        exact.order_by(desc(rank), Document.created_at.desc())
        if rank is not None
        else exact.order_by(Document.created_at.desc())
    )
    await collect(exact, seen)
    if len(seen) < target_count and is_postgresql_session(db):
        partial = (
            base()
            .where(postgres_fts_any_condition(columns, q))
            .order_by(desc(postgres_fts_any_rank(columns, q)), Document.created_at.desc())
        )
        await collect(partial, seen)
    return list(seen.values())[offset : offset + limit]


# ── search.nl_to_query ──────────────────────────────────────────────────────


NL_TO_STRUCTURED_SYSTEM = """You are a search query parser for a manufacturing document management system.
Convert natural language queries in Russian to structured filters. Respond in JSON only."""

NL_TO_STRUCTURED_PROMPT = """Convert this search query to structured filters:

Query: "{query}"

Available filters:
- doc_type: invoice, letter, contract, drawing, commercial_offer, act, waybill, other
- status: ingested, classifying, extracting, needs_review, approved, rejected, archived
- source_channel: email, upload, chat
- search_text: free text search in filenames
- supplier_name: supplier/company name
- date_from: YYYY-MM-DD
- date_to: YYYY-MM-DD
- min_amount: minimum invoice total
- max_amount: maximum invoice total

Respond with JSON:
{{
  "doc_type": "<type or null>",
  "status": "<status or null>",
  "source_channel": "<channel or null>",
  "search_text": "<text or null>",
  "supplier_name": "<name or null>",
  "date_from": "<date or null>",
  "date_to": "<date or null>",
  "min_amount": <number or null>,
  "max_amount": <number or null>,
  "interpretation": "<human-readable interpretation in Russian>"
}}"""


@router.post("/nl", response_model=NLQueryResponse)
async def nl_to_query(
    payload: NLQueryRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: search.nl_to_query — Convert natural language to structured query."""
    # Try AI parsing first, fallback to simple text search
    structured = StructuredFilter()
    interpretation = f"Поиск: {payload.query}"

    try:
        from app.ai.router import ai_router

        result = await ai_router.nl_to_query(
            payload.query, schema={"prompt": NL_TO_STRUCTURED_PROMPT}
        )

        values = result.get("filters", result)
        structured = StructuredFilter(
            doc_type=values.get("doc_type"),
            status=values.get("status"),
            source_channel=values.get("source_channel"),
            search_text=values.get("search_text"),
            supplier_name=values.get("supplier_name"),
            date_from=values.get("date_from"),
            date_to=values.get("date_to"),
            min_amount=values.get("min_amount"),
            max_amount=values.get("max_amount"),
        )
        interpretation = result.get("interpretation", interpretation)

    except Exception as e:
        logger.warning("nl_parse_failed", error=str(e), query=payload.query)
        # Fallback: use raw query as search_text
        structured = StructuredFilter(search_text=payload.query)

    # Execute structured query (applying ALL parsed filters, not just doc_type/status)
    from datetime import datetime as _dt

    from app.db.models import Invoice, Party

    needs_invoice_join = bool(
        structured.supplier_name
        or structured.min_amount is not None
        or structured.max_amount is not None
    )
    query = await _visible_documents(select(Document), db, current_user)
    if needs_invoice_join:
        query = query.outerjoin(Invoice, Invoice.document_id == Document.id).outerjoin(
            Party, Party.id == Invoice.supplier_id
        )
    if structured.doc_type:
        try:
            query = query.where(Document.doc_type == DocumentType(structured.doc_type))
        except ValueError:
            pass
    if structured.status:
        try:
            query = query.where(Document.status == DocumentStatus(structured.status))
        except ValueError:
            pass
    if structured.source_channel:
        query = query.where(Document.source_channel == structured.source_channel)
    if structured.supplier_name:
        query = query.where(Party.name.ilike(f"%{structured.supplier_name}%"))
    if structured.date_from:
        try:
            query = query.where(Document.created_at >= _dt.fromisoformat(structured.date_from))
        except ValueError:
            pass
    if structured.date_to:
        try:
            query = query.where(Document.created_at <= _dt.fromisoformat(structured.date_to))
        except ValueError:
            pass
    if structured.min_amount is not None:
        query = query.where(Invoice.total_amount >= structured.min_amount)
    if structured.max_amount is not None:
        query = query.where(Invoice.total_amount <= structured.max_amount)
    if structured.search_text:
        query = query.outerjoin(DocumentChunk, DocumentChunk.document_id == Document.id).where(
            text_search_condition(
                db, [Document.file_name, DocumentChunk.text], structured.search_text
            )
        )

    query = query.distinct()

    # Count
    from sqlalchemy import func

    count_q = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_q)).scalar() or 0

    # Fetch
    query = query.order_by(Document.created_at.desc()).limit(payload.limit)
    result = await db.execute(query)
    items = result.scalars().all()

    return NLQueryResponse(
        original_query=payload.query,
        structured_filter=structured,
        results=items,
        total=total,
        interpretation=interpretation,
    )


# ── search.hybrid ───────────────────────────────────────────────────────────


@router.post("/hybrid", response_model=NLQueryResponse)
async def hybrid_search(
    payload: HybridSearchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: search.hybrid — True hybrid search: RRF fusion of Qdrant vector + Postgres FTS."""
    from uuid import UUID

    from sqlalchemy import case

    from app.ai.embeddings import embed_text, get_active_embedding_profile
    from app.vector.acl import acl_filter
    from app.vector.qdrant_store import collection_count_for, search_similar

    vector_ids: list[UUID] = []
    fts_ids: list[UUID] = []
    used_vector = False
    used_fts = False

    # 1. Vector branch (Qdrant, query-prefixed, ACL-filtered, deduped across doc+chunk points)
    profile = get_active_embedding_profile()
    qdrant_count = collection_count_for(profile.collection_name)
    if qdrant_count > 0 and payload.query:
        try:
            query_vec = await embed_text(payload.query, profile, task_type="query")
            acl = await acl_filter(db, current_user)
            hits = search_similar(
                query_vec,
                limit=max(payload.limit * 2, 20),
                doc_type=payload.doc_type,
                status=payload.status,
                score_threshold=0.25,
                collection_name=profile.collection_name,
                acl=acl,
                query_text=payload.query,
            )
            seen_v: set[UUID] = set()
            for h in hits:
                raw_id = h.get("doc_id") or h.get("document_id") or ""
                if not raw_id:
                    continue
                try:
                    uid = UUID(str(raw_id))
                except ValueError:
                    continue
                if uid not in seen_v:
                    seen_v.add(uid)
                    vector_ids.append(uid)
            if vector_ids:
                used_vector = True
                logger.info(
                    "hybrid_vector_search",
                    hits=len(vector_ids),
                    qdrant_count=qdrant_count,
                    collection=profile.collection_name,
                    model=profile.model_key,
                )
        except Exception as e:
            logger.warning("hybrid_vector_failed", error=str(e))

    # 2. Lexical FTS branch (filename + chunks + extracted/corrected fields)
    if payload.query:
        try:
            columns = [
                Document.file_name,
                DocumentChunk.text,
                ExtractionField.field_name,
                ExtractionField.field_value,
                ExtractionField.corrected_value,
            ]
            fts_q = await _visible_documents(
                select(Document.id)
                .outerjoin(DocumentChunk, DocumentChunk.document_id == Document.id)
                .outerjoin(DocumentExtraction, DocumentExtraction.document_id == Document.id)
                .outerjoin(ExtractionField, ExtractionField.extraction_id == DocumentExtraction.id),
                db,
                current_user,
            )
            if payload.doc_type:
                try:
                    fts_q = fts_q.where(Document.doc_type == DocumentType(payload.doc_type))
                except ValueError:
                    pass
            if payload.status:
                try:
                    fts_q = fts_q.where(Document.status == DocumentStatus(payload.status))
                except ValueError:
                    pass
            fts_q = fts_q.where(text_search_condition(db, columns, payload.query))
            rank = text_search_rank(db, columns, payload.query)
            fts_q = (
                fts_q.order_by(desc(rank), Document.created_at.desc())
                if rank is not None
                else fts_q.order_by(Document.created_at.desc())
            )
            rows = (await db.execute(fts_q.limit(max(payload.limit * 8, 100)))).scalars().all()
            seen_f: set[UUID] = set()
            for uid in rows:
                if uid not in seen_f:
                    seen_f.add(uid)
                    fts_ids.append(uid)
                    if len(fts_ids) >= max(payload.limit * 2, 20):
                        break
            if fts_ids:
                used_fts = True
        except Exception as e:
            logger.warning("hybrid_fts_failed", error=str(e))

    # 3. RRF Fusion (k=60)
    rrf_scores: dict[UUID, float] = {}
    for rank_idx, uid in enumerate(vector_ids, start=1):
        rrf_scores[uid] = rrf_scores.get(uid, 0.0) + 1.0 / (60.0 + rank_idx)
    for rank_idx, uid in enumerate(fts_ids, start=1):
        rrf_scores[uid] = rrf_scores.get(uid, 0.0) + 1.0 / (60.0 + rank_idx)

    items = []
    total = 0
    if rrf_scores:
        ranked_ids = [
            uid for uid, _ in sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)
        ][: payload.limit]
        ordering = case({uid: idx for idx, uid in enumerate(ranked_ids)}, value=Document.id)
        visible_q = await _visible_documents(
            select(Document).where(Document.id.in_(ranked_ids)), db, current_user
        )
        if payload.doc_type:
            try:
                visible_q = visible_q.where(Document.doc_type == DocumentType(payload.doc_type))
            except ValueError:
                pass
        if payload.status:
            try:
                visible_q = visible_q.where(Document.status == DocumentStatus(payload.status))
            except ValueError:
                pass
        result = await db.execute(visible_q.order_by(ordering))
        items = result.scalars().all()
        total = len(items)
    elif not payload.query:
        query = await _visible_documents(select(Document), db, current_user)
        if payload.doc_type:
            try:
                query = query.where(Document.doc_type == DocumentType(payload.doc_type))
            except ValueError:
                pass
        if payload.status:
            try:
                query = query.where(Document.status == DocumentStatus(payload.status))
            except ValueError:
                pass
        count_q = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_q)).scalar() or 0
        result = await db.execute(query.order_by(Document.created_at.desc()).limit(payload.limit))
        items = result.scalars().all()

    if used_vector and used_fts:
        suffix = " [гибрид: вектор + текст]"
    elif used_vector:
        suffix = " [вектор]"
    else:
        suffix = " [текст]"
    return NLQueryResponse(
        original_query=payload.query,
        structured_filter=StructuredFilter(
            doc_type=payload.doc_type,
            status=payload.status,
            search_text=payload.query,
        ),
        results=items,
        total=total,
        interpretation=f"Поиск: {payload.query}"
        + (f", тип: {payload.doc_type}" if payload.doc_type else "")
        + (f", статус: {payload.status}" if payload.status else "")
        + suffix,
    )


# ── SavedQuery CRUD ────────────────────────────────────────────────────────────


class SavedQueryCreate(BaseModel):
    nl_text: str
    structured_query: dict
    result_count: int | None = None
    is_alert: bool = False
    alert_cron: str | None = None


class SavedQueryOut(BaseModel):
    id: uuid.UUID
    user_id: str
    nl_text: str
    structured_query: dict
    result_count: int | None
    is_alert: bool
    alert_cron: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.get("/saved-queries", response_model=list[SavedQueryOut])
async def list_saved_queries(
    limit: int = Query(50, le=200),
    db: AsyncSession = Depends(get_db),
):
    """List saved search queries for the current user."""
    result = await db.execute(
        select(SavedQuery).order_by(SavedQuery.created_at.desc()).limit(limit)
    )
    return result.scalars().all()


@router.post("/saved-queries", response_model=SavedQueryOut, status_code=201)
async def create_saved_query(
    payload: SavedQueryCreate,
    db: AsyncSession = Depends(get_db),
):
    """Save a search query for reuse or alert."""
    sq = SavedQuery(
        user_id="system",
        nl_text=payload.nl_text,
        structured_query=payload.structured_query,
        result_count=payload.result_count,
        is_alert=payload.is_alert,
        alert_cron=payload.alert_cron,
    )
    db.add(sq)
    await db.commit()
    await db.refresh(sq)
    return sq


@router.delete("/saved-queries/{query_id}", status_code=204)
async def delete_saved_query(
    query_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Delete a saved query."""
    result = await db.execute(select(SavedQuery).where(SavedQuery.id == query_id))
    sq = result.scalar_one_or_none()
    if not sq:
        raise HTTPException(status_code=404, detail="Not found")
    await db.delete(sq)
    await db.commit()


# ── search.similar ────────────────────────────────────────────────────────


class SimilarResult(BaseModel):
    id: str
    entity_type: str
    title: str
    score: float


class SimilarResponse(BaseModel):
    results: list[SimilarResult]
    source_id: str
    source_type: str


@router.get("/similar/{entity_type}/{entity_id}", response_model=SimilarResponse)
async def find_similar(
    entity_type: str,
    entity_id: uuid.UUID,
    limit: int = Query(5, le=20),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    """Skill: search.similar — Find entities similar to the given entity using vector search."""
    from app.ai.embeddings import build_document_text, embed_text, get_active_embedding_profile
    from app.db.models import Invoice
    from app.vector.acl import acl_filter
    from app.vector.qdrant_store import collection_count_for, search_similar

    results: list[SimilarResult] = []
    source_doc_id: uuid.UUID | None = None

    try:
        profile = get_active_embedding_profile()
        if collection_count_for(profile.collection_name) == 0:
            raise ValueError("collection empty")

        # Resolve source document to build query vector
        if entity_type == "document":
            source_doc_id = entity_id
        elif entity_type == "invoice":
            inv = (
                await db.execute(select(Invoice).where(Invoice.id == entity_id))
            ).scalar_one_or_none()
            source_doc_id = inv.document_id if inv else None

        if source_doc_id is None:
            raise ValueError("source document not found")

        doc = (
            await db.execute(
                await _visible_documents(
                    select(Document).where(Document.id == source_doc_id), db, current_user
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            raise ValueError("source document not visible")

        # Build query text from extracted fields + first chunk
        fields_dict: dict[str, str] = {}
        latest_ext = (
            await db.execute(
                select(DocumentExtraction)
                .where(DocumentExtraction.document_id == doc.id)
                .order_by(DocumentExtraction.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest_ext:
            ef_rows = (
                (
                    await db.execute(
                        select(ExtractionField).where(
                            ExtractionField.extraction_id == latest_ext.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            for ef in ef_rows:
                val = ef.corrected_value or ef.field_value
                if val:
                    fields_dict[ef.field_name] = val

        query_text = build_document_text(
            doc.file_name,
            doc.doc_type.value if doc.doc_type else None,
            fields_dict,
        )
        first_chunk = (
            await db.execute(
                select(DocumentChunk.text)
                .where(DocumentChunk.document_id == doc.id)
                .order_by(DocumentChunk.chunk_index.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if first_chunk:
            query_text = f"{query_text}\n{first_chunk[:1500]}"

        query_vec = await embed_text(query_text, profile, task_type="query")
        acl = await acl_filter(db, current_user)
        hits = search_similar(
            query_vec,
            limit=max(limit * 3, 15),
            score_threshold=0.25,
            collection_name=profile.collection_name,
            acl=acl,
            query_text=query_text,
        )

        # Deduplicate by document UUID, preserving highest score
        best_by_doc: dict[uuid.UUID, tuple[float, str]] = {}
        for hit in hits:
            raw_id = hit.get("doc_id") or hit.get("document_id") or ""
            if not raw_id:
                continue
            try:
                uid = uuid.UUID(str(raw_id))
            except ValueError:
                continue
            if uid == source_doc_id:
                continue
            score = float(hit.get("score") or 0.0)
            title = hit.get("file_name") or hit.get("title") or ""
            prev = best_by_doc.get(uid)
            if prev is None or score > prev[0]:
                best_by_doc[uid] = (score, title)

        if best_by_doc:
            ranked_uids = [
                uid for uid, _ in sorted(best_by_doc.items(), key=lambda kv: kv[1][0], reverse=True)
            ]
            if entity_type == "invoice":
                inv_rows = (
                    (await db.execute(select(Invoice).where(Invoice.document_id.in_(ranked_uids))))
                    .scalars()
                    .all()
                )
                by_doc = {inv.document_id: inv for inv in inv_rows}
                for uid in ranked_uids:
                    inv = by_doc.get(uid)
                    if not inv or inv.id == entity_id:
                        continue
                    score, _ = best_by_doc[uid]
                    results.append(
                        SimilarResult(
                            id=str(inv.id),
                            entity_type="invoice",
                            title=inv.invoice_number or str(inv.id)[:8],
                            score=round(score, 3),
                        )
                    )
            else:
                doc_rows = (
                    (
                        await db.execute(
                            await _visible_documents(
                                select(Document).where(Document.id.in_(ranked_uids)),
                                db,
                                current_user,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                by_id = {d.id: d for d in doc_rows}
                for uid in ranked_uids:
                    d = by_id.get(uid)
                    if not d:
                        continue
                    score, _ = best_by_doc[uid]
                    results.append(
                        SimilarResult(
                            id=str(d.id),
                            entity_type="document",
                            title=d.file_name,
                            score=round(score, 3),
                        )
                    )

    except Exception as exc:
        logger.warning("find_similar_vector_fallback", entity_type=entity_type, error=str(exc))
        # Fallback: return recently created entities of the same type
        if entity_type == "invoice":
            rows = await db.execute(
                select(Invoice)
                .where(Invoice.id != entity_id)
                .order_by(Invoice.created_at.desc())
                .limit(limit)
            )
            for inv in rows.scalars().all():
                results.append(
                    SimilarResult(
                        id=str(inv.id),
                        entity_type="invoice",
                        title=inv.invoice_number or str(inv.id)[:8],
                        score=0.5,
                    )
                )
        elif entity_type == "document":
            visible = await _visible_documents(
                select(Document).where(Document.id != entity_id), db, current_user
            )
            rows = await db.execute(visible.order_by(Document.created_at.desc()).limit(limit))
            for doc in rows.scalars().all():
                results.append(
                    SimilarResult(
                        id=str(doc.id),
                        entity_type="document",
                        title=doc.file_name,
                        score=0.5,
                    )
                )

    if entity_type == "document" and results:
        ids = []
        for item in results:
            try:
                ids.append(uuid.UUID(item.id))
            except ValueError:
                continue
        statement = await _visible_documents(
            select(Document.id).where(Document.id.in_(ids)), db, current_user
        )
        shown = {str(i) for i in (await db.execute(statement)).scalars().all()}
        results = [item for item in results if item.id in shown]

    return SimilarResponse(
        results=results[:limit],
        source_id=str(entity_id),
        source_type=entity_type,
    )
