"""Extraction Celery tasks — classify, extract, validate.

Pipeline: classify → extract → validate → update document status.
Runs on 'extraction' queue.
"""

import asyncio
import base64
import uuid
from datetime import UTC, datetime
from functools import lru_cache

import structlog
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.ai import ru_validators as rv
from app.config import settings
from app.db.models import (
    Document,
    DocumentExtraction,
    DocumentProcessingJob,
    DocumentStatus,
    DocumentType,
    ExtractionField,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    WarehouseReceipt,
    WarehouseReceiptLine,
)
from app.tasks.celery_app import celery_app

logger = structlog.get_logger()

from app.domain import processing_jobs as pj
from app.domain.pipeline import PIPELINE_STEP_DEFINITIONS  # noqa: F401  (re-exported)


@lru_cache(maxsize=1)
def _get_sync_engine():
    return create_engine(
        settings.database_url_sync,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=5,
    )


def _get_sync_session() -> Session:
    return Session(_get_sync_engine())


def _run_async(coro):
    """Run async coroutine from sync Celery task.

    Always creates a fresh event loop to avoid two bugs:
    1. "cannot reuse already awaited coroutine" — happens when a domain RuntimeError
       raised inside the coroutine was mistakenly caught by the old except-RuntimeError
       fallback, causing asyncio.run() to re-use an already-consumed coroutine.
    2. Fork-inherited loop state — forked Celery workers inherit asyncio state from
       the parent process, making asyncio.get_event_loop() unreliable.
    """
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        # We're already inside an event loop (e.g. called from async context via thread).
        # Use a thread-pool to create a new isolated loop.
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    # Standard Celery sync-worker path: always create a fresh loop.
    # asyncio.run() handles cleanup (close, shutdown_asyncgens) reliably.
    return asyncio.run(coro)


# Job bookkeeping lives in app/domain/processing_jobs.py so the supplier-catalog
# pipeline can reuse it with its own stage list; these thin aliases keep the
# existing call sites in this module unchanged.
_default_pipeline_steps = pj.default_pipeline_steps


def _latest_processing_job(db: Session, doc: Document) -> DocumentProcessingJob | None:
    return pj.latest_processing_job(db, doc.id)


def _get_or_create_processing_job(
    db: Session,
    doc: Document,
    *,
    current_step: str,
    celery_task_id: str | None = None,
) -> DocumentProcessingJob:
    # store and memory_seed are always already done by the time a task starts.
    return pj.get_or_create_processing_job(
        db,
        doc.id,
        current_step=current_step,
        celery_task_id=celery_task_id,
        already_done=("store", "memory_seed"),
    )


_ensure_step_entries = pj.ensure_step_entries
_set_job_step = pj.set_job_step
_step_status = pj.step_status
_skip_remaining_steps = pj.skip_remaining_steps
_finish_job = pj.finish_job
_touch_job = pj.touch_job


@celery_app.task(name="app.tasks.extraction.classify_document", bind=True, max_retries=2)
def classify_document(self, document_id: str, force: bool = False, priority: bool = False) -> dict:
    """Classify document type using the configured OCR/extraction model.

    priority=True routes downstream GPU tasks to gpu_priority queue so manual
    re-extractions jump ahead of the background batch queue.
    Updates Document.doc_type and doc_type_confidence.
    """
    logger.info("classify_start", document_id=document_id)

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "Document not found"}
        job = _get_or_create_processing_job(
            db,
            doc,
            current_step="classification",
            celery_task_id=getattr(self.request, "id", None),
        )
        _set_job_step(job, "store", "done")
        _set_job_step(job, "memory_seed", "done")
        _set_job_step(job, "classification", "running")

        metadata = doc.metadata_ or {}
        if not force and metadata.get("manual_doc_type_override") and doc.doc_type is not None:
            doc.doc_type_confidence = doc.doc_type_confidence or 1.0
            doc.status = DocumentStatus.extracting
            _set_job_step(job, "classification", "done")
            db.commit()
            doc_type = doc.doc_type.value
            _gpu_queue = "gpu_priority" if priority else "gpu"
            if doc_type == "invoice":
                _set_job_step(job, "extraction", "queued")
                extract_invoice.apply_async(args=[document_id], queue=_gpu_queue)
                db.commit()
            elif doc_type == "drawing":
                _set_job_step(job, "extraction", "queued")
                db.commit()
                extract_drawing_document.apply_async(args=[document_id], queue=_gpu_queue)
            elif doc_type in GENERIC_EXTRACTION_TYPES:
                _set_job_step(job, "extraction", "queued")
                db.commit()
                extract_generic_fields.apply_async(args=[document_id], queue=_gpu_queue)
            else:
                doc.status = DocumentStatus.needs_review
                _skip_remaining_steps(
                    job,
                    {"extraction", "sql_records", "memory_graph"},
                )
                _finish_job(job, "done")
                db.commit()
                _dispatch_post_classify_side_effects(doc, doc_type)
            logger.info(
                "classify_skipped_manual_override",
                document_id=document_id,
                doc_type=doc_type,
            )
            return {
                "document_id": document_id,
                "doc_type": doc_type,
                "confidence": doc.doc_type_confidence,
                "manual_override": True,
            }

        doc.status = DocumentStatus.classifying
        db.commit()

        # ── Early detection: drawing formats are unambiguous by extension ─────
        _drawing_extensions = frozenset(
            {"dxf", "dwg", "step", "stp", "iges", "igs", "slddrw", "ipt"}
        )
        _file_ext = doc.file_name.rsplit(".", 1)[-1].lower() if "." in doc.file_name else ""
        if _file_ext in _drawing_extensions:
            doc_type = "drawing"
            confidence = 1.0
        elif _try_classify_fns_upd_xml(doc):
            doc_type = "invoice"
            confidence = 1.0
            logger.info("classify_fast_path_fns_upd_xml", document_id=document_id)
        else:
            # Fast 1-page / text-layer retrieval for classification (avoids 15-page VLM OCR
            # before we even know the document type).
            text = _get_classification_text(doc)
            if not text:
                logger.warning("classify_no_text", document_id=document_id)
                doc.status = DocumentStatus.needs_review
                if doc.mime_type.startswith("image/"):
                    error = (
                        "Изображение требует модели с поддержкой vision. "
                        "Настройте Ollama vision-модель или llamacpp-модель с vision=true "
                        "в разделе Настройки → Модели."
                    )
                else:
                    error = "No text extracted from document"
                _set_job_step(job, "classification", "failed", error=error)
                _finish_job(job, "failed", error=error)
                db.commit()
                return {"error": error}

            # High-precision structural fast-path for standard Russian payment
            # invoices: header "Счёт/Счет на оплату" + valid 9-digit BIK + 20-digit
            # settlement account. Skips the classification LLM round-trip cleanly.
            _head = text[:3000]
            _is_std_invoice = False
            try:
                import re as _re

                from app.ai import ru_validators as _rv

                if _re.search(r"сч[её]т\s+(на\s+оплату|№)", _head, flags=_re.IGNORECASE):
                    _bik_m = _re.search(r"\bБИК\D{0,10}(\d{9})\b", _head, flags=_re.IGNORECASE)
                    _acc_m = _re.search(r"\b(40[5-8]\d{17})\b", _head)
                    if _bik_m and _acc_m and _rv.bik_valid(_bik_m.group(1)):
                        _is_std_invoice = True
            except Exception:
                _is_std_invoice = False

            if _is_std_invoice:
                doc_type = "invoice"
                confidence = 0.99
                logger.info("classify_fast_path_invoice", document_id=document_id)
            else:
                try:
                    from app.ai.router import ai_router
                    from app.tasks.gpu_lock import gpu_single_flight

                    with gpu_single_flight(f"classify:{document_id}"):
                        result = _run_async(ai_router.classify_document(text))
                    doc_type = result.get("type", "other")
                    confidence = result.get("confidence", 0.5)
                    valid_types = {t.value for t in DocumentType}
                    if doc_type not in valid_types:
                        doc_type = "other"
                except Exception as e:
                    logger.error("classify_error", document_id=document_id, error=str(e))
                    doc.status = DocumentStatus.needs_review
                    _set_job_step(job, "classification", "failed", error=str(e))
                    _finish_job(job, "failed", error=str(e))
                    db.commit()
                    self.retry(countdown=30, exc=e)
                    return {"error": str(e)}

        # Classify via Ollama
        try:
            doc.doc_type = DocumentType(doc_type)
            doc.doc_type_confidence = confidence
            doc.status = DocumentStatus.extracting
            _set_job_step(job, "classification", "done")
            db.commit()

            logger.info(
                "classify_done",
                document_id=document_id,
                doc_type=doc_type,
                confidence=confidence,
            )

            # Chain: if invoice → extract; if drawing → trigger drawing analysis
            _gpu_queue = "gpu_priority" if priority else "gpu"
            if doc_type == "invoice":
                _set_job_step(job, "extraction", "queued")
                extract_invoice.apply_async(args=[document_id], queue=_gpu_queue)
                db.commit()
            elif doc_type == "drawing":
                _set_job_step(job, "extraction", "queued")
                db.commit()
                extract_drawing_document.apply_async(args=[document_id], queue=_gpu_queue)
            elif doc_type in GENERIC_EXTRACTION_TYPES:
                _set_job_step(job, "extraction", "queued")
                db.commit()
                extract_generic_fields.apply_async(args=[document_id], queue=_gpu_queue)
            else:
                doc.status = DocumentStatus.needs_review
                _skip_remaining_steps(
                    job,
                    {"extraction", "sql_records", "memory_graph"},
                )
                _finish_job(job, "done")
                db.commit()
                _dispatch_post_classify_side_effects(doc, doc_type)

            return {
                "document_id": document_id,
                "doc_type": doc_type,
                "confidence": confidence,
            }

        except Exception as e:
            logger.error("classify_chain_error", document_id=document_id, error=str(e))
            doc.status = DocumentStatus.needs_review
            _set_job_step(job, "classification", "failed", error=str(e))
            _finish_job(job, "failed", error=str(e))
            db.commit()
            self.retry(countdown=30, exc=e)
            return {"error": str(e)}


@celery_app.task(name="app.tasks.extraction.extract_invoice", bind=True, max_retries=2)
def extract_invoice(self, document_id: str) -> dict:
    """Extract invoice fields using the configured OCR/extraction model.

    Creates DocumentExtraction, ExtractionFields, Invoice, InvoiceLines.
    """
    logger.info("extract_start", document_id=document_id)
    import time

    _t0 = time.monotonic()

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "Document not found"}
        job = _get_or_create_processing_job(
            db,
            doc,
            current_step="extraction",
            celery_task_id=getattr(self.request, "id", None),
        )
        _set_job_step(job, "extraction", "running")
        doc.status = DocumentStatus.extracting
        db.commit()

        # Deterministic Rust fast-path for FNS UPD XML (0 GPU LLM calls, 100% precision)
        _upd_parsed = (doc.metadata_ or {}).get("fns_upd_parsed")
        if not _upd_parsed and (
            (doc.file_name or "").lower().endswith(".xml") or "xml" in (doc.mime_type or "").lower()
        ):
            _raw_xml = _download_document(doc)
            if _raw_xml:
                from app.ai.parsers import parse_document as _parse_doc_xml

                _parsed_xml = _parse_doc_xml(_raw_xml, doc.file_name, doc.mime_type)
                if _parsed_xml.parser_name == "fns_upd_xml_rs" and _parsed_xml.meta.get("upd"):
                    _upd_parsed = _parsed_xml.meta["upd"]

        _extraction_model_override: str | None = None
        if isinstance(_upd_parsed, dict) and (
            _upd_parsed.get("number") or _upd_parsed.get("items")
        ):
            start_time = time.time()
            extracted = _convert_fns_upd_to_extracted_invoice(_upd_parsed)
            text = _upd_parsed.get("formatted_text") or ""
            processing_time_ms = int((time.time() - start_time) * 1000)
            _extraction_model_override = "fns_upd_xml_rs"
            logger.info(
                "extract_invoice_fns_upd_fast_path",
                document_id=document_id,
                invoice_number=extracted.get("invoice_number"),
                lines=len(extracted.get("lines") or []),
                processing_ms=processing_time_ms,
            )
        else:
            text = _get_document_text(doc)
            if not text:
                needs_ocr = (
                    doc.mime_type.startswith("image/")
                    or doc.mime_type == "application/pdf"
                    or (doc.file_name or "").lower().endswith(".pdf")
                )
                if needs_ocr:
                    chain = _resolve_ocr_model_chain()
                    if chain:
                        error = (
                            "OCR завершился без результата: все локальные vision-модели "
                            f"({', '.join(m for m, _ in chain)}) не ответили или вернули пустой текст. "
                            "Проверьте доступность Ollama/llamacpp и повторите позже."
                        )
                    else:
                        error = (
                            "Документ требует OCR, но ни одна vision-модель не настроена. "
                            "Настройте Ollama vision-модель или llamacpp-модель с vision=true "
                            "в разделе Настройки → Модели."
                        )
                else:
                    error = "No text extracted from document"
                doc.status = DocumentStatus.needs_review
                _set_job_step(job, "extraction", "failed", error=error)
                _finish_job(job, "failed", error=error)
                db.commit()
                return {"error": error}

            start_time = time.time()

            try:
                from app.ai.router import ai_router
                from app.tasks.gpu_lock import gpu_single_flight

                with gpu_single_flight(f"extract:{document_id}"):
                    _touch_job(db, job)  # reset watchdog timer: GPU acquired, inference starts now
                    extracted = _run_async(ai_router.extract_invoice(text))

                processing_time_ms = int((time.time() - start_time) * 1000)

                _recover_mandatory_fields_from_text(text, extracted)

            except Exception as e:
                logger.error("extract_error", document_id=document_id, error=str(e))
                doc.status = DocumentStatus.needs_review
                _set_job_step(job, "extraction", "failed", error=str(e))
                _finish_job(job, "failed", error=str(e))
                db.commit()
                self.retry(countdown=30, exc=e)
                return {"error": str(e)}

        # Validate arithmetic
        from app.ai.confidence import (
            compute_field_confidences,
            compute_overall_confidence,
            validate_arithmetic,
        )

        validation_errors = validate_arithmetic(extracted)

        # ── Large-model text fallback ────────────────────────────────────────
        # When primary OCR model produced arithmetic errors or missed mandatory
        # fields, retry with the user-configured OCR fallback model (typically
        # a larger, more capable local model).  This is text-based, so it works
        # for any document type and does not require re-rendering to images.
        _arith_errors = [e for e in validation_errors if e.get("error_type") == "arithmetic"]
        _mandatory_missing = not extracted.get("invoice_number") or not extracted.get(
            "invoice_date"
        )

        if _arith_errors or _mandatory_missing:
            _fb_model = _fb_provider = None
            try:
                # Запасная модель OCR — второй элемент цепочки задачи
                # invoice_ocr. Раньше читалась из ai_config: это было
                # единственное назначение без представления в маршрутизации,
                # и правка из GUI до сюда доходила только через зеркало.
                from app.ai.model_registry import ModelRegistry
                from app.ai.schemas import AITask
                from app.ai.task_routing import get_routing_for

                _fb_chain = get_routing_for(AITask.INVOICE_OCR).models
                _fb_key = _fb_chain[1] if len(_fb_chain) > 1 else None
                if _fb_key:
                    _reg = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
                    _fb_cap = _reg.models.get(_fb_key)
                    if _fb_cap:
                        _fb_model = _fb_cap.provider_model
                        _fb_provider = _fb_cap.provider.value
            except Exception as _fb_resolve_exc:
                logger.debug("ocr_fallback_resolve_failed", error=str(_fb_resolve_exc))

            if _fb_model:
                logger.info(
                    "extract_large_model_fallback_triggered",
                    document_id=document_id,
                    fallback_model=_fb_model,
                    arith_errors=len(_arith_errors),
                    mandatory_missing=_mandatory_missing,
                )
                try:
                    with gpu_single_flight(f"extract_fallback:{document_id}"):
                        _touch_job(db, job)  # reset watchdog: fallback inference starts
                        _fb_extracted = _run_async(
                            ai_router.extract_invoice_with_model(text, _fb_model, _fb_provider)
                        )
                    _recover_mandatory_fields_from_text(text, _fb_extracted)
                    _fb_errors = validate_arithmetic(_fb_extracted)
                    _fb_arith = [e for e in _fb_errors if e.get("error_type") == "arithmetic"]
                    _fb_mandatory_ok = bool(
                        _fb_extracted.get("invoice_number") and _fb_extracted.get("invoice_date")
                    )
                    _use_fb = len(_fb_arith) < len(_arith_errors) or (
                        _fb_mandatory_ok and _mandatory_missing
                    )
                    if _use_fb:
                        extracted = _fb_extracted
                        validation_errors = _fb_errors
                        _arith_errors = _fb_arith
                        _mandatory_missing = not _fb_mandatory_ok
                        logger.info(
                            "extract_large_model_fallback_used",
                            document_id=document_id,
                            arith_before=len(_arith_errors),
                            arith_after=len(_fb_arith),
                            mandatory_ok=_fb_mandatory_ok,
                        )
                    else:
                        logger.info(
                            "extract_large_model_fallback_not_better",
                            document_id=document_id,
                            fb_arith_errors=len(_fb_arith),
                        )
                except Exception as _fb_exc:
                    logger.warning(
                        "extract_large_model_fallback_failed",
                        document_id=document_id,
                        error=str(_fb_exc),
                    )

        # ── Vision fallback ──────────────────────────────────────────────────
        # When text-based extraction (including large-model retry) still has
        # arithmetic errors or missing fields, re-extract from page images.
        # The vision model can read visual table layout (column positions) which
        # resolves discount-column confusion and other layout-dependent errors.
        _is_visual = (doc.mime_type or "").startswith(("image/", "application/pdf")) or (
            doc.file_name or ""
        ).lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".bmp"))

        if (_arith_errors or _mandatory_missing) and _is_visual:
            logger.info(
                "extract_vision_fallback_triggered",
                document_id=document_id,
                arith_errors=len(_arith_errors),
                mandatory_missing=_mandatory_missing,
            )
            _doc_content = _download_document(doc)
            if _doc_content:
                vision_result = _vision_extract_invoice(_doc_content)
                if vision_result:
                    vision_errors = validate_arithmetic(vision_result)
                    _vision_arith_errors = [
                        e for e in vision_errors if e.get("error_type") == "arithmetic"
                    ]
                    _vision_mandatory_ok = bool(
                        vision_result.get("invoice_number") and vision_result.get("invoice_date")
                    )
                    _use_vision = len(_vision_arith_errors) < len(_arith_errors) or (
                        _vision_mandatory_ok and _mandatory_missing
                    )
                    if _use_vision:
                        extracted = vision_result
                        validation_errors = vision_errors
                        logger.info(
                            "extract_vision_fallback_used",
                            document_id=document_id,
                            arith_before=len(_arith_errors),
                            arith_after=len(_vision_arith_errors),
                            mandatory_ok=_vision_mandatory_ok,
                        )
                    else:
                        logger.info(
                            "extract_vision_fallback_not_better",
                            document_id=document_id,
                            vision_arith_errors=len(_vision_arith_errors),
                        )

        # ── Post-extraction sanitization ─────────────────────────────────────
        # Rule-based fixes applied after all LLM/vision attempts: derive missing
        # subtotal from total-tax, correct BIK ↔ account swaps, sanitize INN
        # Cyrillic look-alikes, and snap 1-2 digit OCR typos in buyer.inn to a
        # verified known buyer Party.
        _sanitize_extracted_amounts(extracted)
        _sanitize_bank_requisites(extracted)
        _sanitize_party_inn(extracted.get("supplier"))
        _sanitize_party_inn(extracted.get("buyer"))
        _snap_invalid_buyer_inn(db, extracted, document_id)
        # Re-validate after sanitization (sanitized fields may fix arith errors)
        validation_errors = validate_arithmetic(extracted)

        ai_confidences = extracted.get("field_confidences", {})
        field_confs = compute_field_confidences(extracted, ai_confidences, validation_errors)
        overall_confidence = compute_overall_confidence(field_confs)

        # Bbox binding
        bbox_map: dict[str, dict | None] = {}
        try:
            content = _download_document(doc)
            if content:
                from app.ai.pdf_processor import bind_bboxes, extract_pdf

                pdf_data = extract_pdf(content, render_pages=False)
                field_values = {fc.field_name: fc.value for fc in field_confs}
                bbox_map = bind_bboxes(pdf_data.pages, field_values)
        except Exception as e:
            logger.warning("bbox_binding_failed", error=str(e))

        # Apply normalization rules before saving
        field_confs = _apply_normalization_rules(db, field_confs)

        # Save DocumentExtraction
        import hashlib as _hashlib

        from app.ai.extraction_prompts import EXTRACT_INVOICE_PROMPT as _EXT_PROMPT
        from app.ai.model_resolver import get_ocr_model as _get_ocr

        _ocr_cfg = _get_ocr()
        _prompt_hash = _hashlib.sha1((_EXT_PROMPT + _ocr_cfg.model).encode()).hexdigest()[:8]
        _effective_model_name = (
            _extraction_model_override or f"{_ocr_cfg.provider}/{_ocr_cfg.model}@{_prompt_hash}"
        )
        extraction = DocumentExtraction(
            document_id=doc.id,
            model_name=_effective_model_name,
            raw_output=extracted,
            structured_data=extracted,
            overall_confidence=overall_confidence,
            processing_time_ms=processing_time_ms,
        )
        db.add(extraction)
        db.flush()
        _set_job_step(job, "extraction", "done")

        # Save ExtractionFields
        for fc in field_confs:
            bbox = bbox_map.get(fc.field_name)
            ef = ExtractionField(
                extraction_id=extraction.id,
                field_name=fc.field_name,
                field_value=fc.value,
                confidence=fc.confidence,
                confidence_reason=fc.reason,
                bbox_page=bbox["page"] if bbox else None,
                bbox_x=bbox["x"] if bbox else None,
                bbox_y=bbox["y"] if bbox else None,
                bbox_w=bbox["w"] if bbox else None,
                bbox_h=bbox["h"] if bbox else None,
            )
            db.add(ef)

        doc.status = DocumentStatus.needs_review
        _finish_job(job, "done")

        # Record control-digit failures so the review UI / agent can flag them
        # ("ИНН/счёт не прошёл контрольную сумму — проверьте") even on manual review.
        _csum = _checksum_issues(extracted)
        doc.metadata_ = {**(doc.metadata_ or {}), "checksum_issues": _csum}
        if _csum:
            logger.warning("extract_checksum_issues", document_id=document_id, issues=_csum)

        # Queue auto-verification. A per-upload ``auto_verify`` flag wins; when
        # absent, fall back to the global ``auto_verify_enabled`` config (on by
        # default) so email-ingested and bulk-uploaded invoices are auto-approved
        # when confident — minimal human intervention.
        doc_meta = doc.metadata_ or {}
        _auto_verify = doc_meta.get("auto_verify")
        if _auto_verify is None:
            from app.api.ai_settings import get_ai_config as _get_ai_cfg

            _auto_verify = bool(_get_ai_cfg().get("auto_verify_enabled", True))
        if _auto_verify:
            auto_verify_document.delay(document_id)
            logger.info("auto_verify_queued", document_id=document_id)

        db.commit()

        # NOTE: embedding is intentionally NOT queued here. It is built exactly
        # once, on approval, by process_approved_document (with richer data:
        # parties, ИНН, line items). Embedding pre-approval would (a) double the
        # GPU work — it was re-embedded on approve anyway — and (b) vectorise
        # data that may still change during human review. Documents that stay in
        # needs_review get embedded when they are approved.

        logger.info(
            "extract_done",
            document_id=document_id,
            confidence=overall_confidence,
            field_count=len(field_confs),
            processing_ms=processing_time_ms,
            validation_errors=len(validation_errors),
        )

        return {
            "document_id": document_id,
            "overall_confidence": overall_confidence,
            "field_count": len(field_confs),
            "validation_errors": validation_errors,
        }


