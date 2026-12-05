"""Document upload validation and the extraction pipeline.

upload → validate (size, extension, magic bytes) → private storage → DB record → background job →
parse (text/tables, OCR fallback) → classify → extract metrics/signals → parse bank & GST tables →
persist with page-level evidence → chunk + embed for RAG → status update → consolidate statements.
"""
from __future__ import annotations

import logging

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ai_engine.embeddings.providers import EmbeddingError
from ai_engine.extraction.classifier import classify
from ai_engine.extraction.financial_extractor import extract_document
from ai_engine.extraction.parsers import DocumentParseError, detect_kind, parse_document
from ai_engine.extraction.tabular import parse_tables
from ai_engine.ocr.engine import PendingPagesCollector, ProvidedTextEngine, get_ocr_engine
from ai_engine.rag.chunker import chunk_pages
from app.core import storage
from app.core.config import settings
from app.core.database import utcnow
from app.core.errors import ConflictError, ValidationFailed
from app.models import (
    BankTransaction,
    CreditApplication,
    DocumentChunk,
    DocumentExtraction,
    DocumentSignal,
    ExtractedFinancialMetric,
    GSTRecord,
    ProcessingJob,
    Shareholding,
    UploadedDocument,
)
from app.models.document import DOCUMENT_CATEGORIES
from app.services import audit, jobs
from app.services.providers import embedder

log = logging.getLogger("intellicredit.documents")

CONTENT_TYPES = {"pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv",
                 "image": "image/*"}


EXTENSION_MIME = {"pdf": "application/pdf", "docx": CONTENT_TYPES["docx"], "xlsx": CONTENT_TYPES["xlsx"], "csv": "text/csv",
                  "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}


def validate_upload(filename: str, data: bytes) -> str:
    if len(data) > settings.max_upload_bytes:
        raise ValidationFailed(f"File exceeds the {settings.MAX_UPLOAD_MB} MB upload limit.", code="file_too_large")
    try:
        return detect_kind(data, filename)
    except DocumentParseError as exc:
        raise ValidationFailed(exc.message, code=exc.code) from exc


CLIENT_OCR_MAX_PAGES = 40  # browser OCR runs at a few seconds per page; larger scans should be split


def check_category(category: str | None) -> None:
    if category and category not in DOCUMENT_CATEGORIES and category != "auto":
        raise ValidationFailed(f"Unknown document category '{category}'.")


def storage_prefix(application: CreditApplication) -> str:
    return f"org_{application.organization_id}/app_{application.id}"


def upload_document(db: Session, *, application: CreditApplication, filename: str, data: bytes, category: str | None,
                    user_id: int, ip: str | None = None, is_synthetic: bool = False) -> tuple[UploadedDocument, ProcessingJob]:
    """Multipart upload through the API (local/Docker deployments, seeding, small files)."""
    safe_name = storage.sanitize_filename(filename)
    kind = validate_upload(safe_name, data)
    check_category(category)
    _reject_duplicate(db, application, storage.sha256_bytes(data))
    ext = safe_name.rsplit(".", 1)[-1]
    rel = storage.save_bytes(storage_prefix(application), data, ext, EXTENSION_MIME.get(ext.lower()))
    try:
        return register_document(db, application=application, filename=safe_name, data=data, stored_path=rel,
                                 category=category, user_id=user_id, ip=ip, is_synthetic=is_synthetic, kind=kind)
    except Exception:
        storage.delete(rel)  # do not leave orphaned files behind
        raise


def _reject_duplicate(db: Session, application: CreditApplication, digest: str) -> None:
    dup = db.scalar(select(UploadedDocument.id).where(UploadedDocument.application_id == application.id,
                                                      UploadedDocument.sha256 == digest))
    if dup:
        raise ConflictError("This exact file has already been uploaded to this assessment.", code="duplicate_document",
                            details={"document_id": dup})


def register_document(db: Session, *, application: CreditApplication, filename: str, data: bytes, stored_path: str,
                      category: str | None, user_id: int, ip: str | None = None, is_synthetic: bool = False,
                      kind: str | None = None) -> tuple[UploadedDocument, ProcessingJob]:
    """Record a file that is already in private storage and queue its processing job.

    Used directly by the signed-upload flow (the browser uploaded to Supabase Storage); the caller has verified that
    ``stored_path`` was issued for this organisation and application. Idempotent per stored path."""
    safe_name = storage.sanitize_filename(filename)
    kind = kind or validate_upload(safe_name, data)
    check_category(category)
    existing = db.scalar(select(UploadedDocument).where(UploadedDocument.application_id == application.id,
                                                        UploadedDocument.stored_path == stored_path))
    if existing is not None:  # a repeated confirmation of the same upload
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == existing.id)
                        .order_by(ProcessingJob.id.desc()))
        return existing, job
    digest = storage.sha256_bytes(data)
    _reject_duplicate(db, application, digest)
    doc = UploadedDocument(
        organization_id=application.organization_id, application_id=application.id,
        category=category if category and category != "auto" else "other",
        suggested_category=None, original_filename=safe_name, stored_path=stored_path,
        content_type=CONTENT_TYPES.get(kind), file_kind=kind, file_size=len(data), sha256=digest,
        processing_status="queued", is_synthetic=is_synthetic or application.company.is_synthetic,
        uploaded_by_id=user_id, warnings=[], detected_periods=[],
    )
    db.add(doc)
    db.flush()
    job = jobs.create_job(db, job_type="process_document", organization_id=application.organization_id,
                          application_id=application.id, document_id=doc.id, created_by_id=user_id,
                          params={"auto_classify": not category or category == "auto"},
                          idempotency_key=f"document:{doc.id}:upload", stage="extraction")
    if application.status in ("draft", "documents_pending"):
        application.status = "processing"
    audit.record(db, organization_id=application.organization_id, user_id=user_id, action="document.uploaded",
                 summary=f"Uploaded {safe_name} ({kind}, {len(data):,} bytes)", entity_type="document",
                 entity_id=doc.id, application_id=application.id, ip_address=ip,
                 details={"sha256": digest, "category": doc.category})
    return doc, job