#: Non-invoice document types that get structured field extraction.
GENERIC_EXTRACTION_TYPES = frozenset({"letter", "contract", "act", "waybill", "commercial_offer"})


@celery_app.task(name="app.tasks.extraction.extract_generic_fields", bind=True, max_retries=2)
def extract_generic_fields(self, document_id: str) -> dict:
    """Extract editable fields for non-invoice documents (letter/contract/act/…).

    Mirrors :func:`extract_invoice` but stores a flat, type-aware field list into
    DocumentExtraction / ExtractionField so the same review UI can display and
    correct them. No arithmetic validation (not financial line items).
    """
    logger.info("extract_generic_start", document_id=document_id)
    import time

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "Document not found"}
        job = _get_or_create_processing_job(
            db,
            doc,
            current_step="extraction",
            celery_task_id=getattr(self.request, "id", None),
        )
        _set_job_step(job, "extraction", "running")
        doc.status = DocumentStatus.extracting
        db.commit()

        doc_type = doc.doc_type.value if doc.doc_type else "other"
        text = _get_document_text(doc)
        if not text:
            error = "No text extracted from document"
            doc.status = DocumentStatus.needs_review
            _set_job_step(job, "extraction", "failed", error=error)
            _finish_job(job, "failed", error=error)
            db.commit()
            return {"error": error}

        start_time = time.time()
        try:
            from app.ai.router import ai_router

            result = _run_async(ai_router.extract_document_fields(text, doc_type))
            processing_time_ms = int((time.time() - start_time) * 1000)
        except Exception as e:
            logger.error("extract_generic_error", document_id=document_id, error=str(e))
            doc.status = DocumentStatus.needs_review
            _set_job_step(job, "extraction", "failed", error=str(e))
            _finish_job(job, "failed", error=str(e))
            db.commit()
            self.retry(countdown=30, exc=e)
            return {"error": str(e)}

        raw_fields = result.get("fields") or []
        # Normalize to (name, value, confidence) triples.
        triples: list[tuple[str, str | None, float]] = []
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()
            if not name:
                continue
            value = f.get("value")
            value = None if value is None else str(value)
            try:
                conf = float(f.get("confidence", 0.6))
            except (TypeError, ValueError):
                conf = 0.6
            triples.append((name, value, max(0.0, min(1.0, conf))))

        present_confs = [c for _, v, c in triples if v is not None and str(v).strip() != ""]
        overall_confidence = sum(present_confs) / len(present_confs) if present_confs else 0.0

        # Bbox binding (only meaningful for PDFs with a text layer).
        bbox_map: dict[str, dict | None] = {}
        try:
            content = _download_document(doc)
            if content and doc.mime_type == "application/pdf":
                from app.ai.pdf_processor import bind_bboxes, extract_pdf

                pdf_data = extract_pdf(content, render_pages=False)
                bbox_map = bind_bboxes(pdf_data.pages, {n: v for n, v, _ in triples})
        except Exception as e:
            logger.warning("generic_bbox_binding_failed", error=str(e))

        from app.ai.model_resolver import get_ocr_model as _get_ocr

        _ocr_cfg = _get_ocr()
        extraction = DocumentExtraction(
            document_id=doc.id,
            model_name=f"{_ocr_cfg.provider}/{_ocr_cfg.model}",
            raw_output=result,
            structured_data=result,
            overall_confidence=overall_confidence,
            processing_time_ms=processing_time_ms,
        )
        db.add(extraction)
        db.flush()
        _set_job_step(job, "extraction", "done")

        for name, value, conf in triples:
            bbox = bbox_map.get(name)
            db.add(
                ExtractionField(
                    extraction_id=extraction.id,
                    field_name=name,
                    field_value=value,
                    confidence=conf,
                    bbox_page=bbox["page"] if bbox else None,
                    bbox_x=bbox["x"] if bbox else None,
                    bbox_y=bbox["y"] if bbox else None,
                    bbox_w=bbox["w"] if bbox else None,
                    bbox_h=bbox["h"] if bbox else None,
                )
            )

        # Auto-approve non-invoice documents when enabled globally & for this doc_type
        # and classification confidence meets the configured threshold.
        from app.api.ai_settings import get_ai_config as _get_ai_cfg

        _cfg = _get_ai_cfg()
        _doc_meta = doc.metadata_ or {}
        _auto_verify_flag = _doc_meta.get("auto_verify")
        if _auto_verify_flag is None:
            _auto_verify_flag = bool(_cfg.get("auto_verify_enabled", True))
        _type_map = _cfg.get("auto_approve_doc_types") or {}
        _type_allowed = bool(_type_map.get(doc_type, True))
        _generic_threshold = float(
            _cfg.get("auto_approve_generic_confidence_threshold", 0.75) or 0.75
        )
        _cls_conf = float(doc.doc_type_confidence or 0.0)
        _manual_override = bool(_doc_meta.get("manual_doc_type_override"))

        if (
            _auto_verify_flag
            and _type_allowed
            and (_manual_override or _cls_conf >= _generic_threshold)
        ):
            doc.status = DocumentStatus.approved
            doc.metadata_ = {
                **_doc_meta,
                "auto_verify_reason": "auto_approved",
                "auto_approve_threshold": _generic_threshold,
            }
            _set_job_step(job, "sql_records", "skipped")
            _finish_job(job, "done")
            db.commit()
            process_approved_document.delay(document_id)
            logger.info(
                "extract_generic_auto_approved",
                document_id=document_id,
                doc_type=doc_type,
                classification_confidence=_cls_conf,
                field_count=len(triples),
            )
            return {
                "document_id": document_id,
                "doc_type": doc_type,
                "field_count": len(triples),
                "overall_confidence": overall_confidence,
                "auto_approved": True,
            }

        _hold_reason = (
            "auto_approve_disabled_for_type"
            if not (_auto_verify_flag and _type_allowed)
            else "low_classification_confidence"
        )
        doc.status = DocumentStatus.needs_review
        doc.metadata_ = {
            **_doc_meta,
            "auto_verify_reason": _hold_reason,
            "auto_approve_threshold": _generic_threshold,
        }
        _skip_remaining_steps(job, {"sql_records", "memory_graph"})
        _finish_job(job, "done")
        db.commit()

        try:
            from app.tasks.embedding import embed_document

            embed_document.delay(document_id)
        except Exception as _e:
            logger.warning(
                "embed_queue_failed_post_generic", document_id=document_id, error=str(_e)
            )

        logger.info(
            "extract_generic_done",
            document_id=document_id,
            doc_type=doc_type,
            field_count=len(triples),
            confidence=overall_confidence,
        )
        return {
            "document_id": document_id,
            "doc_type": doc_type,
            "field_count": len(triples),
            "overall_confidence": overall_confidence,
        }


_PART_CLASS_LABELS_RU: dict[str, str] = {
    "rotational": "Тело вращения (вал / втулка / фланец)",
    "prismatic": "Корпусная / призматическая деталь",
    "sheet": "Листовая деталь",
}

_SURFACE_TO_FEATURE_TYPE: dict[str, str] = {
    "hole": "hole",
    "blind_hole": "hole",
    "through_hole": "hole",
    "thread_internal": "thread",
    "thread_external": "thread",
    "plane": "surface",
    "pocket": "pocket",
    "slot": "slot",
    "groove": "groove",
    "external_cylinder": "contour",
    "internal_cylinder": "hole",
    "chamfer": "chamfer",
}


def _build_drawing_extraction_fields(
    analysis,
    iso,
    *,
    blank_type: str | None = None,
) -> list[tuple[str, str | None, float, str | None]]:
    """Build (field_name, field_value, confidence, confidence_reason) tuples for ExtractionPanel."""
    conf_map = {"high": 0.92, "medium": 0.78, "low": 0.45, "missing": 0.2}
    base_conf = conf_map.get(getattr(analysis, "confidence", "medium"), 0.78)
    mat_conf = conf_map.get(getattr(analysis, "material_confidence", "high"), base_conf)

    fields: list[tuple[str, str | None, float, str | None]] = []

    def _add(name: str, value: str | None, conf: float, reason: str | None = None) -> None:
        fields.append((name, value, max(0.0, min(1.0, conf)), reason))

    # 1. GOST 2.104 Title Block
    _add(
        "drawing.part_name",
        analysis.part_name or None,
        base_conf if analysis.part_name else 0.25,
        None if analysis.part_name else "Наименование не распознано в штампе",
    )
    _add(
        "drawing.designation",
        analysis.designation or None,
        0.92 if analysis.designation else 0.3,
        None if analysis.designation else "Обозначение не распознано в штампе",
    )
    if analysis.material:
        _add("drawing.material", analysis.material, mat_conf, None)
        _add(
            "drawing.iso_group",
            f"ISO {iso.group} — {iso.label}",
            mat_conf,
            None,
        )
    else:
        _add(
            "drawing.material",
            None,
            0.2,
            "Не распознан в штампе — укажите марку материала вручную",
        )
        _add(
            "drawing.iso_group",
            None,
            0.2,
            "Определяется после указания материала",
        )

    if analysis.mass_kg is not None:
        _add("drawing.mass_kg", f"{analysis.mass_kg:g} кг", 0.9, None)
    if analysis.scale:
        _add("drawing.scale", str(analysis.scale), 0.9, None)

    # 2. Geometry & Blank
    pclass_raw = (analysis.part_class or "").lower()
    _add(
        "drawing.part_class",
        _PART_CLASS_LABELS_RU.get(pclass_raw, analysis.part_class or "Деталь"),
        base_conf,
        None,
    )
    eff_blank = (
        blank_type
        or analysis.blank_type
        or (
            "отливка" if (analysis.material and iso.group == "K") else analysis.blank_recommendation
        )
    )
    if eff_blank:
        _add("drawing.blank_type", str(eff_blank), base_conf, None)

    dim_parts: list[str] = []
    if analysis.overall_diameter_mm:
        dim_parts.append(f"Ø{analysis.overall_diameter_mm:g}")
    if analysis.overall_length_mm:
        dim_parts.append(f"L={analysis.overall_length_mm:g}")
    if analysis.overall_width_mm:
        dim_parts.append(f"B={analysis.overall_width_mm:g}")
    if analysis.overall_height_mm:
        dim_parts.append(f"H={analysis.overall_height_mm:g}")
    if dim_parts:
        _add("drawing.dimensions", " × ".join(dim_parts) + " мм", base_conf, None)

    rough_parts: list[str] = []
    if analysis.general_roughness_ra is not None:
        rough_parts.append(f"Ra {analysis.general_roughness_ra:g}")
    if analysis.hardness_hrc is not None:
        rough_parts.append(f"{analysis.hardness_hrc:g} HRC")
    if rough_parts:
        _add("drawing.general_roughness", "; ".join(rough_parts), base_conf, None)

    # 3. Surfaces & Technical Requirements
    surfaces = analysis.surfaces or []
    _add(
        "drawing.surfaces_count",
        str(len(surfaces)),
        base_conf if surfaces else 0.3,
        None if surfaces else "Поверхности не выделены — проверьте качество скана",
    )
    if surfaces:
        surf_lines: list[str] = []
        for s in surfaces[:12]:
            bits = [s.name]
            if s.thread_spec and s.thread_spec.lower() not in s.name.lower():
                bits.append(s.thread_spec)
            if s.tolerance and s.tolerance not in s.name:
                bits.append(s.tolerance)
            if s.roughness_ra is not None:
                bits.append(f"Ra {s.roughness_ra:g}")
            surf_lines.append(" ".join(bits))
        if len(surfaces) > 12:
            surf_lines.append(f"+ ещё {len(surfaces) - 12}")
        _add("drawing.key_surfaces", "; ".join(surf_lines), base_conf, None)

    if analysis.technical_requirements:
        _add(
            "drawing.technical_requirements",
            "; ".join(str(t) for t in analysis.technical_requirements[:8]),
            base_conf,
            None,
        )

    # 4. Extended tech-process (GOST ESTD) & 3D/assembly parameters
    _drawing_kind_labels = {
        "part": "Деталь",
        "assembly": "Сборочный чертёж (СБ)",
        "weldment": "Сварной узел",
        "sheet_metal": "Листовая деталь",
        "construction": "Строительный чертёж",
        "scheme": "Схема",
    }
    dkind = getattr(analysis, "drawing_kind", None)
    if dkind:
        _add(
            "drawing.drawing_kind",
            _drawing_kind_labels.get(str(dkind).lower(), str(dkind)),
            base_conf,
            None,
        )
    if getattr(analysis, "heat_treatment", None):
        _add("drawing.heat_treatment", str(analysis.heat_treatment), base_conf, None)
    if getattr(analysis, "coating", None):
        _add("drawing.coating", str(analysis.coating), base_conf, None)
    if getattr(analysis, "general_tolerance_class", None):
        _add("drawing.general_tolerance", str(analysis.general_tolerance_class), base_conf, None)
    datum_bases = getattr(analysis, "datum_bases", None) or []
    if datum_bases:
        _add("drawing.datum_bases", ", ".join(str(b) for b in datum_bases[:10]), base_conf, None)
    if getattr(analysis, "sheet_thickness_mm", None) or getattr(analysis, "bend_count", None):
        sm_parts: list[str] = []
        if getattr(analysis, "sheet_thickness_mm", None):
            sm_parts.append(f"s={analysis.sheet_thickness_mm:g} мм")
        if getattr(analysis, "bend_count", None):
            sm_parts.append(f"гибов: {analysis.bend_count}")
        if getattr(analysis, "bend_radius_mm", None):
            sm_parts.append(f"R={analysis.bend_radius_mm:g} мм")
        _add("drawing.sheet_metal_params", ", ".join(sm_parts), base_conf, None)
    weld_joints = getattr(analysis, "weld_joints", None) or []
    if weld_joints:
        _add("drawing.weld_joints", "; ".join(str(w) for w in weld_joints[:8]), base_conf, None)
    bom_items = getattr(analysis, "bom_items", None) or []
    if bom_items:
        bom_preview = [
            f"{item.position}. {item.name} ({item.quantity} шт.)" for item in bom_items[:10]
        ]
        if len(bom_items) > 10:
            bom_preview.append(f"+ ещё {len(bom_items) - 10}")
        _add("drawing.bom_summary", "; ".join(bom_preview), base_conf, None)

    return fields


def _sync_drawing_record_from_analysis(
    db: Session,
    doc: Document,
    analysis,
    *,
    fmt: str,
) -> uuid.UUID:
    """Upsert (deduplicate) the linked Drawing + DrawingFeature rows for a Document."""
    from app.db.models import (
        Drawing,
        DrawingFeature,
        DrawingStatus,
        FeatureDimension,
        FeatureSurface,
    )
    from app.tasks.drawing_analysis import (
        _safe_dim_type,
        _safe_feature_type,
        _safe_roughness_type,
    )

    existing_rows = (
        db.execute(
            select(Drawing).where(Drawing.document_id == doc.id).order_by(Drawing.created_at.desc())
        )
        .scalars()
        .all()
    )
    if existing_rows:
        drawing = existing_rows[0]
        # Clean up any duplicate empty Drawing rows created by prior failed retries
        for dup in existing_rows[1:]:
            db.delete(dup)
    else:
        drawing = Drawing(
            document_id=doc.id,
            filename=doc.file_name,
            format=fmt,
            is_confidential=True,
            status=DrawingStatus.uploaded,
            metadata_={"storage_path": doc.storage_path or "", "from_document": True},
        )
        db.add(drawing)
        db.flush()

    drawing.drawing_number = analysis.designation or drawing.drawing_number
    drawing.part_class = analysis.part_class or drawing.part_class
    drawing.drawing_type = "detail"
    drawing.title_block = {
        "title": analysis.part_name,
        "drawing_number": analysis.designation,
        "material": analysis.material,
        "mass_kg": analysis.mass_kg,
        "scale": analysis.scale,
        "hardness_hrc": analysis.hardness_hrc,
        "general_roughness_ra": analysis.general_roughness_ra,
        "technical_requirements": list(analysis.technical_requirements or []),
    }
    drawing.status = DrawingStatus.analyzed if analysis.material else DrawingStatus.needs_review
    drawing.metadata_ = {
        **(drawing.metadata_ or {}),
        "storage_path": doc.storage_path or "",
        "from_document": True,
        "orientation_applied": getattr(analysis, "orientation_applied", "0"),
        "vlm_analysis": analysis.model_dump(),
    }

    # Replace extracted features cleanly
    old_feats = (
        db.execute(select(DrawingFeature).where(DrawingFeature.drawing_id == drawing.id))
        .scalars()
        .all()
    )
    for old_f in old_feats:
        db.delete(old_f)
    db.flush()

    for idx, surf in enumerate((analysis.surfaces or [])[:60]):
        ftype = _safe_feature_type(_SURFACE_TO_FEATURE_TYPE.get(surf.surface_type, "other"))
        feat = DrawingFeature(
            drawing_id=drawing.id,
            feature_type=ftype,
            name=surf.name or f"Поверхность {idx + 1}",
            description=surf.gdt_notes or surf.thread_spec,
            sort_order=idx,
            confidence=0.88 if analysis.confidence == "high" else 0.75,
            source_view="full",
            ai_raw=surf.model_dump(),
        )
        db.add(feat)
        db.flush()
        if surf.diameter_mm is not None:
            db.add(
                FeatureDimension(
                    feature_id=feat.id,
                    dim_type=_safe_dim_type("diameter"),
                    nominal=float(surf.diameter_mm),
                    unit="mm",
                    fit_system=surf.tolerance,
                    label=f"Ø{surf.diameter_mm:g}"
                    + (f" {surf.tolerance}" if surf.tolerance else ""),
                )
            )
        if surf.length_mm is not None:
            db.add(
                FeatureDimension(
                    feature_id=feat.id,
                    dim_type=_safe_dim_type("linear"),
                    nominal=float(surf.length_mm),
                    unit="mm",
                    label=f"L={surf.length_mm:g}",
                )
            )
        if surf.roughness_ra is not None:
            db.add(
                FeatureSurface(
                    feature_id=feat.id,
                    roughness_type=_safe_roughness_type("Ra"),
                    value=float(surf.roughness_ra),
                    machining_required=True,
                )
            )

    db.flush()
    return drawing.id


@celery_app.task(name="app.tasks.extraction.extract_drawing_document", bind=True, max_retries=2)
def extract_drawing_document(self, document_id: str) -> dict:
    """Extract GOST 2.104 title block + geometry fields for a drawing Document.

    Populates DocumentExtraction + ExtractionField so /documents/[id]/review
    displays editable drawing fields, and syncs the linked Drawing + DrawingFeature
    rows without duplicates.
    """
    logger.info("extract_drawing_doc_start", document_id=document_id)
    import time

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "Document not found"}
        job = _get_or_create_processing_job(
            db,
            doc,
            current_step="extraction",
            celery_task_id=getattr(self.request, "id", None),
        )
        _set_job_step(job, "extraction", "running")
        doc.status = DocumentStatus.extracting
        db.commit()

        file_bytes = _download_document(doc)
        if not file_bytes:
            error = "Не удалось загрузить файл чертежа из хранилища"
            doc.status = DocumentStatus.needs_review
            _set_job_step(job, "extraction", "failed", error=error)
            _finish_job(job, "failed", error=error)
            db.commit()
            return {"error": error}

        ext = doc.file_name.rsplit(".", 1)[-1].lower() if "." in (doc.file_name or "") else "pdf"
        raster_or_pdf = ext in {"png", "jpg", "jpeg", "webp", "tif", "tiff", "bmp", "gif", "pdf"}

        start_time = time.time()
        try:
            from app.domain.drawing_process_planner import (
                DrawingVisionAnalysis,
                ExtractedSurface,
                build_clarification_assessment,
                read_drawing_with_vlm,
            )
            from app.domain.tool_selection import classify_iso_material
            from app.tasks.gpu_lock import gpu_single_flight

            if raster_or_pdf:
                with gpu_single_flight(f"extract_drawing:{document_id}"):
                    _touch_job(db, job)
                    analysis, vlm_model = _run_async(
                        read_drawing_with_vlm(
                            file_bytes,
                            mime_type=doc.mime_type,
                            file_name=doc.file_name,
                        )
                    )
            else:
                # Vector/3D CAD formats (DXF/DWG/STEP/IGES/SVG): run CAD drawing pipeline
                from app.db.models import Drawing, DrawingFeature, DrawingStatus
                from app.tasks.drawing_analysis import _analyze_drawing_async

                existing = (
                    db.execute(
                        select(Drawing)
                        .where(Drawing.document_id == doc.id)
                        .order_by(Drawing.created_at.desc())
                    )
                    .scalars()
                    .first()
                )
                if not existing:
                    existing = Drawing(
                        document_id=doc.id,
                        filename=doc.file_name,
                        format=ext,
                        is_confidential=True,
                        status=DrawingStatus.uploaded,
                        metadata_={"storage_path": doc.storage_path or "", "from_document": True},
                    )
                    db.add(existing)
                    db.commit()
                    db.refresh(existing)
                with gpu_single_flight(f"extract_drawing:{document_id}"):
                    _touch_job(db, job)
                    _run_async(_analyze_drawing_async(str(existing.id), None, False, 6, None))
                db.refresh(existing)
                tb = existing.title_block or {}
                feats = (
                    db.execute(
                        select(DrawingFeature).where(DrawingFeature.drawing_id == existing.id)
                    )
                    .scalars()
                    .all()
                )
                analysis = DrawingVisionAnalysis(
                    part_name=str(tb.get("title") or doc.file_name),
                    designation=tb.get("drawing_number") or existing.drawing_number,
                    material=tb.get("material"),
                    material_confidence="high" if tb.get("material") else "missing",
                    mass_kg=tb.get("mass_kg"),
                    scale=tb.get("scale"),
                    part_class=existing.part_class or "prismatic",
                    surfaces=[
                        ExtractedSurface(name=f.name, surface_type="plane") for f in feats[:20]
                    ],
                    confidence="high" if tb.get("material") else "medium",
                )
                vlm_model = "cad+vlm"

            processing_time_ms = int((time.time() - start_time) * 1000)
        except Exception as exc:
            logger.error("extract_drawing_doc_error", document_id=document_id, error=str(exc))
            doc.status = DocumentStatus.needs_review
            _set_job_step(job, "extraction", "failed", error=str(exc))
            _finish_job(job, "failed", error=str(exc))
            db.commit()
            self.retry(countdown=30, exc=exc)
            return {"error": str(exc)}

        iso = classify_iso_material(analysis.material, analysis.hardness_hrc)
        clarification = build_clarification_assessment(analysis, iso)
        from app.domain.drawing_process_planner import build_cad_3d_spec_from_analysis

        cad_3d_spec = build_cad_3d_spec_from_analysis(analysis)
        field_tuples = _build_drawing_extraction_fields(
            analysis,
            iso,
            blank_type=clarification["inferred_blank_type"],
        )

        present_confs = [c for _, v, c, _ in field_tuples if v is not None and str(v).strip() != ""]
        overall_confidence = sum(present_confs) / len(present_confs) if present_confs else 0.0
        if not analysis.material:
            overall_confidence = min(overall_confidence, 0.55)

        structured_payload = {
            "drawing": analysis.model_dump(),
            "cad_3d_spec": cad_3d_spec,
            "iso_material": (
                {"group": iso.group, "label": iso.label} if analysis.material else None
            ),
            "needs_clarification": clarification["needs_clarification"],
            "missing_fields": clarification["missing_fields"],
        }

        extraction = DocumentExtraction(
            document_id=doc.id,
            model_name=str(vlm_model),
            raw_output=structured_payload,
            structured_data=structured_payload,
            overall_confidence=overall_confidence,
            processing_time_ms=processing_time_ms,
        )
        db.add(extraction)
        db.flush()

        for fname, fval, fconf, freason in field_tuples:
            db.add(
                ExtractionField(
                    extraction_id=extraction.id,
                    field_name=fname,
                    field_value=fval,
                    confidence=fconf,
                    confidence_reason=freason,
                )
            )

        _set_job_step(job, "extraction", "done")

        # Sync linked Drawing + DrawingFeature rows (only for raster/PDF; CAD already synced)
        drawing_id: uuid.UUID | None = None
        if raster_or_pdf:
            try:
                drawing_id = _sync_drawing_record_from_analysis(db, doc, analysis, fmt=ext)
                _set_job_step(job, "sql_records", "done")
            except Exception as sync_exc:
                logger.warning(
                    "drawing_sync_from_doc_failed", document_id=document_id, error=str(sync_exc)
                )
                _set_job_step(job, "sql_records", "failed", error=str(sync_exc))
        else:
            _set_job_step(job, "sql_records", "done")

        # Update document metadata and status
        _doc_meta = dict(doc.metadata_ or {})
        if drawing_id is not None:
            _doc_meta["drawing_id"] = str(drawing_id)
            try:
                from app.db.models import Drawing as _DrwModel

                _drw_row = db.get(_DrwModel, drawing_id)
                if _drw_row is not None:
                    _drw_row.metadata_ = {
                        **(_drw_row.metadata_ or {}),
                        "cad_3d_spec": cad_3d_spec,
                        "drawing_kind": getattr(analysis, "drawing_kind", "part"),
                    }
            except Exception as _drw_exc:
                logger.debug("drawing_cad_3d_spec_sync_failed", error=str(_drw_exc))
        _doc_meta["drawing_passport"] = {
            "drawing_kind": getattr(analysis, "drawing_kind", "part"),
            "part_name": analysis.part_name,
            "designation": analysis.designation,
            "material": analysis.material,
            "mass_kg": analysis.mass_kg,
            "scale": analysis.scale,
            "surfaces_count": len(analysis.surfaces or []),
            "cad_3d_spec_ready": bool(cad_3d_spec.get("model_3d_ready")),
            "tech_process_ready": bool(cad_3d_spec.get("tech_process_ready")),
        }
        doc.metadata_ = _doc_meta
        doc.status = DocumentStatus.needs_review
        _set_job_step(job, "memory_graph", "skipped")
        _finish_job(job, "done")
        db.commit()

        # Auto-enqueue CAD vectorization if user enabled vectorize_drawing and it wasn't queued yet
        if (
            raster_or_pdf
            and _doc_meta.get("vectorize_drawing")
            and not _doc_meta.get("cad_generation_id")
            and doc.storage_path
        ):
            try:
                from app.services.drawing_vectorize_bridge import (
                    enqueue_drawing_vectorization_sync,
                )

                enqueue_drawing_vectorization_sync(
                    db,
                    storage_path=doc.storage_path,
                    filename=doc.file_name or "drawing",
                    owner_sub=doc.owner_sub or "system",
                    source_document_id=doc.id,
                    drawing_id=drawing_id,
                    vectorize_method=str(_doc_meta.get("vectorize_method") or "auto"),
                    sheet_format=_doc_meta.get("sheet_format"),
                    pdf_dpi=int(_doc_meta.get("pdf_dpi") or 300),
                    pdf_pages=_doc_meta.get("pdf_pages"),
                    auto_upscale=_doc_meta.get("auto_upscale"),
                    seed_cad_3d_spec=cad_3d_spec,
                )
            except Exception as _vec_exc:
                logger.warning(
                    "extract_drawing_vectorize_enqueue_failed",
                    document_id=document_id,
                    error=str(_vec_exc),
                )

        try:
            from app.tasks.embedding import embed_document

            embed_document.delay(document_id)
        except Exception as _e:
            logger.warning(
                "embed_queue_failed_post_drawing", document_id=document_id, error=str(_e)
            )

        logger.info(
            "extract_drawing_doc_done",
            document_id=document_id,
            drawing_id=str(drawing_id) if drawing_id else None,
            field_count=len(field_tuples),
            material=analysis.material,
            surfaces=len(analysis.surfaces or []),
        )
        return {
            "document_id": document_id,
            "drawing_id": str(drawing_id) if drawing_id else None,
            "doc_type": "drawing",
            "field_count": len(field_tuples),
            "overall_confidence": overall_confidence,
            "material": analysis.material,
        }


@celery_app.task(name="app.tasks.extraction.process_document")
def process_document(document_id: str, force: bool = False, priority: bool = False) -> dict:
    """Full pipeline: classify → extract → validate.

    Entry point for newly ingested documents.
    priority=True routes downstream GPU tasks to gpu_priority queue.
    """
    return classify_document(document_id, force, priority)