def reprocess(db: Session, doc: UploadedDocument, user_id: int, client_ocr: dict | None = None) -> ProcessingJob:
    doc.processing_status = "queued"
    doc.processing_progress = 0
    doc.error_message = None
    params: dict = {"auto_classify": False}
    if client_ocr:
        params["client_ocr"] = client_ocr
    return jobs.create_job(db, job_type="process_document", organization_id=doc.organization_id,
                           application_id=doc.application_id, document_id=doc.id, created_by_id=user_id,
                           params=params, stage="ocr_extraction" if client_ocr else "extraction")


def submit_client_ocr(db: Session, doc: UploadedDocument, pages: list[dict], user_id: int) -> ProcessingJob:
    """Queue re-processing of a scanned document with page texts recognised in the browser."""
    pending = set(doc.ocr_pending_pages or [])
    if doc.processing_status != "awaiting_ocr" or not pending:
        raise ConflictError("This document is not waiting for OCR results.", code="ocr_not_pending")
    provided = {}
    for p in pages:
        n = int(p["page_number"])
        if n not in pending:
            raise ValidationFailed(f"Page {n} was not requested for OCR.")
        provided[str(n)] = [str(p.get("text") or "")[:50_000], max(0.0, min(1.0, float(p.get("confidence") or 0.0)))]
    if not provided:
        raise ValidationFailed("No OCR pages were provided.")
    return reprocess(db, doc, user_id, client_ocr=provided)


def delete_document(db: Session, doc: UploadedDocument) -> None:
    path = doc.stored_path
    db.delete(doc)
    db.flush()
    storage.delete(path)


def _clear_outputs(db: Session, doc_id: int) -> None:
    for model in (DocumentExtraction, DocumentChunk, ExtractedFinancialMetric, DocumentSignal, BankTransaction, GSTRecord):
        db.execute(delete(model).where(model.document_id == doc_id))