def _dispatch_post_classify_side_effects(doc: Document, doc_type: str) -> None:
    """Ensure documents that skip structured extraction still get Qdrant embeddings & catalog routing."""
    try:
        from app.tasks.embedding import embed_document

        embed_document.delay(str(doc.id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("embed_queue_failed_post_classify", document_id=str(doc.id), error=str(exc))

    meta = doc.metadata_ or {}
    if doc_type == "supplier_catalog" and meta.get("supplier_id") and doc.storage_path:
        try:
            from app.tasks.drawing_analysis import ingest_supplier_catalog

            ingest_supplier_catalog.delay(
                str(meta["supplier_id"]),
                str(doc.storage_path),
                doc.file_name or "catalog",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "supplier_catalog_queue_failed",
                document_id=str(doc.id),
                error=str(exc),
            )


def _try_classify_fns_upd_xml(doc: Document) -> bool:
    """Fast-path: detect FNS UPD XML via Rust aidocs_fastcore without any LLM call."""
    fname = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()
    if not (fname.endswith(".xml") or "xml" in mime):
        return False
    content = _download_document(doc)
    if not content:
        return False
    from app.ai.parsers import parse_document

    parsed = parse_document(content, doc.file_name, doc.mime_type)
    if parsed.parser_name == "fns_upd_xml_rs" and isinstance(parsed.meta.get("upd"), dict):
        doc.metadata_ = {
            **(doc.metadata_ or {}),
            "fns_upd_parsed": parsed.meta["upd"],
            "doc_type_source": "fns_upd_xml",
        }
        return True
    return False


def _to_float_or_none(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def _convert_fns_upd_to_extracted_invoice(upd: dict) -> dict:
    """Convert Rust aidocs_fastcore.parse_fns_upd_xml output into canonical extract_invoice dict."""
    currency_raw = str(upd.get("currency_code") or upd.get("currency") or "RUB").strip().upper()
    currency_map = {"643": "RUB", "810": "RUB", "840": "USD", "978": "EUR", "156": "CNY"}
    currency = currency_map.get(currency_raw, currency_raw or "RUB")

    seller = upd.get("seller") or {}
    buyer = upd.get("buyer") or {}
    totals = upd.get("totals") or {}
    raw_items = upd.get("items") or upd.get("lines") or []

    lines: list[dict] = []
    for idx, item in enumerate(raw_items, start=1):
        qty = _to_float_or_none(item.get("quantity")) or 1.0
        unit_price = _to_float_or_none(item.get("unit_price") or item.get("price"))
        amount_wo_vat = _to_float_or_none(item.get("amount_without_vat") or item.get("amount"))
        total_w_vat = _to_float_or_none(item.get("amount_with_vat") or item.get("total_with_vat"))
        vat_rate_raw = str(item.get("vat_rate") or "").strip()
        vat_rate = _to_float_or_none(vat_rate_raw.replace("%", ""))
        line_vat = None
        if amount_wo_vat is not None and total_w_vat is not None:
            line_vat = round(total_w_vat - amount_wo_vat, 2)
        lines.append(
            {
                "line_number": int(item.get("line_no") or idx),
                "article": item.get("sku") or item.get("code") or item.get("article") or None,
                "description": str(item.get("name") or item.get("description") or "").strip(),
                "unit": str(
                    item.get("unit") or item.get("unit_code") or item.get("okei") or "шт"
                ).strip(),
                "quantity": qty,
                "unit_price": unit_price,
                "amount": amount_wo_vat if amount_wo_vat is not None else total_w_vat,
                "vat_rate": vat_rate,
                "vat_amount": line_vat,
                "total_with_vat": total_w_vat if total_w_vat is not None else amount_wo_vat,
            }
        )

    subtotal = _to_float_or_none(totals.get("amount_without_vat"))
    vat_amount = _to_float_or_none(totals.get("vat_amount"))
    total_amount = _to_float_or_none(totals.get("amount_with_vat"))
    if total_amount is None and subtotal is not None:
        total_amount = round(subtotal + (vat_amount or 0.0), 2)

    return {
        "invoice_number": str(upd.get("number") or "").strip() or None,
        "invoice_date": str(upd.get("date") or "").strip() or None,
        "currency": currency,
        "supplier": {
            "name": seller.get("name") or None,
            "inn": seller.get("inn") or None,
            "kpp": seller.get("kpp") or None,
        },
        "buyer": {
            "name": buyer.get("name") or None,
            "inn": buyer.get("inn") or None,
            "kpp": buyer.get("kpp") or None,
        },
        "subtotal": subtotal,
        "vat_amount": vat_amount,
        "total_amount": total_amount,
        "lines": lines,
        "field_confidences": {
            "invoice_number": 0.99,
            "invoice_date": 0.99,
            "supplier.name": 0.99,
            "supplier.inn": 0.99,
            "buyer.name": 0.99,
            "buyer.inn": 0.99,
            "total_amount": 0.99,
            "vat_amount": 0.99,
        },
    }


def _get_classification_text(doc: Document) -> str:
    """Fast text retrieval for classify_document: avoids OCR-ing all 15 pages of a scanned PDF."""
    from app.ai.parsers import parse_document

    content = _download_document(doc)
    if not content:
        return ""

    parsed = parse_document(content, doc.file_name, doc.mime_type)
    if parsed.text.strip():
        return parsed.text

    if not parsed.needs_ocr:
        return parsed.text

    is_pdf = doc.mime_type == "application/pdf" or (doc.file_name or "").lower().endswith(".pdf")
    if not is_pdf:
        return _get_document_text(doc)

    # Check full OCR cache first, then page-1 classification OCR cache.
    full_cache_path = f"{doc.storage_path}.ocr.txt" if getattr(doc, "storage_path", None) else None
    page1_cache_path = (
        f"{doc.storage_path}.page1.ocr.txt" if getattr(doc, "storage_path", None) else None
    )
    for cpath in (full_cache_path, page1_cache_path):
        if not cpath:
            continue
        try:
            from app.storage import download_file

            cached_bytes = download_file(cpath)
            if cached_bytes:
                cached_text = cached_bytes.decode("utf-8", errors="replace")
                if cached_text.strip():
                    return cached_text
        except Exception as exc:
            logger.debug("classify_ocr_cache_miss", path=cpath, error=str(exc))

    # OCR ONLY page 1 to determine document type quickly.
    text = _ocr_pdf_content(content, doc, page_indices=[0])
    if text and text.strip() and page1_cache_path:
        try:
            from app.storage import upload_file

            upload_file(
                text.encode("utf-8"),
                page1_cache_path,
                content_type="text/plain; charset=utf-8",
            )
        except Exception as exc:
            logger.warning("page1_ocr_cache_save_failed", document_id=str(doc.id), error=str(exc))
    return text


def _get_document_text(doc: Document) -> str:
    """Get text via the parser registry; run hybrid/full VLM OCR when pages lack a text layer.

    Text-bearing formats (PDF text layer, DOCX, XLSX, ODS, RTF, EML, DXF/DWG, STEP, plain
    text) are handled by :func:`app.ai.parsers.parse_document`. Hybrid PDFs (some text pages
    + some scanned pages) OCR only the missing scanned pages and merge them in page order.
    Images and fully scanned PDFs are routed to the local VLM OCR fallback below.
    """
    import time

    from app.ai.parsers import parse_document

    content = _download_document(doc)
    if not content:
        return ""

    parsed = parse_document(content, doc.file_name, doc.mime_type)

    # Hybrid PDF: merge existing text-layer pages with VLM OCR for scanned pages only.
    missing_pages = (parsed.meta or {}).get("ocr_missing_pages") or []
    if parsed.text.strip() and missing_pages:
        hybrid_cache = (
            f"{doc.storage_path}.hybrid.ocr.txt" if getattr(doc, "storage_path", None) else None
        )
        if hybrid_cache:
            try:
                from app.storage import download_file

                cached_bytes = download_file(hybrid_cache)
                if cached_bytes:
                    cached_text = cached_bytes.decode("utf-8", errors="replace")
                    if cached_text.strip():
                        return cached_text
            except Exception as exc:
                logger.debug("hybrid_ocr_cache_miss", path=hybrid_cache, error=str(exc))

        ocr_missing = _ocr_pdf_content(content, doc, page_indices=missing_pages)
        if ocr_missing.strip():
            # Splice text pages and OCR pages in ascending page order.
            page_map: dict[int, str] = {
                int(k): v for k, v in ((parsed.meta or {}).get("page_texts") or {}).items()
            }
            import re as _re

            for block in _re.split(r"(?=\[Страница \d+\])", ocr_missing):
                m = _re.match(r"\[Страница (\d+)\]\s*(.*)", block.strip(), flags=_re.DOTALL)
                if m and m.group(2).strip():
                    page_map[int(m.group(1)) - 1] = m.group(2).strip()
            merged = "\n\n".join(
                f"[Страница {idx + 1}]\n{page_map[idx]}" for idx in sorted(page_map)
            )
            if hybrid_cache and merged.strip():
                try:
                    from app.storage import upload_file

                    upload_file(
                        merged.encode("utf-8"),
                        hybrid_cache,
                        content_type="text/plain; charset=utf-8",
                    )
                except Exception as exc:
                    logger.warning(
                        "hybrid_ocr_cache_save_failed", document_id=str(doc.id), error=str(exc)
                    )
            return merged
        return parsed.text

    if parsed.text.strip():
        return parsed.text

    if not parsed.needs_ocr:
        # Nothing extractable and not an OCR candidate (e.g. unsupported binary).
        return parsed.text

    # Check cached VLM OCR text in MinIO to avoid running full page-by-page VLM OCR
    # 3 times (classify → extract → auto_verify) on the same scanned PDF/image.
    cache_path = f"{doc.storage_path}.ocr.txt" if getattr(doc, "storage_path", None) else None
    if cache_path:
        try:
            from app.storage import download_file

            cached_bytes = download_file(cache_path)
            if cached_bytes:
                cached_text = cached_bytes.decode("utf-8", errors="replace")
                if cached_text.strip():
                    logger.info(
                        "ocr_text_cache_hit",
                        document_id=str(doc.id),
                        chars=len(cached_text),
                    )
                    return cached_text
        except Exception as exc:
            logger.debug("ocr_text_cache_miss", path=cache_path, error=str(exc))

    # OCR fallback — strictly local VLM (see _ocr_*_content).
    is_pdf = doc.mime_type == "application/pdf" or (doc.file_name or "").lower().endswith(".pdf")
    if is_pdf:
        text = _ocr_pdf_content(content, doc)
        if not text.strip():
            logger.warning("pdf_ocr_empty_retry", document_id=str(doc.id))
            time.sleep(10)
            text = _ocr_pdf_content(content, doc)
    else:
        # Otherwise it is an image flagged for OCR.
        text = _ocr_image_content(content, doc.mime_type, doc)
        if not text.strip():
            logger.warning("image_ocr_empty_retry", document_id=str(doc.id))
            time.sleep(10)
            text = _ocr_image_content(content, doc.mime_type, doc)

    if text and text.strip() and cache_path:
        try:
            from app.storage import upload_file

            upload_file(
                text.encode("utf-8"),
                cache_path,
                content_type="text/plain; charset=utf-8",
            )
            logger.info("ocr_text_cache_saved", document_id=str(doc.id), chars=len(text))
        except Exception as exc:
            logger.warning("ocr_text_cache_save_failed", document_id=str(doc.id), error=str(exc))
    return text


def _get_configured_ocr_model() -> str:
    """Read OCR model name from ai_config (via model_resolver). Legacy: returns only model name."""
    from app.ai.model_resolver import get_ocr_model

    return get_ocr_model().model


def _get_configured_ocr_model_and_provider() -> tuple[str, str]:
    """Read OCR model + provider from ai_config (via model_resolver)."""
    from app.ai.model_resolver import get_ocr_model

    cfg = get_ocr_model()
    return cfg.model, cfg.provider


def _ollama_vision_ocr(images_b64: list[str], ollama_model: str, prompt: str) -> str:
    """Call Ollama vision API with the model the user configured. Retries once on cold-start empty."""
    import time

    import httpx

    from app.ai.ollama_client import _ensure_ollama_gpu_allowed

    _ensure_ollama_gpu_allowed()

    def _call() -> str:
        resp = httpx.post(
            f"{str(settings.ollama_url).rstrip('/')}/api/chat",
            json={
                "model": ollama_model,
                "messages": [{"role": "user", "content": prompt, "images": images_b64}],
                "stream": False,
                # Disable extended thinking: qwen3.5:9b (and other thinking models)
                # otherwise spend the whole token budget on reasoning and return an
                # EMPTY transcription — the cause of ~300 s "empty, try next" OCR
                # stalls. OCR is pure transcription; no reasoning is needed.
                "think": False,
                "options": {
                    "temperature": 0.0,
                    # Bound generation so a misbehaving run can't burn the full
                    # 300 s timeout; enough for a dense full-page invoice.
                    "num_predict": 8192,
                },
            },
            timeout=300.0,
        )
        resp.raise_for_status()
        return resp.json().get("message", {}).get("content", "")

    # Retry on BOTH transient errors (e.g. a 400/503 while Ollama is loading the
    # model, with OLLAMA_NUM_PARALLEL=1 + a queue) and cold-start empty output.
    # Two attempts with a short backoff — enough to ride out a model load.
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            text = _call()
            if text.strip():
                return text
            logger.warning("ollama_vision_ocr_empty_retry", model=ollama_model, attempt=attempt)
        except Exception as e:  # noqa: BLE001
            last_err = e
            logger.warning(
                "ollama_vision_ocr_error_retry", model=ollama_model, attempt=attempt, error=str(e)
            )
        time.sleep(5)
    if last_err is not None:
        logger.warning("ollama_vision_ocr_failed", model=ollama_model, error=str(last_err))
    else:
        logger.warning("ollama_vision_ocr_empty", model=ollama_model)
    return ""


def _strata_vision_ocr(images_b64: list[str], prompt: str) -> str:
    """Send images to Strata (OpenAI-compatible /v1/chat/completions).

    Without this branch a Strata OCR assignment fell into the Ollama branch
    with Strata's model name. Reasoning is switched off so the text lands in
    `content`; the node's address and key come from the provider registry.
    """
    import httpx

    from app.ai.provider_registry import select_instance
    from app.ai.schemas import ProviderKind

    node = select_instance(ProviderKind.STRATA)
    base = node.base_url.rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {node.api_key}"} if node.api_key else {}
    content: list[dict] = [{"type": "text", "text": prompt}]
    for img in images_b64:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}})
    try:
        resp = httpx.post(
            f"{base}/v1/chat/completions",
            headers=headers,
            json={
                "model": "strata",
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.0,
                "reasoning_effort": "none",
                "stream": False,
            },
            # A model unloaded by idle time loads again first (~30-60 s).
            timeout=600.0,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or []
        if choices:
            return (choices[0].get("message") or {}).get("content") or ""
    except Exception as e:
        logger.warning("strata_vision_ocr_failed", error=str(e)[:300])
    return ""


def _llamacpp_vision_ocr(images_b64: list[str], prompt: str) -> str:
    """Send images to llamacpp via OpenAI-compatible /v1/chat/completions."""
    import httpx

    base = settings.llamacpp_url.rstrip("/")
    # Strip /v1 suffix if already included in the configured URL
    if base.endswith("/v1"):
        base = base[:-3]

    content: list[dict] = [{"type": "text", "text": prompt}]
    for img in images_b64:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{img}"},
            }
        )

    try:
        resp = httpx.post(
            f"{base}/v1/chat/completions",
            json={
                "model": "local",
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.0,
                "stream": False,
            },
            timeout=300.0,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            return msg.get("content") or ""
    except Exception as e:
        logger.warning("llamacpp_vision_ocr_failed", error=str(e))
    return ""


_OCR_PROMPT = (
    "Распознай ВЕСЬ текст на изображении документа. "
    "Точно сохрани: номера счётов/договоров, даты, ИНН, КПП, ОГРН, БИК, "
    "расчётные и корреспондентские счета, наименования организаций и товаров, "
    "единицы измерения, количества, цены, суммы, НДС, итоговые суммы. "
    "Таблицы сохрани построчно. Если текст нечёткий — распознай максимально точно. "
    "Верни ТОЛЬКО текст без пояснений."
)


def _preprocess_image(content: bytes) -> bytes:
    """Enhance image contrast/brightness for better OCR on dark or washed-out scans."""
    try:
        import io

        from PIL import Image, ImageEnhance

        img = Image.open(io.BytesIO(content)).convert("RGB")
        img = ImageEnhance.Contrast(img).enhance(1.5)
        img = ImageEnhance.Sharpness(img).enhance(1.3)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False)
        return buf.getvalue()
    except Exception:
        return content


def _provider_supports_vision(model: str, provider: str) -> bool:
    """Whether a (model, provider) pair can accept images.

    llama.cpp must report vision support via /props; other local providers
    (Ollama, vLLM, lmstudio) are assumed capable when the user configured them
    for OCR. Cloud providers are never reached here (INVOICE_OCR is confidential
    and routing validation rejects non-local keys).
    """
    if provider != "llamacpp":
        return True
    import httpx

    try:
        resp = httpx.get(
            f"{settings.llamacpp_url.rstrip('/v1').rstrip('/')}/props",
            timeout=5.0,
        )
        props = resp.json()
        modalities = props.get("modalities") or {}
        if modalities.get("vision") or props.get("vision"):
            return True
    except Exception:
        pass
    logger.info("ocr_llamacpp_no_vision_skip", model=model)
    return False


def _resolve_vision_ocr_model() -> tuple[str, str] | None:
    """Return the primary (model, provider) for vision OCR, or None if unusable."""
    model, provider = _get_configured_ocr_model_and_provider()
    return (model, provider) if _provider_supports_vision(model, provider) else None


def _resolve_ocr_model_chain() -> list[tuple[str, str]]:
    """Ordered list of local (model, provider) OCR candidates to try in turn.

    Built from the INVOICE_OCR task routing (``models[0]`` is primary, the rest
    are fallbacks), filtered to vision-capable providers. Falls back to the
    single configured OCR model when routing is unavailable. All candidates are
    local — confidentiality is preserved.
    """
    chain: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    try:
        from app.ai.schemas import AITask
        from app.ai.task_routing import _registry as _routing_registry
        from app.ai.task_routing import get_routing_for

        routing = get_routing_for(AITask.INVOICE_OCR)
        for key in routing.models:
            model = provider = None
            try:
                cap = _routing_registry().models.get(key)
                if cap is not None:
                    model, provider = cap.provider_model, cap.provider.value
            except Exception:
                model = provider = None
            if not model or not provider:
                continue
            pair = (model, provider)
            if pair in seen or not _provider_supports_vision(model, provider):
                continue
            seen.add(pair)
            chain.append(pair)
    except Exception as exc:
        logger.debug("ocr_chain_routing_unavailable", error=str(exc))

    if not chain:
        primary = _resolve_vision_ocr_model()
        if primary:
            chain.append(primary)
    return chain


def _preprocess_ocr_page(raw_image: bytes) -> bytes:
    """Enhance a rendered page/image for OCR: CLAHE + deskew, contrast fallback."""
    try:
        from app.ai.drawing_preprocessor import preprocess_drawing_image

        pre = preprocess_drawing_image(raw_image, fmt="pdf_raster", max_views=1)
        if pre.full_image:
            return pre.full_image
    except Exception as exc:
        logger.debug("ocr_preprocess_drawing_failed", error=str(exc))
    return _preprocess_image(raw_image)


def _ocr_image_with_chain(image_bytes: bytes, chain: list[tuple[str, str]]) -> str:
    """OCR a single already-encoded image, trying each model until non-empty."""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    for model, provider in chain:
        if provider == "llamacpp":
            text = _llamacpp_vision_ocr([encoded], _OCR_PROMPT)
        elif provider == "strata":
            text = _strata_vision_ocr([encoded], _OCR_PROMPT)
        else:
            text = _ollama_vision_ocr([encoded], model, _OCR_PROMPT)
        if text.strip():
            return text
        logger.info("ocr_model_empty_try_next", model=model, provider=provider)
    return ""


def _ocr_image_content(content: bytes, mime_type: str, doc: Document) -> str:
    """OCR an image using the local vision model chain (strictly local)."""
    chain = _resolve_ocr_model_chain()
    if not chain:
        logger.warning(
            "image_ocr_skipped_no_vision_model",
            document_id=str(doc.id),
            hint="Configure an Ollama vision model or a llamacpp model with vision support",
        )
        return ""
    logger.info("image_ocr_start", document_id=str(doc.id), candidates=len(chain))
    enhanced = _preprocess_ocr_page(content)
    text = _ocr_image_with_chain(enhanced, chain)
    logger.info("image_ocr_done", document_id=str(doc.id), text_len=len(text))
    return text


def _ocr_pdf_content(
    content: bytes,
    doc: Document,
    *,
    page_indices: list[int] | None = None,
) -> str:
    """OCR a scanned PDF page-by-page with the local vision model chain.

    When ``page_indices`` (0-based) is provided, only those pages are rendered and OCR'd.
    Reuses ``.page1.ocr.txt`` when available so page 1 is never OCR'd twice across
    classification and full extraction.
    """
    chain = _resolve_ocr_model_chain()
    if not chain:
        logger.warning(
            "pdf_ocr_skipped_no_vision_model",
            document_id=str(doc.id),
            hint="Configure an Ollama vision model or a llamacpp model with vision support",
        )
        return ""
    try:
        import fitz

        max_pages = getattr(settings, "ocr_max_pages", 15)
        scale = getattr(settings, "ocr_render_scale", 2.5)
        cached_page1_text: str | None = None
        if (page_indices is None or (len(page_indices) > 1 and 0 in page_indices)) and getattr(
            doc, "storage_path", None
        ):
            try:
                from app.storage import download_file

                raw_p1 = download_file(f"{doc.storage_path}.page1.ocr.txt")
                if raw_p1:
                    txt_p1 = raw_p1.decode("utf-8", errors="replace").strip()
                    if txt_p1:
                        cached_page1_text = txt_p1
            except Exception as exc:
                logger.debug("page1_ocr_reuse_miss", document_id=str(doc.id), error=str(exc))

        selected_pages: list[tuple[int, bytes | None]] = []
        with fitz.open(stream=content, filetype="pdf") as pdf:
            total = len(pdf)
            if page_indices is not None:
                indices = [i for i in sorted(set(page_indices)) if 0 <= i < total][:max_pages]
            else:
                indices = list(range(min(total, max_pages)))
            for i in indices:
                if i == 0 and cached_page1_text:
                    selected_pages.append((i, None))
                else:
                    pixmap = pdf[i].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                    selected_pages.append((i, _preprocess_ocr_page(pixmap.tobytes("png"))))
        if not selected_pages:
            return ""
        logger.info(
            "pdf_ocr_start",
            document_id=str(doc.id),
            pages=len(selected_pages),
            candidates=len(chain),
        )
        parts: list[str] = []
        for idx, image_bytes in selected_pages:
            if idx == 0 and image_bytes is None and cached_page1_text:
                if cached_page1_text.startswith("[Страница 1]"):
                    parts.append(cached_page1_text)
                else:
                    parts.append(f"[Страница 1]\n{cached_page1_text}")
                continue
            if image_bytes is None:
                continue
            page_text = _ocr_image_with_chain(image_bytes, chain)
            if page_text.strip():
                parts.append(f"[Страница {idx + 1}]\n{page_text.strip()}")
        text = "\n\n".join(parts)
        logger.info("pdf_ocr_done", document_id=str(doc.id), text_len=len(text))
        return text
    except Exception as e:
        logger.warning("pdf_ocr_failed", document_id=str(doc.id), error=str(e))
        return ""


def _vision_extract_invoice(content: bytes) -> dict | None:
    """Extract invoice fields directly from page images using vision model.

    Converts the PDF (or image) to rendered page images and sends them to the
    configured vision model with a structured JSON extraction prompt.  Used as a
    fallback when text-based extraction produced arithmetic errors or failed to
    find mandatory fields (invoice_number / invoice_date).

    Returns parsed dict on success, None on any failure.
    """
    import json as _json
    import re as _re

    chain = _resolve_ocr_model_chain()
    if not chain:
        logger.warning("vision_extract_no_model_configured")
        return None

    from app.ai.extraction_prompts import EXTRACT_INVOICE_VISION_PROMPT

    # Render up to 4 pages — enough for a multi-page invoice with a cover and items.
    max_pages = min(getattr(settings, "ocr_max_pages", 15), 4)
    scale = getattr(settings, "ocr_render_scale", 2.0)
    images_b64: list[str] = []

    try:
        import fitz

        with fitz.open(stream=content, filetype="pdf") as pdf:
            for i in range(min(len(pdf), max_pages)):
                pixmap = pdf[i].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                image_bytes = _preprocess_ocr_page(pixmap.tobytes("png"))
                images_b64.append(base64.b64encode(image_bytes).decode("ascii"))
    except Exception as exc:
        # Maybe it is already an image, not a PDF.
        try:
            preprocessed = _preprocess_ocr_page(content)
            images_b64 = [base64.b64encode(preprocessed).decode("ascii")]
        except Exception:
            logger.warning("vision_extract_render_failed", error=str(exc))
            return None

    if not images_b64:
        return None

    logger.info("vision_extract_start", pages=len(images_b64), candidates=len(chain))

    # Process pages sequentially, then merge — mirrors _ocr_pdf_content to avoid
    # table/field mixing that occurs when many pages are sent in a single request.
    merged: dict = {}
    pages_processed = 0

    for page_idx, page_b64 in enumerate(images_b64):
        page_result: dict | None = None

        for model, provider in chain:
            if provider == "llamacpp":
                raw = _llamacpp_vision_ocr([page_b64], EXTRACT_INVOICE_VISION_PROMPT)
            elif provider == "strata":
                raw = _strata_vision_ocr([page_b64], EXTRACT_INVOICE_VISION_PROMPT)
            else:
                raw = _ollama_vision_ocr([page_b64], model, EXTRACT_INVOICE_VISION_PROMPT)

            if not raw.strip():
                logger.info("vision_extract_page_empty", page=page_idx + 1, model=model)
                continue

            m = _re.search(r"\{.*\}", raw, _re.DOTALL)
            if m:
                try:
                    page_result = _json.loads(m.group())
                    logger.info("vision_extract_page_done", page=page_idx + 1, model=model)
                    break
                except _json.JSONDecodeError:
                    pass

            logger.info(
                "vision_extract_page_no_json", page=page_idx + 1, model=model, raw_len=len(raw)
            )

        if page_result is None:
            continue

        pages_processed += 1
        if page_idx == 0:
            # Header fields come from page 1; initialise merged with full result
            merged = page_result
        else:
            # Subsequent pages: accumulate line items only; never overwrite
            # header fields (invoice_number, supplier, totals) from page 1.
            page_lines = page_result.get("lines") or []
            if page_lines:
                existing_lines = merged.setdefault("lines", [])
                existing_lines.extend(page_lines)

    if not merged:
        return None

    logger.info("vision_extract_done", pages_processed=pages_processed)
    return merged


def _download_document(doc: Document) -> bytes | None:
    """Download document content from MinIO."""
    try:
        from app.storage import download_file

        return download_file(doc.storage_path)
    except Exception as e:
        logger.warning("document_download_failed", error=str(e), path=doc.storage_path)
        return None


def _apply_normalization_rules(db: Session, field_confs: list) -> list:
    """Apply active NormalizationRules to extracted field values before saving."""
    import re

    from app.db.models import NormalizationRule, NormRuleStatus

    active_rules = (
        db.execute(
            select(NormalizationRule).where(NormalizationRule.status == NormRuleStatus.active)
        )
        .scalars()
        .all()
    )

    if not active_rules:
        return field_confs

    for fc in field_confs:
        for rule in active_rules:
            if rule.field_name != fc.field_name:
                continue
            if not fc.value:
                continue

            old_val = fc.value
            if rule.is_regex:
                try:
                    new_val = re.sub(rule.pattern, rule.replacement, old_val)
                except re.error:
                    continue
            else:
                if old_val == rule.pattern:
                    new_val = rule.replacement
                else:
                    continue

            if new_val != old_val:
                fc = fc._replace(value=new_val) if hasattr(fc, "_replace") else fc
                # For dataclass-like objects, update in place
                if hasattr(fc, "value"):
                    fc.value = new_val
                fc.reason = "normalization_applied"
                rule.apply_count += 1
                rule.last_applied_at = datetime.now(UTC)
                logger.info(
                    "norm_rule_applied",
                    field=fc.field_name,
                    old=old_val,
                    new=new_val,
                    rule_id=str(rule.id),
                )

    return field_confs


_NUMERIC_CMP_FIELDS = {"total_amount", "subtotal", "tax_amount"}


def _values_agree(field: str, main_val, other_val) -> bool:
    """Compare two extracted field values; use float tolerance for monetary amounts."""
    if field in _NUMERIC_CMP_FIELDS:
        try:
            return rv._approx(float(main_val), float(other_val))
        except (TypeError, ValueError):
            pass
    return str(main_val).strip() == str(other_val).strip()


def _compare_extractions(
    main: dict, others: list[dict], threshold: float = 0.95
) -> tuple[bool, float]:
    """Compare key invoice fields across all model extractions.

    Rules:
    - invoice_number and invoice_date are mandatory: if either is missing in
      main extraction → reject immediately (score=0).
    - For each key field present in main, check that ALL other extractions agree.
    - Score = fraction of agreeing fields. Approves when score >= ``threshold``
      (the user-configured auto-approve confidence threshold).
    """
    MANDATORY = {"invoice_number", "invoice_date"}
    STRICT_VERIFY_FIELDS = {"invoice_number", "invoice_date", "total_amount"}
    KEY_FIELDS = [
        "invoice_number",
        "invoice_date",
        "total_amount",
        "currency",
        "subtotal",
        "tax_amount",
    ]

    # Mandatory fields must be present
    for mf in MANDATORY:
        if not main.get(mf):
            logger.info(
                "auto_verify_reject_mandatory_missing",
                field=mf,
                value=main.get(mf),
            )
            return False, 0.0

    if not others:
        return False, 0.0

    agreements = 0
    total = 0
    for field in KEY_FIELDS:
        main_val = main.get(field)
        if main_val is None:
            continue
        # For non-mandatory/derived fields (subtotal, tax_amount, currency), if
        # all verify models simply omitted the field (returned None), do not
        # penalise the main extraction for having derived or found it.
        if field not in STRICT_VERIFY_FIELDS and all(o.get(field) is None for o in others):
            continue
        total += 1
        all_match = True
        for o in others:
            other_val = o.get(field)
            if other_val is None:
                if field in STRICT_VERIFY_FIELDS:
                    all_match = False
                    break
                continue
            if not _values_agree(field, main_val, other_val):
                all_match = False
                break
        if all_match:
            agreements += 1

    if total == 0:
        return False, 0.0
    score = agreements / total
    return score >= threshold, score


def _upsert_party(db: Session, data: dict, role: str) -> uuid.UUID | None:
    """Create or update a Party from extracted supplier/buyer data. Returns party.id or None."""
    if not data:
        return None
    name = data.get("name")
    inn = data.get("inn")
    if not name and not inn:
        return None

    from app.db.models import Party, PartyRole

    try:
        party_role = PartyRole(role)
    except ValueError:
        party_role = PartyRole.supplier

    def _by_inn():
        # Tolerate pre-existing duplicates: pick the oldest deterministically
        # instead of crashing with MultipleResultsFound.
        return (
            db.execute(select(Party).where(Party.inn == inn).order_by(Party.created_at.asc()))
            .scalars()
            .first()
        )

    party = _by_inn() if inn else None

    # Fall back to name match (covers suppliers without INN or OCR errors in INN)
    if party is None and name:
        normalized = name.strip().upper()
        party = (
            db.execute(
                select(Party)
                .where(
                    func.upper(func.trim(Party.name)) == normalized,
                    Party.role.in_([PartyRole.supplier, PartyRole.both, party_role]),
                )
                .order_by(Party.created_at.asc())
            )
            .scalars()
            .first()
        )

    if party is None:
        from sqlalchemy.exc import IntegrityError

        new_party = Party(name=name or inn, inn=inn, role=party_role)
        try:
            # SAVEPOINT so a unique-violation from a concurrent worker doesn't
            # poison the surrounding transaction. ``add`` must be INSIDE the
            # nested block so a rollback discards the pending INSERT — otherwise
            # the orphaned object is re-flushed later and crashes the txn.
            with db.begin_nested():
                db.add(new_party)
                db.flush()
            party = new_party
        except IntegrityError:
            # The SAVEPOINT rollback already discarded the pending INSERT
            # (``add`` was inside it), so just re-select the row that won.
            party = _by_inn() if inn else None
            if party is None:
                raise

    # Update fields only if extracted value is non-empty and current value is null
    def _set_if_better(attr: str, value):
        if value and not getattr(party, attr, None):
            setattr(party, attr, value)

    _set_if_better("name", name)
    _set_if_better("kpp", data.get("kpp"))
    _set_if_better("address", data.get("address"))
    _set_if_better("bank_name", data.get("bank_name"))
    _set_if_better("bank_bik", data.get("bank_bik"))
    _set_if_better("bank_account", data.get("bank_account"))
    _set_if_better("corr_account", data.get("corr_account"))
    _set_if_better("contact_phone", data.get("phone"))
    _set_if_better("contact_email", data.get("email"))
    db.flush()
    return party.id


def _checksum_issues(extracted: dict) -> list[str]:
    """Checksummable fields that are PRESENT but FAIL their control-digit check.

    A non-empty result means the invoice must not be auto-approved — wrong digits
    in an ИНН or bank account could route a payment to the wrong recipient, so it
    is held for mandatory human review (draft-first safety gate).
    """
    from app.ai import ru_validators as rv

    issues: list[str] = []
    supplier = extracted.get("supplier") or {}
    bik = supplier.get("bank_bik")

    if supplier.get("inn") and not rv.inn_valid(supplier["inn"]):
        issues.append("supplier.inn")
    if bik and not rv.bik_valid(bik):
        issues.append("supplier.bank_bik")
    if supplier.get("bank_account") and bik and not rv.account_valid(supplier["bank_account"], bik):
        issues.append("supplier.bank_account")
    if (
        supplier.get("corr_account")
        and bik
        and not rv.corr_account_valid(supplier["corr_account"], bik)
    ):
        issues.append("supplier.corr_account")
    return issues


def _cr_fallback(
    main_data: dict,
    text: str,
    sig,
    checksum_problems: list,
    cfg: dict,
    threshold: float,
    document_id: str,
    main_extraction,
    field_confs: list,
    db,
):
    """Re-extract with the large CR-fallback reasoning model (Ollama, LOCAL).

    Called when the primary extraction fails checksum or confidence gates.
    Returns updated (main_data, sig, checksum_problems) so the caller can
    decide whether to approve or hold for review.

    Security: the CR fallback model MUST be a local Ollama model.
    Cloud APIs are never used for invoice re-extraction (confidential docs).
    """
    from app.ai.confidence import (
        compute_field_confidences,
        significant_fields_confidence,
        validate_arithmetic,
    )

    # Модель рассуждения — из маршрутизации задач, как и везде. Здесь она
    # читалась из ai_config, то есть из второго хранилища: правка назначения
    # доходила сюда только через зеркало, а оно обновляется лишь при
    # сохранении из интерфейса.
    from app.ai.model_resolver import get_reasoning_model
    from app.ai.router import ai_router
    from app.tasks.gpu_lock import gpu_single_flight

    _cr_cfg = get_reasoning_model(confidential=True)
    cr_model = _cr_cfg.model or ""
    cr_provider = _cr_cfg.provider or "ollama"

    # Only proceed if a local CR model is configured.
    # Cloud providers are explicitly forbidden for invoice docs (security policy).
    if not cr_model or cr_provider not in ("ollama", "llamacpp", "strata"):
        logger.info(
            "cr_fallback_skipped",
            document_id=document_id,
            reason="no_local_cr_model",
            model=cr_model,
            provider=cr_provider,
        )
        return main_data, sig, checksum_problems

    logger.info(
        "cr_fallback_start",
        document_id=document_id,
        model=cr_model,
        provider=cr_provider,
        checksum_issues=checksum_problems,
        low_fields=[f["field"] for f in sig.low_fields],
    )

    try:
        with gpu_single_flight(f"cr_fallback:{document_id}"):
            cr_data = _run_async(ai_router.extract_invoice_with_model(text, cr_model, cr_provider))
    except Exception as exc:
        logger.warning("cr_fallback_failed", document_id=document_id, error=str(exc))
        return main_data, sig, checksum_problems

    if not cr_data:
        logger.warning("cr_fallback_empty", document_id=document_id)
        return main_data, sig, checksum_problems

    # Re-run validation + confidence on the CR result.
    cr_verrs = validate_arithmetic(cr_data)
    cr_field_confs = compute_field_confidences(
        cr_data,
        cr_data.get("field_confidences", {}) or {},
        cr_verrs,
        unverifiable_prior=threshold,
    )
    cr_sig = significant_fields_confidence(cr_field_confs, threshold)
    cr_checksum = _checksum_issues(cr_data)

    logger.info(
        "cr_fallback_result",
        document_id=document_id,
        cr_sig_score=cr_sig.score,
        cr_low_fields=[f["field"] for f in cr_sig.low_fields],
        cr_checksum_issues=cr_checksum,
    )

    # Only accept CR result if it genuinely improves things.
    # Do not blindly overwrite a good extraction with a bad one.
    cr_better = (
        len(cr_checksum) < len(checksum_problems)
        or (not cr_checksum and len(cr_sig.low_fields) < len(sig.low_fields))
        or (not cr_checksum and not cr_sig.low_fields)
    )
    if not cr_better:
        logger.info("cr_fallback_no_improvement", document_id=document_id)
        return main_data, sig, checksum_problems

    # Persist the improved CR extraction so it becomes the authoritative record.
    try:
        cr_extraction = DocumentExtraction(
            document_id=main_extraction.document_id,
            model_name=f"cr_fallback/{cr_provider}/{cr_model}",
            raw_output=cr_data,
            structured_data=cr_data,
            overall_confidence=cr_sig.score,
            processing_time_ms=0,
        )
        db.add(cr_extraction)
        db.flush()
        logger.info("cr_fallback_extraction_saved", document_id=document_id)
    except Exception as exc:
        logger.warning("cr_fallback_save_failed", document_id=document_id, error=str(exc))

    return cr_data, cr_sig, cr_checksum