def process_document(db: Session, job: ProcessingJob) -> dict:
    doc = db.get(UploadedDocument, job.document_id)
    if doc is None:
        raise jobs.PermanentJobError("Document was deleted before processing.")
    app_ = db.get(CreditApplication, doc.application_id)

    def progress(pct: int, msg: str):
        doc.processing_progress = pct
        job.progress = pct
        job.message = msg
        db.commit()

    doc.processing_status = "processing"
    doc.extraction_status = "pending"
    progress(5, "Reading file")
    _clear_outputs(db, doc.id)  # idempotency: a retry rebuilds everything for this document

    data = storage.read_bytes(doc.stored_path)
    engine = get_ocr_engine(settings.OCR_PROVIDER, settings.OCR_LANG)
    collector = None
    client_ocr = job.params.get("client_ocr")
    if client_ocr:
        engine = ProvidedTextEngine({int(k): (v[0], v[1]) for k, v in client_ocr.items()})
    elif engine is None and settings.CLIENT_OCR_ENABLED:
        engine = collector = PendingPagesCollector()
    try:
        parsed = parse_document(data, doc.file_kind, engine)
    except DocumentParseError as exc:
        if collector is not None and collector.pages:
            return _await_client_ocr(db, doc, job, collector.pages)
        raise jobs.PermanentJobError(exc.message) from exc
    if collector is not None and collector.pages:
        return _await_client_ocr(db, doc, job, collector.pages)
    doc.page_count = parsed.page_count
    doc.is_scanned = parsed.is_scanned
    doc.ocr_used = parsed.ocr_used
    doc.ocr_confidence = parsed.ocr_confidence
    progress(35, "Text recovered" + (" with OCR" if parsed.ocr_used else ""))

    full_text = "\n".join(p.text for p in parsed.pages[:5])
    cat, conf, _scores = classify(doc.original_filename, full_text)
    doc.suggested_category = cat
    doc.classification_confidence = conf
    if job.params.get("auto_classify") or doc.category == "other":
        doc.category = cat
    for p in parsed.pages:
        db.add(DocumentExtraction(document_id=doc.id, page_number=p.page_number, page_label=p.label, method=p.method,
                                  text=p.text[:200_000], tables=p.tables[:20], ocr_confidence=p.ocr_confidence,
                                  char_count=len(p.text)))
    progress(50, f"Classified as {doc.category.replace('_', ' ')}")

    result = extract_document(parsed.pages, doc.category)
    for m in result.metrics:
        db.add(ExtractedFinancialMetric(
            application_id=doc.application_id, document_id=doc.id, metric_key=m.metric_key, label=m.label[:255],
            period_label=m.period_label, period_end=m.period_end, value=m.value, text_value=m.text_value,
            raw_text=(m.raw_text or "")[:255], unit=m.unit, unit_multiplier=m.unit_multiplier, currency=m.currency,
            page_number=m.page_number, confidence=m.confidence, extraction_method=m.method[:30],
            source_excerpt=(m.excerpt or "")[:2000], flags=m.flags,
        ))
    for s in result.signals:
        db.add(DocumentSignal(application_id=doc.application_id, document_id=doc.id, signal_key=s.signal_key,
                              label=s.label[:255], area=s.area, severity=s.severity, excerpt=(s.excerpt or "")[:2000],
                              page_number=s.page_number, amount=s.amount))
    progress(65, f"{len(result.metrics)} financial value(s) extracted")

    tables = parse_tables(parsed.structured_tables, doc.category)
    for t in tables.bank_transactions:
        db.add(BankTransaction(application_id=doc.application_id, document_id=doc.id, txn_date=t.txn_date,
                               description=t.description, debit=t.debit, credit=t.credit, balance=t.balance,
                               counterparty=t.counterparty, category=t.category, row_ref=t.row_ref,
                               is_flagged=t.is_flagged, flag_reason=t.flag_reason))
    for g in tables.gst_rows:
        db.add(GSTRecord(application_id=doc.application_id, document_id=doc.id, gstin=g.gstin, return_type=g.return_type,
                         period=g.period, taxable_value=g.taxable_value, igst=g.igst, cgst=g.cgst, sgst=g.sgst,
                         cess=g.cess, total_tax=g.total_tax, itc_claimed=g.itc_claimed, itc_available=g.itc_available,
                         filing_date=g.filing_date, row_ref=g.row_ref))
    if tables.shareholding and app_ is not None:
        company = app_.company
        company.shareholdings.clear()
        for sh in tables.shareholding:
            company.shareholdings.append(Shareholding(holder_name=sh.holder_name, holder_type=sh.holder_type,
                                                      percentage=sh.percentage, shares=sh.shares,
                                                      pledged_pct=sh.pledged_pct))
    progress(80, f"{len(tables.bank_transactions)} bank transaction(s), {len(tables.gst_rows)} GST row(s) parsed")

    # RAG index. Embedding failure degrades search, it must not fail extraction.
    chunk_warning = None
    chunks = chunk_pages([(p.page_number, p.text) for p in parsed.pages])
    if chunks:
        emb = embedder()
        try:
            vectors = emb.embed([c.text for c in chunks], input_type="document")
            model_id = emb.model_id
        except EmbeddingError as exc:
            vectors, model_id = [None] * len(chunks), "none"
            chunk_warning = f"Semantic index unavailable ({exc}); assistant will use keyword retrieval."
        for c, v in zip(chunks, vectors):
            db.add(DocumentChunk(document_id=doc.id, application_id=doc.application_id, chunk_index=c.index,
                                 page_number=c.page_number, text=c.text, embedding=v, embedding_model=model_id))

    warnings = list(dict.fromkeys(parsed.warnings + result.warnings + tables.warnings + ([chunk_warning] if chunk_warning else [])))
    has_data = bool(result.metrics or tables.bank_transactions or tables.gst_rows or tables.shareholding)
    progress(95, "Persisting results")  # commits the extracted rows; the document is still "processing"

    # Everything below commits in one transaction with the job's completion, so a client never sees the document
    # as completed before the application's statements include it.
    from app.services.financials import consolidate_statements

    consolidate_statements(db, doc.application_id)  # takes the application lock before any write below is flushed
    doc.warnings = warnings[:50]
    doc.detected_unit = result.unit.unit if result.unit and result.unit.explicit else None
    doc.detected_currency = result.unit.currency if result.unit else None
    doc.detected_periods = result.periods
    doc.extraction_status = "extracted" if has_data and not warnings else ("partial" if has_data else "no_data")
    doc.validation_status = "needs_review" if warnings or not has_data else "pending"
    doc.processing_status = "completed"
    doc.processed_at = utcnow()
    doc.error_message = None
    doc.ocr_pending_pages = None
    _advance_application(db, doc.application_id)
    audit.record(db, organization_id=doc.organization_id, user_id=None, action="document.processed",
                 summary=f"Processed {doc.original_filename}: {len(result.metrics)} metrics, "
                         f"{len(tables.bank_transactions)} bank txns, {len(tables.gst_rows)} GST rows",
                 entity_type="document", entity_id=doc.id, application_id=doc.application_id,
                 details={"category": doc.category, "extraction_status": doc.extraction_status})
    if app_ is not None and app_.created_by_id:
        audit.notify(db, organization_id=doc.organization_id, user_id=app_.created_by_id,
                     title="Document processed", message=f"{doc.original_filename} — {doc.extraction_status.replace('_', ' ')}",
                     level="success" if doc.extraction_status == "extracted" else "warning",
                     link=f"/assessments/{doc.application_id}?tab=documents")
    return {"metrics": len(result.metrics), "signals": len(result.signals), "bank_transactions": len(tables.bank_transactions),
            "gst_rows": len(tables.gst_rows), "pages": parsed.page_count, "category": doc.category}