def _match_auto_approval_rule_sync(
    db: Session,
    doc: Document,
    extracted: dict,
) -> dict | None:
    """Evaluate active AutoApprovalRule rows against extracted document data.

    Returns ``{"rule_id": ..., "rule_name": ...}`` if a rule matches (and
    increments its ``apply_count`` / ``last_applied_at``), else ``None``.
    """
    from app.db.models import AutoApprovalRule, Party, SupplierProfile

    rules = (
        db.execute(
            select(AutoApprovalRule)
            .where(AutoApprovalRule.is_active == True)  # noqa: E712
            .order_by(AutoApprovalRule.created_at.asc())
        )
        .scalars()
        .all()
    )
    if not rules:
        return None

    doc_type = doc.doc_type.value if doc.doc_type else "other"
    total_amount = extracted.get("total_amount")
    try:
        total_amount = float(total_amount) if total_amount is not None else None
    except (TypeError, ValueError):
        total_amount = None
    currency = extracted.get("currency") or "RUB"

    # Resolve supplier Party by INN or name if present.
    supplier_data = extracted.get("supplier") or {}
    supplier_party: Party | None = None
    if supplier_data.get("inn"):
        supplier_party = db.execute(
            select(Party).where(Party.inn == str(supplier_data["inn"]).strip()).limit(1)
        ).scalar_one_or_none()
    if not supplier_party and supplier_data.get("name"):
        supplier_party = db.execute(
            select(Party).where(Party.name == str(supplier_data["name"]).strip()).limit(1)
        ).scalar_one_or_none()

    supplier_id_str = str(supplier_party.id) if supplier_party else None
    supplier_profile: SupplierProfile | None = None
    if supplier_party:
        supplier_profile = db.execute(
            select(SupplierProfile).where(SupplierProfile.party_id == supplier_party.id)
        ).scalar_one_or_none()

    for rule in rules:
        if rule.doc_type and rule.doc_type != doc_type:
            continue
        if rule.supplier_id and supplier_id_str != str(rule.supplier_id):
            continue
        if rule.max_amount is not None:
            if total_amount is None or total_amount > rule.max_amount:
                continue
        if rule.currency and currency.upper() != rule.currency.upper():
            continue
        if rule.min_trust_score is not None:
            if not supplier_profile or (supplier_profile.trust_score or 0.0) < rule.min_trust_score:
                continue

        rule.apply_count = (rule.apply_count or 0) + 1
        rule.last_applied_at = datetime.now(UTC)
        return {"rule_id": str(rule.id), "rule_name": rule.name}

    return None


@celery_app.task(name="app.tasks.extraction.auto_verify_document", bind=True, max_retries=1)
def auto_verify_document(self, document_id: str) -> dict:
    """Auto-verification: re-extract with verify models and compare.

    If all key fields agree across models → auto-approve.
    Otherwise leave as needs_review.
    """
    logger.info("auto_verify_start", document_id=document_id)

    # Модель перепроверки берётся из маршрутизации задач, а не из ai_config:
    # это второе хранилище тех же настроек, куда значение попадает лишь при
    # сохранении из GUI. Пустое назначение по-прежнему означает «сверку не
    # делать» — здесь это осознанный режим, а не сбой конфигурации.
    from app.ai.model_resolver import get_verify_model
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for
    from app.api.ai_settings import get_ai_config

    # Порог автоодобрения — настройка поведения, а не модели; он остаётся в
    # ai_config, который для таких вещей и предназначен.
    cfg = get_ai_config()

    _verify_cfg = (
        get_verify_model() if get_routing_for(AITask.STRUCTURED_EXTRACTION).primary else None
    )
    verify_model_1 = _verify_cfg.model if _verify_cfg else ""

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "not_found"}

        # Get main extraction
        main_extraction = db.execute(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == doc.id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        if not main_extraction:
            return {"error": "no_extraction"}

        main_data = main_extraction.structured_data or {}
        text = _get_document_text(doc)

        if not text:
            return {"error": "no_text"}

        # Apply Cyrillic look-alike sanitization to the stored extraction in-place.
        # This fixes OCR errors like В→6 in ИНН without requiring a full re-extraction.
        _sanitize_party_inn(main_data.get("supplier"))
        _sanitize_party_inn(main_data.get("buyer"))

        # ── Significant-field confidence gate (user-tunable threshold) ───────
        # Auto-approve only when EVERY significant field (sums, line items,
        # payment requisites) meets the threshold AND all control-digit checksums
        # pass. Insignificant fields (address/phone/notes/free-text name) are
        # excluded so they never hold up an otherwise-correct invoice. Any
        # significant field below the threshold is surfaced for human review.
        from app.ai.confidence import (
            compute_field_confidences,
            significant_fields_confidence,
            validate_arithmetic,
        )

        threshold = float(cfg.get("auto_approve_confidence_threshold", 0.95) or 0.95)
        threshold = min(max(threshold, 0.5), 0.99)
        ignored_fields = list(cfg.get("auto_approve_ignored_fields") or [])
        type_map = cfg.get("auto_approve_doc_types") or {}
        if type_map.get("invoice", True) is False:
            doc.metadata_ = {
                **(doc.metadata_ or {}),
                "auto_verify_reason": "auto_approve_disabled_for_type",
                "auto_approve_threshold": threshold,
            }
            db.commit()
            return {
                "document_id": document_id,
                "auto_approved": False,
                "reject_reason": "auto_approve_disabled_for_type",
            }

        verrs = validate_arithmetic(main_data)
        # Pass the current threshold as the unverifiable prior so that when the
        # operator raises the threshold, unverifiable fields (product names,
        # supplier names) are also required to meet the new bar.
        field_confs = compute_field_confidences(
            main_data,
            main_data.get("field_confidences", {}) or {},
            verrs,
            unverifiable_prior=threshold,
        )
        sig = significant_fields_confidence(field_confs, threshold, ignored_fields=ignored_fields)

        present = {fc.field_name for fc in field_confs if fc.value is not None}
        mandatory_missing = [f for f in ("invoice_number", "invoice_date") if f not in present]

        def _hold_for_review(reason: str, **extra) -> dict:
            doc.metadata_ = {
                **(doc.metadata_ or {}),
                "low_confidence_significant": sig.low_fields,
                "auto_verify_reason": reason,
                "significant_confidence": sig.score,
                "auto_approve_threshold": threshold,
            }
            db.commit()
            # Vectorize held documents too so they are immediately searchable in Qdrant
            try:
                from app.tasks.embedding import embed_document

                embed_document.delay(document_id)
            except Exception as _emb_exc:
                logger.warning(
                    "hold_for_review_embed_failed", document_id=document_id, error=str(_emb_exc)
                )
            logger.info(
                "auto_verify_hold_for_review",
                document_id=document_id,
                reason=reason,
                significant_confidence=sig.score,
                low_fields=[f["field"] for f in sig.low_fields],
            )
            return {
                "document_id": document_id,
                "significant_confidence": sig.score,
                "threshold": threshold,
                "auto_approved": False,
                "reject_reason": reason,
                "low_confidence_significant": sig.low_fields,
                **extra,
            }

        if mandatory_missing:
            return _hold_for_review("mandatory_fields_missing", mandatory_missing=mandatory_missing)

        # ── Checksum safety gate (hard stop) ─────────────────────────────────
        # Never auto-approve when an ИНН / bank account fails its control digit.
        checksum_problems = _checksum_issues(main_data)
        if checksum_problems:
            doc.metadata_ = {**(doc.metadata_ or {}), "checksum_issues": checksum_problems}
            # Try CR fallback before sending to review
            main_data, sig, checksum_problems = _cr_fallback(
                main_data,
                text,
                sig,
                checksum_problems,
                cfg,
                threshold,
                document_id,
                main_extraction,
                field_confs,
                db,
            )
            if checksum_problems or sig.low_fields:
                return _hold_for_review(
                    "checksum_validation_failed", checksum_issues=checksum_problems
                )

        # ── Confidence gate ──────────────────────────────────────────────────
        matched_rule: dict | None = None
        if sig.low_fields:
            # Try CR fallback before sending to review
            main_data, sig, checksum_problems = _cr_fallback(
                main_data,
                text,
                sig,
                [],
                cfg,
                threshold,
                document_id,
                main_extraction,
                field_confs,
                db,
            )
            if sig.low_fields:
                # Check if an explicit AutoApprovalRule allows this supplier/amount
                # (only when there are no checksum/arithmetic errors).
                arith_errors = [
                    e for e in validate_arithmetic(main_data) if e.get("severity") == "error"
                ]
                if not checksum_problems and not arith_errors:
                    matched_rule = _match_auto_approval_rule_sync(db, doc, main_data)
                if not matched_rule:
                    return _hold_for_review("significant_fields_low_confidence")
        else:
            # Also record rule match when invoice already passes confidence gate
            matched_rule = _match_auto_approval_rule_sync(db, doc, main_data)

        # ── Optional consensus layer ─────────────────────────────────────────
        # When a *distinct* verify model is configured, re-extract and require
        # key fields to agree at >= threshold. If verify_model_1 is identical to
        # the primary extraction model, re-running the exact same model on the
        # exact same text adds ~45% latency with no independent verification
        # (deterministic arithmetic + checksum + confidence gates already passed).
        consensus = 1.0
        models_used: list[str] = []
        verify_model_1_provider = _verify_cfg.provider if _verify_cfg else "ollama"
        _main_model_str = (main_extraction.model_name or "").lower()
        _same_as_primary = bool(
            verify_model_1
            and (
                _main_model_str.startswith(f"{verify_model_1_provider}/{verify_model_1}".lower())
                or _main_model_str.split("@", 1)[0].endswith(f"/{verify_model_1}".lower())
            )
        )
        if _same_as_primary:
            logger.info(
                "auto_verify_skip_same_model",
                document_id=document_id,
                model=verify_model_1,
            )
        if verify_model_1 and verify_model_1.strip() and not matched_rule and not _same_as_primary:
            logger.info("auto_verify_extracting", model=verify_model_1, document_id=document_id)
            from app.ai.router import ai_router
            from app.tasks.gpu_lock import gpu_single_flight

            try:
                with gpu_single_flight(f"verify:{document_id}"):
                    extracted = _run_async(
                        ai_router.extract_invoice_with_model(
                            text, verify_model_1, verify_model_1_provider
                        )
                    )
            except Exception as _ve:
                logger.warning("auto_verify_model_failed", model=verify_model_1, error=str(_ve))
                extracted = {}
            if extracted:
                # Apply the same deterministic sanitization to the verify pass
                # before comparing, so derived subtotal/sanitized INN don't cause
                # false disagreements on VAT-included invoices.
                _recover_mandatory_fields_from_text(extracted, text)
                _sanitize_extracted_amounts(extracted)
                _sanitize_bank_requisites(extracted)
                _sanitize_party_inn(extracted.get("supplier"))
                _sanitize_party_inn(extracted.get("buyer"))
                models_used.append(verify_model_1)
                agree, consensus = _compare_extractions(main_data, [extracted], threshold=threshold)
                if not agree:
                    return _hold_for_review("verify_model_disagreement", consensus=consensus)
            else:
                logger.warning("auto_verify_model_empty", model=verify_model_1)
                return _hold_for_review("verify_model_unavailable", consensus=0.0)

        # ── Approve ──────────────────────────────────────────────────────────
        doc.status = DocumentStatus.approved
        doc.metadata_ = {
            **(doc.metadata_ or {}),
            "low_confidence_significant": [],
            "significant_confidence": sig.score,
            "auto_approve_threshold": threshold,
            "auto_verify_reason": (
                f"rule:{matched_rule['rule_name']}" if matched_rule else "auto_approved"
            ),
            **(
                {
                    "auto_verify_rule_id": matched_rule["rule_id"],
                    "auto_verify_rule_name": matched_rule["rule_name"],
                }
                if matched_rule
                else {}
            ),
        }
        job = _latest_processing_job(db, doc)
        if job:
            job.current_step = "auto_verified"
        db.commit()
        # Trigger post-approval pipeline (Invoice/Party/memory/embeddings)
        process_approved_document.delay(document_id)
        logger.info(
            "auto_verify_approved",
            document_id=document_id,
            significant_confidence=sig.score,
            consensus=consensus,
            models_used=models_used,
        )
        return {
            "document_id": document_id,
            "significant_confidence": sig.score,
            "consensus": consensus,
            "threshold": threshold,
            "auto_approved": True,
            "models_used": models_used,
        }


def _invoice_memory_text(extracted: dict) -> str:
    """Compact text for graph/memory built from already-extracted invoice data
    (parties, ИНН, products, amounts) — avoids an expensive re-OCR."""
    if not extracted:
        return ""
    parts: list[str] = []
    if extracted.get("invoice_number"):
        parts.append(f"Счёт № {extracted['invoice_number']}")
    if extracted.get("invoice_date"):
        parts.append(f"от {extracted['invoice_date']}")
    for role, label in (("supplier", "Поставщик"), ("buyer", "Покупатель")):
        p = extracted.get(role) or {}
        if p.get("name"):
            line = f"{label}: {p['name']}"
            if p.get("inn"):
                line += f", ИНН {p['inn']}"
            parts.append(line)
    for li in extracted.get("lines") or []:
        desc = (li.get("description") or li.get("sku") or "").strip()
        if desc:
            parts.append(desc)
    if extracted.get("total_amount") is not None:
        parts.append(f"Итого: {extracted['total_amount']} {extracted.get('currency', 'RUB')}")
    return ". ".join(parts)


def _apply_corrected_fields(extracted: dict, corrected_fields: list[ExtractionField]) -> dict:
    """Overlay human-corrected ExtractionField values onto extracted structured_data."""
    import copy

    if not corrected_fields:
        return extracted
    data = copy.deepcopy(extracted or {})
    numeric_top = {"subtotal", "tax_amount", "total_amount"}
    numeric_line = {
        "quantity",
        "unit_price",
        "amount",
        "pre_discount_amount",
        "tax_amount",
        "weight",
    }

    def _to_float(raw: str) -> float | str:
        try:
            return float(str(raw).replace(" ", "").replace("\u00a0", "").replace(",", "."))
        except (TypeError, ValueError):
            return raw

    for ef in corrected_fields:
        val = ef.corrected_value
        if val is None:
            continue
        name = ef.field_name or ""
        if name in numeric_top:
            data[name] = _to_float(val)
        elif name.startswith(("supplier.", "buyer.")):
            prefix, key = name.split(".", 1)
            party = data.get(prefix)
            if not isinstance(party, dict):
                party = {}
                data[prefix] = party
            party[key] = val
        elif name.startswith("line_") and "." in name:
            line_tag, key = name.split(".", 1)
            try:
                line_num = int(line_tag.removeprefix("line_"))
            except ValueError:
                continue
            lines = data.get("lines")
            if isinstance(lines, list):
                target = next(
                    (
                        li
                        for li in lines
                        if isinstance(li, dict) and li.get("line_number") == line_num
                    ),
                    lines[line_num - 1] if 1 <= line_num <= len(lines) else None,
                )
                if isinstance(target, dict):
                    target[key] = _to_float(val) if key in numeric_line else val
        else:
            data[name] = val
    return data


@celery_app.task(name="app.tasks.extraction.process_approved_document", bind=True, max_retries=1)
def process_approved_document(self, document_id: str) -> dict:
    """Post-approval pipeline: create Invoice/Lines/Party, build memory graph, queue embeddings.

    Called after document status is set to 'approved' — either by manual approval or auto-verify.
    Only verified data gets written to Invoice/Party tables and the knowledge graph.
    """
    logger.info("post_approve_start", document_id=document_id)
    import time

    from sqlalchemy import delete as _sa_delete
    from sqlalchemy import update as _sa_update

    _t0 = time.monotonic()

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "not_found"}

        extraction = db.execute(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == doc.id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        extracted = extraction.structured_data if extraction else {}
        if extraction:
            corrected_rows = (
                db.execute(
                    select(ExtractionField).where(
                        ExtractionField.extraction_id == extraction.id,
                        ExtractionField.human_corrected == True,  # noqa: E712
                        ExtractionField.corrected_value.isnot(None),
                    )
                )
                .scalars()
                .all()
            )
            if corrected_rows:
                extracted = _apply_corrected_fields(extracted, corrected_rows)

        is_invoice_extraction = bool(extraction and doc.doc_type == DocumentType.invoice)

        # Reopen the existing processing job so steps stay on the same job
        job = _latest_processing_job(db, doc)
        first_step = "sql_records" if is_invoice_extraction else "memory_graph"
        if job:
            job.status = "running"
            job.current_step = first_step
        else:
            job = DocumentProcessingJob(
                document_id=doc.id,
                status="running",
                pipeline_steps=_default_pipeline_steps(),
                current_step=first_step,
                started_at=datetime.now(UTC),
            )
            db.add(job)
            db.flush()

        if not is_invoice_extraction:
            logger.info(
                "post_approve_non_invoice_skip_sql",
                document_id=document_id,
                doc_type=str(doc.doc_type),
            )
            _set_job_step(job, "sql_records", "skipped")

        invoice: Invoice | None = None
        if is_invoice_extraction:
            # ── Step: sql_records ────────────────────────────────────────────────
            _set_job_step(job, "sql_records", "running")

            supplier_data = extracted.get("supplier", {}) or {}
            buyer_data = extracted.get("buyer", {}) or {}
            supplier_party_id = _upsert_party(db, supplier_data, role="supplier")
            buyer_party_id = _upsert_party(db, buyer_data, role="buyer")

            # Remove existing invoice if re-approved (e.g. re-uploaded / re-processed)
            existing = db.execute(
                select(Invoice).where(Invoice.document_id == doc.id)
            ).scalar_one_or_none()
            if existing:
                # Detach any warehouse-receipt lines that reference this invoice's
                # lines BEFORE deleting them. Re-approval must be idempotent: it must
                # not violate the warehouse_receipt_lines FK, and must not destroy a
                # receipt the warehouse flow already created. The receipt keeps its
                # quantities; only the now-stale invoice-line link is cleared.
                line_ids = (
                    db.execute(select(InvoiceLine.id).where(InvoiceLine.invoice_id == existing.id))
                    .scalars()
                    .all()
                )
                if line_ids:
                    db.execute(
                        _sa_update(WarehouseReceiptLine)
                        .where(WarehouseReceiptLine.invoice_line_id.in_(line_ids))
                        .values(invoice_line_id=None)
                    )
                # Detach receipts that point at the invoice itself (warehouse_receipts
                # .invoice_id FK) before deleting it — same idempotency guarantee.
                db.execute(
                    _sa_update(WarehouseReceipt)
                    .where(WarehouseReceipt.invoice_id == existing.id)
                    .values(invoice_id=None)
                )
                # Detach price-history entries (nullable FK) and drop derived payment
                # schedules (non-nullable FK) so the invoice row can be replaced.
                from app.db.models import PaymentSchedule, PriceHistoryEntry

                db.execute(
                    _sa_update(PriceHistoryEntry)
                    .where(PriceHistoryEntry.invoice_id == existing.id)
                    .values(invoice_id=None)
                )
                db.execute(
                    _sa_delete(PaymentSchedule).where(PaymentSchedule.invoice_id == existing.id)
                )
                db.execute(_sa_delete(InvoiceLine).where(InvoiceLine.invoice_id == existing.id))
                db.delete(existing)
                db.flush()

            invoice_meta = {
                k: v
                for k, v in {
                    "supplier_inn": supplier_data.get("inn"),
                    "supplier_bik": supplier_data.get("bank_bik"),
                    "supplier_bank_account": supplier_data.get("bank_account"),
                }.items()
                if v
            }
            invoice = Invoice(
                document_id=doc.id,
                invoice_number=extracted.get("invoice_number"),
                invoice_date=_parse_date(extracted.get("invoice_date")),
                due_date=_parse_date(extracted.get("due_date")),
                validity_date=_parse_date(extracted.get("validity_date")),
                currency=extracted.get("currency", "RUB"),
                subtotal=extracted.get("subtotal"),
                tax_amount=extracted.get("tax_amount"),
                total_amount=extracted.get("total_amount"),
                payment_id=extracted.get("payment_id"),
                special_marks=extracted.get("special_marks"),
                supplier_id=supplier_party_id,
                buyer_id=buyer_party_id,
                status=InvoiceStatus.approved,
                overall_confidence=extraction.overall_confidence,
                metadata_=invoice_meta or None,
            )
            db.add(invoice)
            db.flush()

            # Optional best-effort linking to existing CanonicalItem catalog:
            # invoices are never blocked or flagged when items are absent from
            # the catalog, but existing catalog items get linked automatically.
            canonical_candidates: list[tuple[str, str, list | None]] = []
            try:
                from app.db.models import CanonicalItem
                from app.domain.canonical_matching import best_match as _match_canonical

                rows = db.execute(
                    select(CanonicalItem.id, CanonicalItem.name, CanonicalItem.aliases)
                ).all()
                canonical_candidates = [(str(r.id), r.name, r.aliases) for r in rows if r.name]
            except Exception as _ce:
                logger.warning("canonical_candidates_load_failed", error=str(_ce))

            for line_data in extracted.get("lines", []):
                desc = line_data.get("description")
                matched_canonical_id = None
                if canonical_candidates and desc:
                    m = _match_canonical(str(desc), canonical_candidates)
                    if m.decision == "auto" and m.canonical_item_id:
                        matched_canonical_id = uuid.UUID(m.canonical_item_id)
                db.add(
                    InvoiceLine(
                        invoice_id=invoice.id,
                        line_number=line_data.get("line_number", 0),
                        sku=line_data.get("sku"),
                        description=desc,
                        quantity=line_data.get("quantity"),
                        unit=line_data.get("unit"),
                        unit_price=line_data.get("unit_price"),
                        amount=line_data.get("amount"),
                        pre_discount_amount=line_data.get("pre_discount_amount"),
                        tax_rate=line_data.get("tax_rate"),
                        tax_amount=line_data.get("tax_amount"),
                        weight=line_data.get("weight"),
                        canonical_item_id=matched_canonical_id,
                    )
                )

            _set_job_step(job, "sql_records", "done")

            # ── Auto-create pending warehouse receipt ────────────────────────────
            try:
                invoice_lines = (
                    db.execute(select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id))
                    .scalars()
                    .all()
                )
                if invoice_lines:
                    if db.get_bind().dialect.name == "postgresql":
                        from sqlalchemy import text as _text

                        next_val = db.execute(_text("SELECT nextval('receipt_seq')")).scalar()
                    else:
                        # SQLite (tests) has no sequences — count-based fallback.
                        next_val = (
                            db.execute(select(func.count()).select_from(WarehouseReceipt)).scalar()
                            or 0
                        ) + 1
                    receipt_number = f"ПО-{next_val:04d}"
                    pending_receipt = WarehouseReceipt(
                        invoice_id=invoice.id,
                        document_id=doc.id,
                        supplier_id=invoice.supplier_id,
                        status="pending",
                        receipt_number=receipt_number,
                        received_by="auto",
                    )
                    db.add(pending_receipt)
                    db.flush()
                    for il in invoice_lines:
                        db.add(
                            WarehouseReceiptLine(
                                receipt_id=pending_receipt.id,
                                description=il.description or "",
                                quantity_expected=il.quantity or 0,
                                quantity_received=il.quantity or 0,
                                unit=il.unit or "шт",
                                invoice_line_id=il.id,
                            )
                        )
                    logger.info(
                        "auto_pending_receipt_created",
                        document_id=document_id,
                        receipt_number=receipt_number,
                        lines=len(invoice_lines),
                    )
            except Exception as e:
                logger.warning("auto_pending_receipt_failed", document_id=document_id, error=str(e))

            # ── SupplierProfile update ───────────────────────────────────────────
            if supplier_party_id:
                from app.db.models import SupplierProfile

                profile = db.execute(
                    select(SupplierProfile).where(SupplierProfile.party_id == supplier_party_id)
                ).scalar_one_or_none()
                if not profile:
                    profile = SupplierProfile(
                        party_id=supplier_party_id, total_invoices=0, total_amount=0.0
                    )
                    db.add(profile)
                db.flush()
                # Recount from invoices instead of += 1: approval and this
                # processing both incremented, and reprocessing added more.
                from app.domain.supplier_stats import recompute_supplier_profile_sync

                recompute_supplier_profile_sync(db, supplier_party_id)

        # memory_graph and embedding run for all approved docs (even without extraction)

        # ── Step: memory_graph ───────────────────────────────────────────────
        # Build the graph from already-extracted data + parsed/cached text (never
        # re-invoking VLM OCR here). For non-invoice documents (contracts, letters,
        # acts, waybills, commercial_offers), include both extracted fields and
        # the full document text so chunking & RAG cover their entire content.
        text_parts: list[str] = []
        inv_text = _invoice_memory_text(extracted)
        if inv_text:
            text_parts.append(inv_text)
        elif isinstance(extracted, dict) and isinstance(extracted.get("fields"), list):
            for f in extracted["fields"]:
                if isinstance(f, dict) and f.get("name") and f.get("value"):
                    text_parts.append(f"{f['name']}: {f['value']}")

        if not inv_text:
            # Load text layer or cached .ocr.txt without invoking VLM OCR
            try:
                cached_text = ""
                if getattr(doc, "storage_path", None):
                    try:
                        from app.storage import download_file

                        raw_cache = download_file(f"{doc.storage_path}.ocr.txt")
                        if raw_cache:
                            cached_text = raw_cache.decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                if not cached_text:
                    raw_bytes = _download_document(doc)
                    if raw_bytes:
                        from app.ai.parsers import parse_document

                        parsed = parse_document(raw_bytes, doc.file_name, doc.mime_type)
                        if parsed.text and parsed.text.strip():
                            cached_text = parsed.text.strip()
                if cached_text:
                    text_parts.append(cached_text)
            except Exception as _txt_exc:
                logger.warning(
                    "post_approve_text_load_failed", document_id=document_id, error=str(_txt_exc)
                )

        text = "\n\n".join(text_parts).strip() or (doc.file_name or "")
        # Contextual Retrieval: pass extracted invoice fields so every chunk
        # (not just the header) is embedded with supplier/number/date context.
        context_meta: dict | None = None
        if invoice is not None:
            try:
                context_meta = {
                    "invoice_number": invoice.invoice_number,
                    "invoice_date": (
                        invoice.invoice_date.strftime("%Y-%m-%d") if invoice.invoice_date else None
                    ),
                    "total": invoice.total_amount,
                    "supplier_name": (
                        invoice.supplier.name if getattr(invoice, "supplier", None) else None
                    ),
                }
            except Exception:
                context_meta = None
        try:
            from app.domain.memory_builder import build_document_memory_sync

            _set_job_step(job, "memory_graph", "running")
            memory_result = build_document_memory_sync(
                db, doc, text=text, context_meta=context_meta, rebuild=True
            )
            _set_job_step(job, "memory_graph", "done")
            logger.info(
                "post_approve_memory_built",
                document_id=document_id,
                chunks=memory_result.chunks_created,
                mentions=memory_result.mentions_created,
                edges=memory_result.edges_created,
            )
        except Exception as e:
            _set_job_step(job, "memory_graph", "failed", error=str(e))
            logger.warning("post_approve_memory_failed", document_id=document_id, error=str(e))

        if invoice is not None:
            try:
                from app.domain.memory_builder import build_supplier_invoice_memory_sync

                build_supplier_invoice_memory_sync(db, invoice)
            except Exception as e:
                logger.warning(
                    "post_approve_business_memory_failed", document_id=document_id, error=str(e)
                )

        # ── Step: embedding ──────────────────────────────────────────────────
        if _step_status(job, "embedding") != "done":
            _set_job_step(job, "embedding", "queued")

        _finish_job(job, "done")
        db.commit()

        # Dispatch embedding and anomaly tasks after commit
        from app.tasks.embedding import embed_document

        embed_document.delay(document_id)
        if invoice is not None:
            # Ф6.2 — supplier resolution as a fallback for what the document
            # itself could not tell us. _upsert_party above works from the
            # extracted name/INN; when a scan carries neither (or OCR mangled
            # them) the invoice was simply left without a supplier. This task
            # has a full matching ladder — including, since Ф6.2, the address
            # the letter came from — and was written but called from nowhere.
            if invoice.supplier_id is None:
                # Chained, not parallel: _detect_new_supplier reads
                # invoice.supplier_id, so running the anomaly check alongside
                # the matcher would inspect an invoice that has no supplier yet
                # and quietly find nothing. auto_supplier_task dispatches the
                # anomaly check itself once the supplier is known.
                auto_supplier_task.delay(document_id)
            else:
                check_invoice_anomalies.delay(str(invoice.id))
            # Ф6.5 — scenarios declaring `trigger: {type: event, event:
            # invoice.approved}` (warehouse_receipt) were never reachable:
            # nothing dispatched domain events to the scenario runner.
            try:
                from app.tasks.scenario_cron import dispatch_event

                dispatch_event(
                    "invoice.approved", {"invoice_id": str(invoice.id), "document_id": document_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("scenario_event_dispatch_failed", error=str(exc))

        logger.info(
            "post_approve_done",
            document_id=document_id,
            invoice_id=str(invoice.id) if invoice is not None else None,
            supplier_party_id=str(invoice.supplier_id)
            if invoice is not None and invoice.supplier_id
            else None,
            lines=len(extracted.get("lines", [])),
        )

        try:
            from app.core.metrics import extraction_duration_seconds

            extraction_duration_seconds.observe(time.monotonic() - _t0)
        except Exception as exc:
            # Раньше здесь стоял голый pass, и NameError (_t0 жил в другой
            # функции) молча съедал метрику целиком — она не писалась никогда.
            logger.warning("post_approve_metric_failed", error=str(exc))
        return {
            "document_id": document_id,
            "invoice_id": str(invoice.id) if invoice is not None else None,
            "lines": len(extracted.get("lines", [])),
        }


def _normalize_company_name(name: str) -> str:
    """Strip common Russian legal form prefixes for fuzzy comparison."""
    from app.domain.party_names import company_core_name

    return company_core_name(name)


def _llm_match_supplier_name(new_name: str, existing_parties: list) -> "uuid.UUID | None":
    """LLM-based supplier name deduplication. INN match should be tried first."""
    import json as _json
    import re as _re

    if not new_name or not existing_parties:
        return None

    # Fast path: normalized string match
    norm_new = _normalize_company_name(new_name)
    for p in existing_parties:
        if _normalize_company_name(p.name) == norm_new:
            logger.info("supplier_norm_matched", new=new_name, existing=p.name)
            return p.id

    # LLM path — route through AIRouter (classification, local-only).
    names_list = "\n".join(f"{i + 1}. {p.name}" for i, p in enumerate(existing_parties[:30]))
    prompt = (
        f"Task: decide if the new company is the same legal entity as any in the list.\n"
        f'New company: "{new_name}"\n'
        f"Existing companies:\n{names_list}\n\n"
        f"Rules: ООО = Общество с ограниченной ответственностью, "
        f"АО = Акционерное общество, ЗАО = Закрытое АО, ИП = Индивидуальный предприниматель.\n"
        f'Answer JSON only: {{"match": true/false, "index": <1-based int or null>}}'
    )
    try:
        from app.ai.router import ai_router
        from app.ai.schemas import AIRequest, AITask, ChatMessage

        response = _run_async(
            ai_router.run(
                AIRequest(
                    task=AITask.CLASSIFICATION,
                    messages=[ChatMessage(role="user", content=prompt)],
                    confidential=True,
                )
            )
        )
        content = response.text or ""
        m = _re.search(r"\{.*?\}", content, _re.DOTALL)
        if m:
            result = _json.loads(m.group())
            if result.get("match") and result.get("index"):
                idx = int(result["index"]) - 1
                if 0 <= idx < len(existing_parties):
                    matched = existing_parties[idx]
                    logger.info("llm_supplier_matched", new=new_name, matched=matched.name)
                    return matched.id
    except Exception as e:
        logger.warning("llm_supplier_match_failed", error=str(e))
    return None


def _document_sender_address(db: Session, doc) -> str | None:
    """Bare e-mail address the document arrived from, if it came by mail."""
    from email.utils import parseaddr

    from app.db.models import EmailMessage

    if getattr(doc, "source_channel", None) != "email" or not getattr(doc, "source_email_id", None):
        return None
    raw = db.execute(
        select(EmailMessage.from_address).where(EmailMessage.id == doc.source_email_id)
    ).scalar_one_or_none()
    addr = (parseaddr(raw or "")[1] or "").strip().lower()
    return addr or None


@celery_app.task(name="app.tasks.extraction.auto_supplier_task", bind=True, max_retries=1)
def auto_supplier_task(self, document_id: str) -> dict:
    """After document approval: match or create supplier Party.

    SupplierProfile stats (total_invoices, total_amount) are updated exclusively
    by process_approved_document to avoid double-counting.
    """
    logger.info("auto_supplier_start", document_id=document_id)

    from app.db.models import DocumentLink, Invoice, Party, PartyRole

    with _get_sync_session() as db:
        doc = db.get(Document, uuid.UUID(document_id))
        if not doc:
            return {"error": "not_found"}

        # Find linked invoice
        invoice = db.execute(
            select(Invoice).where(Invoice.document_id == doc.id)
        ).scalar_one_or_none()

        if not invoice:
            link = db.execute(
                select(DocumentLink).where(
                    DocumentLink.document_id == doc.id,
                    DocumentLink.linked_entity_type == "invoice",
                )
            ).scalar_one_or_none()
            if link:
                invoice = db.get(Invoice, link.linked_entity_id)

        if not invoice:
            return {"error": "no_invoice"}

        # Get extraction structured_data for full supplier info
        extraction = db.execute(
            select(DocumentExtraction)
            .where(DocumentExtraction.document_id == doc.id)
            .order_by(DocumentExtraction.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        supplier_data: dict = {}
        if extraction and extraction.structured_data:
            supplier_data = extraction.structured_data.get("supplier") or {}

        supplier_name = supplier_data.get("name")
        supplier_inn = supplier_data.get("inn")

        party_id = invoice.supplier_id
        matched_by: str | None = "already_linked" if party_id else None

        if not party_id:
            # 0. Ф6.2 — who sent the letter this document came in.
            #
            # The whole ladder below reads the DOCUMENT; for an emailed invoice
            # the envelope is often the stronger signal (a scan with no INN, an
            # OCR-mangled name), and it was not consulted at all. Exact address
            # first, then the sender's domain, because a supplier writes from
            # many mailboxes on one domain.
            sender = _document_sender_address(db, doc)
            if sender:
                existing = (
                    db.execute(
                        select(Party)
                        .where(Party.contact_email.ilike(sender))
                        .order_by(Party.created_at.asc())
                    )
                    .scalars()
                    .first()
                )
                if existing:
                    party_id, matched_by = existing.id, "email_sender_exact"
                else:
                    domain = sender.split("@")[-1]
                    if domain:
                        by_domain = (
                            db.execute(
                                select(Party)
                                .where(
                                    Party.contact_email.ilike(f"%@{domain}"),
                                    Party.role.in_(["supplier", "both"]),
                                )
                                .order_by(Party.created_at.asc())
                            )
                            .scalars()
                            .all()
                        )
                        # Only when the domain identifies ONE supplier: a shared
                        # domain (mail.ru, gmail.com) must never bind an invoice
                        # to whoever happens to be first.
                        if len(by_domain) == 1:
                            party_id, matched_by = by_domain[0].id, "email_sender_domain"

            # 1. INN exact match
            if supplier_inn:
                existing = db.execute(
                    select(Party).where(Party.inn == supplier_inn)
                ).scalar_one_or_none()
                if existing:
                    party_id, matched_by = existing.id, "inn"

            # 2. Email match + similar name
            supplier_email = supplier_data.get("email")
            if not party_id and supplier_email and supplier_name:
                existing = db.execute(
                    select(Party).where(Party.contact_email.ilike(supplier_email))
                ).scalar_one_or_none()
                if existing and (
                    supplier_name.lower() in existing.name.lower()
                    or existing.name.lower() in supplier_name.lower()
                ):
                    party_id, matched_by = existing.id, "document_email"

            # 3. Phone match + similar name
            supplier_phone = supplier_data.get("phone")
            if not party_id and supplier_phone and supplier_name:
                import re as _re

                def _norm(p: str) -> str:
                    d = _re.sub(r"\D", "", p)
                    return ("7" + d[1:]) if len(d) == 11 and d.startswith("8") else d

                norm_phone = _norm(supplier_phone)
                candidates_phone = (
                    db.execute(select(Party).where(Party.contact_phone.isnot(None))).scalars().all()
                )
                for cp in candidates_phone:
                    if cp.contact_phone and _norm(cp.contact_phone) == norm_phone:
                        if (
                            supplier_name.lower() in cp.name.lower()
                            or cp.name.lower() in supplier_name.lower()
                        ):
                            party_id, matched_by = cp.id, "phone"
                            break

            # 4. LLM name match
            if not party_id and supplier_name:
                candidates = (
                    db.execute(select(Party).where(Party.role.in_(["supplier", "both"])).limit(50))
                    .scalars()
                    .all()
                )
                party_id = _llm_match_supplier_name(supplier_name, list(candidates))
                if party_id:
                    matched_by = "llm_name"

            # 5. Create new Party
            if not party_id and (supplier_name or supplier_inn):
                new_party = Party(
                    name=supplier_name or supplier_inn,
                    inn=supplier_inn,
                    role=PartyRole.supplier,
                    kpp=supplier_data.get("kpp"),
                    address=supplier_data.get("address"),
                    bank_name=supplier_data.get("bank_name"),
                    bank_bik=supplier_data.get("bank_bik"),
                    bank_account=supplier_data.get("bank_account"),
                    corr_account=supplier_data.get("corr_account"),
                    contact_phone=supplier_data.get("phone"),
                    contact_email=supplier_data.get("email"),
                )
                db.add(new_party)
                db.flush()
                party_id = new_party.id
                matched_by = "created"
                logger.info("auto_supplier_created", party_id=str(party_id), name=supplier_name)

            if party_id:
                invoice.supplier_id = party_id
                # Update any party fields that were missing
                party = db.get(Party, party_id)
                if party and supplier_data:

                    def _fill(attr, val):
                        if val and not getattr(party, attr, None):
                            setattr(party, attr, val)

                    _fill("kpp", supplier_data.get("kpp"))
                    _fill("address", supplier_data.get("address"))
                    _fill("bank_name", supplier_data.get("bank_name"))
                    _fill("bank_bik", supplier_data.get("bank_bik"))
                    _fill("bank_account", supplier_data.get("bank_account"))
                    _fill("corr_account", supplier_data.get("corr_account"))
                    _fill("contact_phone", supplier_data.get("phone"))
                    _fill("contact_email", supplier_data.get("email"))

        # SupplierProfile stats are updated exclusively by process_approved_document.
        # auto_supplier_task only handles party matching/creation.
        if party_id:
            # Provenance: autonomy without an explanation does not get accepted.
            # The reviewer must be able to see WHY this supplier was chosen.
            meta = dict(invoice.metadata_ or {}) if hasattr(invoice, "metadata_") else {}
            if hasattr(invoice, "metadata_"):
                meta["supplier_matched_by"] = matched_by
                invoice.metadata_ = meta
                from sqlalchemy.orm.attributes import flag_modified as _fm

                _fm(invoice, "metadata_")
            db.commit()
            logger.info(
                "auto_supplier_done",
                document_id=document_id,
                party_id=str(party_id),
                matched_by=matched_by,
            )
            check_invoice_anomalies.delay(str(invoice.id))
            return {"party_id": str(party_id), "matched_by": matched_by}

        logger.warning("auto_supplier_no_data", document_id=document_id)
        # Still worth checking: an invoice nobody could attribute is itself
        # something a human should look at.
        check_invoice_anomalies.delay(str(invoice.id))
        return {"error": "no_supplier_data"}


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        from datetime import date

        d = date.fromisoformat(value)
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    except (ValueError, TypeError):
        return None


# Russian month names → month number (used in date parsing below).
_RU_MONTHS = {
    "января": "01",
    "февраля": "02",
    "марта": "03",
    "апреля": "04",
    "мая": "05",
    "июня": "06",
    "июля": "07",
    "августа": "08",
    "сентября": "09",
    "октября": "10",
    "ноября": "11",
    "декабря": "12",
}


def _recover_mandatory_fields_from_text(text: str, extracted: dict) -> None:
    """Recover invoice_number and invoice_date from document text when LLM missed them.

    Searches for standard Russian invoice title patterns like:
      "Счёт на оплату № KA-15203 от 4 октября 2024 г."
      "Счёт-фактура № 1019 от 19.11.2024"
    Only fills fields that are null/absent in *extracted*; never overwrites values
    the LLM already found. Data comes from the document text, not from the filename.
    """
    import re

    if extracted.get("invoice_number") and extracted.get("invoice_date"):
        return  # LLM got both — nothing to do

    # Pattern: "Счёт|Счет" (with or without ё) followed by optional sub-type,
    # then "№ NUMBER от DATE" where DATE is DD.MM.YYYY or "D русский_месяц YYYY"
    # The "Сч. №" abbreviation (bank account) is deliberately excluded — it lacks
    # a date phrase and uses the abbreviated "Сч." prefix.
    _INV_TITLE = re.compile(
        r"Сч[её]т"  # Счёт / Счет
        r"(?:\s*[-–]\s*|\s+)?"  # optional separator
        r"(?:фактура|договор|на\s+оплату)?"  # optional sub-type
        r"\s*[№#]\s*"  # № or #
        r"([A-Za-zА-Яа-я0-9\-/]+)"  # NUMBER
        r"(?:\s+от\s+"  # " от "
        r"(?:"
        r"(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})"  # DD.MM.YYYY
        r"|"
        r"(\d{1,2})\s+([а-яёА-ЯЁ]+)\s+(\d{4})"  # D месяца YYYY
        r"))?",
        re.IGNORECASE,
    )

    for m in _INV_TITLE.finditer(text):
        number = m.group(1)
        iso_date: str | None = None

        if m.group(2):  # DD.MM.YYYY groups
            d, mo, y = m.group(2).zfill(2), m.group(3).zfill(2), m.group(4)
            iso_date = f"{y}-{mo}-{d}"
        elif m.group(5):  # D месяца YYYY groups
            d = m.group(5).zfill(2)
            mon = _RU_MONTHS.get(m.group(6).lower())
            y = m.group(7)
            if mon:
                iso_date = f"{y}-{mon}-{d}"

        if not extracted.get("invoice_number") and number:
            extracted["invoice_number"] = number
            logger.info("recovered_invoice_number_from_text", value=number)

        if not extracted.get("invoice_date") and iso_date:
            extracted["invoice_date"] = iso_date
            logger.info("recovered_invoice_date_from_text", value=iso_date)

        if extracted.get("invoice_number") and extracted.get("invoice_date"):
            break  # found both


def _sanitize_extracted_amounts(extracted: dict) -> None:
    """Fix missing/wrong subtotal after all extraction attempts.

    Russian invoices use two VAT conventions:
    - НДС сверху:    subtotal + tax = total  (subtotal is net)
    - В т.ч. НДС:   tax is embedded in total; subtotal is often absent

    In both cases the correct "Сумма без НДС" is total - tax.
    The model often copies total into subtotal when the field is absent.
    We always derive subtotal = total - tax when:
      (a) subtotal is null/missing, OR
      (b) subtotal equals total and tax > 0 (copy error — both conventions
          produce subtotal < total when tax > 0)
    """
    try:
        subtotal = extracted.get("subtotal")
        tax = extracted.get("tax_amount")
        total = extracted.get("total_amount")
        if tax is None or total is None:
            return
        t, g = float(tax), float(total)
        if t <= 0:
            return  # tax-free invoice — subtotal == total is correct
        derived = round(g - t, 2)
        if subtotal is None:
            extracted["subtotal"] = derived
            logger.info("sanitize_subtotal_derived", subtotal=derived, total=g, tax=t)
        else:
            s = float(subtotal)
            if abs(s - g) < 0.01:
                # subtotal was copied from total — replace with net amount
                extracted["subtotal"] = derived
                logger.info(
                    "sanitize_subtotal_copy_fixed",
                    was=s,
                    derived=derived,
                    total=g,
                    tax=t,
                )
    except (TypeError, ValueError):
        pass


_CYRILLIC_DIGIT_MAP = str.maketrans("ОоЗзВвБбСсАаЕеТтЬьИиРрУу", "003366000000000000000000")
# Common Cyrillic letter ↔ digit OCR confusions in Russian financial documents:
#   О/о → 0 (looks identical in many fonts)
#   З/з → 3 (mirror shape)
#   В/в → 6 (some bold/serif fonts)


def _sanitize_numeric_field(value: str) -> str:
    """Remove spaces/dashes and substitute Cyrillic look-alike characters for digits."""
    cleaned = "".join(c for c in value if not c.isspace() and c != "-")
    return cleaned.translate(_CYRILLIC_DIGIT_MAP)


def _try_sanitize_inn(inn_raw: str) -> str:
    """Return sanitized INN if it passes the checksum, else return original."""
    from app.ai import ru_validators as rv

    sanitized = _sanitize_numeric_field(inn_raw)
    if sanitized != inn_raw and rv.inn_valid(sanitized):
        logger.info("sanitize_inn_cyrillic", original=inn_raw, fixed=sanitized)
        return sanitized
    return inn_raw


def _sanitize_party_inn(party: dict | None) -> None:
    """In-place: replace Cyrillic look-alike characters in ИНН and КПП fields."""
    if not isinstance(party, dict):
        return
    for field in ("inn", "kpp"):
        raw = str(party.get(field) or "").strip()
        if raw:
            fixed = _sanitize_numeric_field(raw)
            if fixed != raw:
                party[field] = fixed
                logger.info("sanitize_party_field_cyrillic", field=field, original=raw, fixed=fixed)


def _sanitize_bank_requisites(extracted: dict) -> None:
    """Correct BIK ↔ account number mix-ups and Cyrillic omoglyphs in supplier requisites.

    BIK: exactly 9 digits, always starts with "04".
    Account / corr-account: exactly 20 digits.
    """
    from app.ai import ru_validators as rv

    # Fix Cyrillic look-alike characters in all party INN/KPP fields first.
    _sanitize_party_inn(extracted.get("supplier"))
    _sanitize_party_inn(extracted.get("buyer"))

    supplier = extracted.get("supplier")
    if not isinstance(supplier, dict):
        return

    bik = str(supplier.get("bank_bik") or "").strip()
    account = str(supplier.get("bank_account") or "").strip()
    bik_digits = "".join(c for c in bik if c.isdigit())
    acc_digits = "".join(c for c in account if c.isdigit())

    if rv.bik_valid(bik):
        return  # already correct, nothing to do

    if len(bik_digits) != 20:
        return  # not an account-number-in-bik-field pattern we can auto-fix

    # bank_bik contains a 20-digit account number
    if len(acc_digits) == 9 and acc_digits.startswith("04"):
        # bank_account holds what looks like a BIK → swap
        supplier["bank_bik"] = account
        supplier["bank_account"] = bik
        logger.info("sanitize_bik_account_swapped", was_bik=bik, was_account=account)
    elif len(acc_digits) == 20:
        # Both fields have 20-digit values — we can't safely swap, clear the invalid BIK
        supplier["bank_bik"] = None
        logger.info("sanitize_bik_cleared_ambiguous", was_bik=bik)
    else:
        # bank_account is empty or unrecognised — move the account number to the right field
        supplier["bank_account"] = bik
        supplier["bank_bik"] = None
        logger.info("sanitize_bik_moved_to_account", was_bik=bik)


def _snap_invalid_buyer_inn(db: Session, extracted: dict, document_id: str) -> None:
    """Correct 1-2 digit OCR typos in ``buyer.inn`` using known verified buyer parties.

    Only triggers when the extracted ``buyer.inn`` fails its control-digit check
    and matches a known ``Party(role=buyer)`` with a valid INN within Hamming
    distance <= 2 (e.g. ``7728314003`` → ``7726314000`` for АО "ПТС").
    """
    buyer = extracted.get("buyer")
    if not isinstance(buyer, dict):
        return
    raw_inn = str(buyer.get("inn") or "").strip()
    digits = "".join(ch for ch in raw_inn if ch.isdigit())
    if not digits:
        return
    from app.ai import ru_validators as rv

    if rv.inn_valid(digits):
        return
    try:
        from app.db.models import Party, PartyRole

        known_buyers = (
            db.execute(
                select(Party).where(
                    Party.role.in_([PartyRole.buyer, PartyRole.both]),
                    Party.inn.isnot(None),
                )
            )
            .scalars()
            .all()
        )
        best_party = None
        best_dist = 99
        for p in known_buyers:
            p_inn = "".join(ch for ch in (p.inn or "") if ch.isdigit())
            if len(p_inn) != len(digits) or not rv.inn_valid(p_inn):
                continue
            dist = sum(1 for a, b in zip(digits, p_inn) if a != b)
            if dist <= 2 and dist < best_dist:
                best_dist = dist
                best_party = p
        if best_party is not None:
            old_inn = buyer["inn"]
            buyer["inn"] = best_party.inn
            logger.info(
                "buyer_inn_corrected_from_known_party",
                document_id=document_id,
                old_inn=old_inn,
                corrected_inn=best_party.inn,
                party_name=best_party.name,
                distance=best_dist,
            )
    except Exception as exc:
        logger.debug("buyer_inn_snap_failed", document_id=document_id, error=str(exc))


@celery_app.task(name="app.tasks.extraction.check_invoice_anomalies", bind=True, max_retries=1)
def check_invoice_anomalies(self, invoice_id: str) -> dict:
    """Run all anomaly detectors on a newly approved invoice (fire-and-forget)."""
    logger.info("anomaly_check_start", invoice_id=invoice_id)
    try:
        result = _run_async(_run_anomaly_check(invoice_id))
        logger.info(
            "anomaly_check_done",
            invoice_id=invoice_id,
            found=result.get("found", 0),
        )
        return result
    except Exception as e:
        logger.warning("anomaly_check_failed", invoice_id=invoice_id, error=str(e))
        return {"error": str(e)}


async def _run_anomaly_check(invoice_id: str) -> dict:
    """Async inner: reuse detector logic from anomalies API."""
    from sqlalchemy.orm import selectinload as _selectinload

    from app.db.models import AnomalyCard, Invoice
    from app.db.session import _get_session_factory

    factory = _get_session_factory()
    async with factory() as db:
        from sqlalchemy import select as _select

        result = await db.execute(
            _select(Invoice)
            .where(Invoice.id == uuid.UUID(invoice_id))
            .options(
                _selectinload(Invoice.lines),
                _selectinload(Invoice.supplier),
            )
        )
        invoice = result.scalar_one_or_none()
        if not invoice:
            return {"error": "invoice_not_found"}

        from app.api.anomalies import (
            _detect_duplicate,
            _detect_new_supplier,
            _detect_price_spike,
            _detect_requisite_change,
        )

        anomalies: list[AnomalyCard] = []
        for detector in (
            _detect_duplicate,
            _detect_new_supplier,
            _detect_requisite_change,
            _detect_price_spike,
        ):
            try:
                card = await detector(db, invoice)
                if card:
                    anomalies.append(card)
            except Exception as exc:
                logger.warning(
                    "anomaly_detector_failed",
                    detector=detector.__name__,
                    error=str(exc),
                )

        for a in anomalies:
            db.add(a)
        if anomalies:
            await db.commit()

        return {"found": len(anomalies), "invoice_id": invoice_id}


@celery_app.task(name="app.tasks.extraction.watchdog_stuck_documents")
def watchdog_stuck_documents() -> dict:
    """Periodic watchdog: detect documents stuck in 'extracting' status.

    A document is 'stuck' when its processing job has been running in the
    'extraction' step for more than STUCK_THRESHOLD_MINUTES with no update.
    Stuck documents are reset to 'needs_review' so they can be handled by a
    human or re-queued manually.
    """
    from datetime import timedelta

    STUCK_THRESHOLD_MINUTES = 60

    with _get_sync_session() as db:
        cutoff = datetime.now(UTC) - timedelta(minutes=STUCK_THRESHOLD_MINUTES)

        # Find documents in 'extracting' status whose processing job is stale.
        stuck_docs = db.execute(
            select(Document, DocumentProcessingJob)
            .join(
                DocumentProcessingJob,
                DocumentProcessingJob.document_id == Document.id,
            )
            .where(
                Document.status.in_([DocumentStatus.classifying, DocumentStatus.extracting]),
                DocumentProcessingJob.status == "running",
                DocumentProcessingJob.current_step.in_(
                    ["classification", "extraction", "auto_verify"]
                ),
                DocumentProcessingJob.updated_at < cutoff,
            )
        ).all()

        if not stuck_docs:
            return {"stuck": 0}

        recovered = []
        for doc, job in stuck_docs:
            doc_id = str(doc.id)
            logger.warning(
                "watchdog_stuck_document",
                document_id=doc_id,
                stuck_since=job.updated_at.isoformat() if job.updated_at else None,
            )
            doc.status = DocumentStatus.needs_review
            doc.metadata_ = {
                **(doc.metadata_ or {}),
                "watchdog_recovered": True,
                "watchdog_reason": "stuck_in_extracting",
                "watchdog_at": datetime.now(UTC).isoformat(),
            }
            job.status = "failed"
            job.current_step = "watchdog_reset"
            job.error = f"Извлечение не завершилось за {STUCK_THRESHOLD_MINUTES} мин — документ переведён на ручную проверку. Можно повторить извлечение вручную."
            recovered.append(doc_id)

        db.commit()
        logger.info("watchdog_recovered_documents", count=len(recovered), document_ids=recovered)
        return {"stuck": len(recovered), "document_ids": recovered}