def _await_client_ocr(db: Session, doc: UploadedDocument, job: ProcessingJob, pages: list[int]) -> dict:
    """No server OCR engine: hand the scanned pages to the browser instead of silently skipping them."""
    pages = sorted(set(pages))
    requested = pages[:CLIENT_OCR_MAX_PAGES]
    warnings = []
    if len(pages) > len(requested):
        warnings.append(f"{len(pages)} scanned pages found; browser OCR covers the first {len(requested)}. "
                        "Split the scan into smaller files to read the rest.")
    doc.processing_status = "awaiting_ocr"
    doc.extraction_status = "pending"
    doc.ocr_pending_pages = requested
    doc.is_scanned = True
    doc.warnings = warnings
    job.message = f"Waiting for browser OCR of {len(requested)} scanned page(s)"
    job.progress = 100
    return {"awaiting_ocr": requested}


def on_failure(db: Session, job: ProcessingJob, error: str) -> None:
    doc = db.get(UploadedDocument, job.document_id) if job.document_id else None
    if doc:
        doc.processing_status = "failed"
        doc.extraction_status = "failed"
        doc.error_message = error[:1000]
        audit.record(db, organization_id=doc.organization_id, user_id=None, action="document.failed",
                     summary=f"Processing failed for {doc.original_filename}", entity_type="document", entity_id=doc.id,
                     application_id=doc.application_id, details={"error": error[:300]})
        _advance_application(db, doc.application_id)


def _advance_application(db: Session, application_id: int) -> None:
    """When no document is still pending, move the assessment to the analysis stage."""
    db.flush()
    pending = db.scalar(select(func.count(UploadedDocument.id)).where(
        UploadedDocument.application_id == application_id,
        UploadedDocument.processing_status.in_(("queued", "processing", "awaiting_ocr"))))
    app_ = db.get(CreditApplication, application_id)
    if app_ and not pending and app_.status in ("draft", "documents_pending", "processing"):
        app_.status = "under_analysis"
        app_.current_step = max(app_.current_step, 5)
