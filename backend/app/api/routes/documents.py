"""Document upload, listing, extraction results, secure download and deletion.

Two upload paths:

* ``POST /assessments/{id}/documents`` — multipart through the API (local/Docker deployments, small files).
* Signed direct upload (Supabase Storage; required on Vercel, whose functions accept at most 4.5 MB bodies):
  1. ``POST .../documents/upload-url`` — the API checks role, assessment state, file type and size, picks the object
     path inside the caller's organisation prefix and returns a short-lived signed upload URL plus a signed *ticket*
     binding that path to this user, organisation and assessment.
  2. The browser PUTs the file straight to Supabase Storage (never through a Vercel function).
  3. ``POST .../documents/complete`` with the ticket — the API verifies the ticket, reads the object back, validates
     its magic bytes, records the document and queues its processing job (idempotent per object path).
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import jwt
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api import serializers as S
from app.core import storage
from app.core.config import settings
from app.core.database import get_db, lock_application, utcnow
from app.core.deps import (
    CurrentUser,
    client_ip,
    get_application_for_org,
    get_document_for_org,
    require_analyst,
    require_any,
)
from app.core.errors import ForbiddenError, NotFoundError, PreconditionFailed, ValidationFailed
from app.models import (
    BankTransaction,
    DocumentExtraction,
    DocumentSignal,
    ExtractedFinancialMetric,
    GSTRecord,
    ProcessingJob,
    UploadedDocument,
)
from app.schemas.requests import MetricCorrectionIn
from ai_engine.extraction.parsers import ALLOWED_EXTENSIONS
from app.services import audit, documents, jobs
from app.services.financials import consolidate_statements

router = APIRouter(tags=["documents"])

PREVIEW_TYPES = {"pdf": "application/pdf", "image": None, "csv": "text/csv; charset=utf-8"}


async def _read_limited(upload: UploadFile) -> bytes:
    limit = settings.max_upload_bytes
    chunks, size = [], 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise ValidationFailed(f"File exceeds the {settings.MAX_UPLOAD_MB} MB upload limit.", code="file_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/assessments/{application_id}/documents", status_code=201)
async def upload(application_id: int, request: Request, file: UploadFile = File(...), category: str = Form(default="auto"),
                 current: CurrentUser = Depends(require_analyst), db: Session = Depends(get_db)):
    a = get_application_for_org(db, application_id, current)
    if a.status in ("approved", "rejected"):
        raise PreconditionFailed("This assessment is closed; documents can no longer be added.")
    data = await _read_limited(file)
    doc, job = documents.upload_document(db, application=a, filename=file.filename or "upload", data=data,
                                         category=category, user_id=current.id, ip=client_ip(request))
    a.current_step = max(a.current_step, 4)
    db.commit()
    jobs.dispatch(job.id)
    db.refresh(doc)
    return {"document": S.document(doc), "job": S.job(db.get(ProcessingJob, job.id))}


UPLOAD_MIME = documents.EXTENSION_MIME


class UploadUrlIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    category: str = "auto"


class UploadCompleteIn(BaseModel):
    ticket: str = Field(min_length=20, max_length=4000)


class OCRPageIn(BaseModel):
    page_number: int = Field(ge=1, le=10_000)
    text: str = Field(default="", max_length=50_000)
    confidence: float = Field(default=0.0, ge=0.0, le=100.0)


class OCRSubmitIn(BaseModel):
    pages: list[OCRPageIn] = Field(min_length=1, max_length=documents.CLIENT_OCR_MAX_PAGES)
    engine: str = Field(default="tesseract.js", max_length=40)


def _open_application(db: Session, application_id: int, current: CurrentUser):
    a = get_application_for_org(db, application_id, current)
    if a.status in ("approved", "rejected"):
        raise PreconditionFailed("This assessment is closed; documents can no longer be added.")
    return a


@router.post("/assessments/{application_id}/documents/upload-url")
def create_upload_url(application_id: int, body: UploadUrlIn, current: CurrentUser = Depends(require_analyst),
                      db: Session = Depends(get_db)):
    """Step 1 of a direct upload. Returns ``{"mode": "multipart"}`` when storage is local (use the multipart route)."""
    a = _open_application(db, application_id, current)
    if not storage.supports_signed_urls():
        return {"mode": "multipart", "max_bytes": settings.max_upload_bytes}
    name = storage.sanitize_filename(body.filename)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationFailed(f"Unsupported file type '.{ext or '?'}'. Allowed: PDF, DOCX, XLSX, CSV, JPG, PNG.",
                               code="unsupported_type")
    if body.size > settings.max_upload_bytes:
        raise ValidationFailed(f"File exceeds the {settings.MAX_UPLOAD_MB} MB upload limit.", code="file_too_large")
    documents.check_category(body.category)
    path = storage.new_object_path(documents.storage_prefix(a) + "/uploads", ext)
    signed = storage.signed_upload(path)
    exp = utcnow() + timedelta(minutes=settings.UPLOAD_TICKET_MINUTES)
    ticket = jwt.encode({"typ": "upload", "sub": str(current.id), "org": current.org_id, "app": a.id, "path": path,
                         "name": name, "cat": body.category, "exp": exp}, settings.SECRET_KEY, algorithm="HS256")
    headers = {"content-type": UPLOAD_MIME[ext], "x-upsert": "false"}
    if settings.SUPABASE_ANON_KEY:
        headers["apikey"] = settings.SUPABASE_ANON_KEY  # public key by design; the signed token authorises the upload
    return {"mode": "signed", "upload_url": signed.upload_url, "method": "PUT", "headers": headers, "ticket": ticket,
            "expires_at": exp.isoformat(), "max_bytes": settings.max_upload_bytes}


@router.post("/assessments/{application_id}/documents/complete", status_code=201)
def complete_upload(application_id: int, body: UploadCompleteIn, request: Request,
                    current: CurrentUser = Depends(require_analyst), db: Session = Depends(get_db)):
    """Step 3 of a direct upload: verify the ticket and the stored object, record the document, queue processing."""
    a = _open_application(db, application_id, current)  # 404 for other organisations before looking at the ticket
    try:
        t = jwt.decode(body.ticket, settings.SECRET_KEY, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise ValidationFailed("The upload took too long; please upload the file again.", code="upload_expired") from exc
    except jwt.PyJWTError as exc:
        raise ValidationFailed("Invalid upload ticket.", code="invalid_upload_ticket") from exc
    if t.get("typ") != "upload" or t.get("sub") != str(current.id) or t.get("org") != current.org_id \
            or t.get("app") != application_id:
        raise ForbiddenError("This upload ticket was issued for another user or assessment.")
    path = t["path"]
    if not path.startswith(documents.storage_prefix(a) + "/uploads/"):
        raise ForbiddenError("Invalid upload path.")
    existing = db.scalar(select(UploadedDocument).where(UploadedDocument.stored_path == path))
    if existing is None:
        try:
            data = storage.read_bytes(path)
        except (FileNotFoundError, ValueError) as exc:
            raise ValidationFailed("The file was not found in storage. Upload it again.", code="upload_missing") from exc
        if len(data) > settings.max_upload_bytes:
            storage.delete(path)
            raise ValidationFailed(f"File exceeds the {settings.MAX_UPLOAD_MB} MB upload limit.", code="file_too_large")
        try:
            kind = documents.validate_upload(t["name"], data)
        except ValidationFailed:
            storage.delete(path)  # never keep files that failed validation
            raise
        try:
            doc, job = documents.register_document(db, application=a, filename=t["name"], data=data, stored_path=path,
                                                   category=t.get("cat"), user_id=current.id, ip=client_ip(request),
                                                   kind=kind)
        except Exception:
            db.rollback()
            storage.delete(path)
            raise
    else:
        doc = existing
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == doc.id).order_by(ProcessingJob.id.desc()))
    a.current_step = max(a.current_step, 4)
    db.commit()
    jobs.dispatch(job.id)
    db.refresh(doc)
    return {"document": S.document(doc), "job": S.job(db.get(ProcessingJob, job.id))}


@router.post("/documents/{document_id}/ocr")
def submit_ocr(document_id: int, body: OCRSubmitIn, request: Request, current: CurrentUser = Depends(require_analyst),
               db: Session = Depends(get_db)):
    """Receive page texts recognised in the browser for a scanned document and queue its re-processing."""
    d = get_document_for_org(db, document_id, current)
    pages = [{"page_number": p.page_number, "text": p.text,
              "confidence": p.confidence / 100.0 if p.confidence > 1 else p.confidence} for p in body.pages]
    job = documents.submit_client_ocr(db, d, pages, current.id)
    audit.record(db, organization_id=current.org_id, user_id=current.id, action="document.ocr_submitted",
                 summary=f"Browser OCR ({body.engine[:40]}) returned {len(pages)} page(s) for {d.original_filename}",
                 entity_type="document", entity_id=d.id, application_id=d.application_id, ip_address=client_ip(request))
    db.commit()
    jobs.dispatch(job.id)
    return {"job": S.job(job)}


def _doc_stats(db: Session, doc_ids: list[int]) -> dict[int, tuple[int, float | None]]:
    if not doc_ids:
        return {}
    rows = db.execute(select(ExtractedFinancialMetric.document_id, func.count(ExtractedFinancialMetric.id),
                             func.avg(ExtractedFinancialMetric.confidence))
                      .where(ExtractedFinancialMetric.document_id.in_(doc_ids))
                      .group_by(ExtractedFinancialMetric.document_id)).all()
    return {d: (n, round(float(avg), 3) if avg is not None else None) for d, n, avg in rows}


@router.get("/assessments/{application_id}/documents")
def list_documents(application_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    a = get_application_for_org(db, application_id, current)
    docs = db.scalars(select(UploadedDocument).where(UploadedDocument.application_id == a.id).order_by(UploadedDocument.id)).all()
    stats = _doc_stats(db, [d.id for d in docs])
    return {"items": [S.document(d, metric_count=stats.get(d.id, (0, None))[0], avg_confidence=stats.get(d.id, (0, None))[1])
                      for d in docs]}


@router.get("/documents/{document_id}")
def get_document(document_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    d = get_document_for_org(db, document_id, current)
    n, avg = _doc_stats(db, [d.id]).get(d.id, (0, None))
    job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == d.id).order_by(ProcessingJob.id.desc()))
    out = S.document(d, metric_count=n, avg_confidence=avg)
    out["latest_job"] = S.job(job) if job else None
    out["previewable"] = d.file_kind in ("pdf", "image", "csv")
    return out


@router.get("/documents/{document_id}/status")
def document_status(document_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    d = get_document_for_org(db, document_id, current)
    job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == d.id).order_by(ProcessingJob.id.desc()))
    return {"processing_status": d.processing_status, "extraction_status": d.extraction_status,
            "progress": d.processing_progress, "error": d.error_message, "job": S.job(job) if job else None}


@router.get("/documents/{document_id}/extraction")
def document_extraction(document_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db),
                        include_text: bool = False):
    d = get_document_for_org(db, document_id, current)
    metrics = db.scalars(select(ExtractedFinancialMetric).where(ExtractedFinancialMetric.document_id == d.id)
                         .order_by(ExtractedFinancialMetric.period_label, ExtractedFinancialMetric.page_number)).all()
    signals = db.scalars(select(DocumentSignal).where(DocumentSignal.document_id == d.id)).all()
    pages = db.scalars(select(DocumentExtraction).where(DocumentExtraction.document_id == d.id)
                       .order_by(DocumentExtraction.page_number)).all()
    txn_count = db.scalar(select(func.count(BankTransaction.id)).where(BankTransaction.document_id == d.id))
    gst = db.scalars(select(GSTRecord).where(GSTRecord.document_id == d.id).order_by(GSTRecord.period)).all()
    txns = db.scalars(select(BankTransaction).where(BankTransaction.document_id == d.id)
                      .order_by(BankTransaction.txn_date).limit(500)).all()
    return {
        "document": S.document(d), "metrics": [S.metric(m) for m in metrics], "signals": [S.signal(s) for s in signals],
        "pages": [{"page_number": p.page_number, "label": p.page_label, "method": p.method, "char_count": p.char_count,
                   "ocr_confidence": p.ocr_confidence, "table_count": len(p.tables or []),
                   **({"text": p.text[:20000]} if include_text else {})} for p in pages],
        "bank_transactions": {"total": txn_count, "items": [S.bank_txn(t) for t in txns]},
        "gst_records": [S.gst_row(g) for g in gst],
    }


@router.get("/documents/{document_id}/file")
def download_document(document_id: int, request: Request, inline: bool = False,
                      current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    d = get_document_for_org(db, document_id, current)
    if storage.supports_signed_urls():
        # Large originals cannot pass through a Vercel function (4.5 MB response limit): hand the browser a short-lived
        # signed URL for this one object, after the organisation check above.
        disposition = "inline" if inline and d.file_kind in PREVIEW_TYPES else "attachment"
        url = storage.signed_download_url(d.stored_path, None if disposition == "inline" else d.original_filename)
        audit.record(db, organization_id=current.org_id, user_id=current.id, action="document.downloaded",
                     summary=f"{'Viewed' if disposition == 'inline' else 'Downloaded'} {d.original_filename}",
                     entity_type="document", entity_id=d.id, application_id=d.application_id, ip_address=client_ip(request))
        db.commit()
        return RedirectResponse(url, status_code=307, headers={"cache-control": "private, no-store",
                                                                "referrer-policy": "no-referrer"})
    try:
        data = storage.read_bytes(d.stored_path)
    except (ValueError, OSError) as exc:
        raise NotFoundError("Stored file is unavailable.") from exc
    media = d.content_type or "application/octet-stream"
    if d.file_kind == "image":
        media = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    disposition = "inline" if inline and d.file_kind in PREVIEW_TYPES else "attachment"
    audit.record(db, organization_id=current.org_id, user_id=current.id, action="document.downloaded",
                 summary=f"{'Viewed' if disposition == 'inline' else 'Downloaded'} {d.original_filename}",
                 entity_type="document", entity_id=d.id, application_id=d.application_id, ip_address=client_ip(request))
    db.commit()
    safe = d.original_filename.replace('"', "")
    return Response(content=data, media_type=media, headers={
        "content-disposition": f'{disposition}; filename="{safe}"', "cache-control": "private, no-store",
        "x-content-type-options": "nosniff", "content-security-policy": "default-src 'none'; sandbox"})


@router.post("/documents/{document_id}/reprocess")
def reprocess_document(document_id: int, request: Request, current: CurrentUser = Depends(require_analyst),
                       db: Session = Depends(get_db)):
    d = get_document_for_org(db, document_id, current)
    if d.processing_status in ("queued", "processing"):
        raise PreconditionFailed("The document is already being processed.")
    job = documents.reprocess(db, d, current.id)
    audit.record(db, organization_id=current.org_id, user_id=current.id, action="document.reprocess",
                 summary=f"Re-processing {d.original_filename}", entity_type="document", entity_id=d.id,
                 application_id=d.application_id, ip_address=client_ip(request))
    db.commit()
    jobs.dispatch(job.id)
    return {"job": S.job(job)}


@router.delete("/documents/{document_id}")
def delete_document(document_id: int, request: Request, current: CurrentUser = Depends(require_analyst),
                    db: Session = Depends(get_db)):
    d = get_document_for_org(db, document_id, current)
    if d.application.status in ("approved", "rejected", "awaiting_review"):
        raise PreconditionFailed("Documents cannot be deleted once an assessment is under review or decided.")
    app_id, name = d.application_id, d.original_filename
    lock_application(db, app_id)  # before any write: the delete and the re-consolidation are one serialised step
    documents.delete_document(db, d)
    consolidate_statements(db, app_id)
    audit.record(db, organization_id=current.org_id, user_id=current.id, action="document.deleted",
                 summary=f"Deleted {name}", entity_type="document", entity_id=document_id, application_id=app_id,
                 ip_address=client_ip(request))
    db.commit()
    return {"ok": True}


@router.patch("/metrics/{metric_id}")
def correct_metric(metric_id: int, body: MetricCorrectionIn, request: Request, current: CurrentUser = Depends(require_analyst),
                   db: Session = Depends(get_db)):
    m = db.get(ExtractedFinancialMetric, metric_id)
    if not m:
        raise NotFoundError("Metric not found.")
    a = get_application_for_org(db, m.application_id, current)
    if a.status in ("approved", "rejected"):
        raise PreconditionFailed("This assessment is closed.")
    if body.verification_status == "corrected" and body.corrected_value is None:
        raise ValidationFailed("A corrected value is required when marking a figure as corrected.")
    old = m.effective_value
    m.verification_status = "verified" if body.verification_status == "corrected" else body.verification_status
    m.corrected_value = body.corrected_value if body.verification_status == "corrected" else None
    m.correction_note = body.correction_note
    m.corrected_by_id = current.id
    m.corrected_at = utcnow()
    consolidate_statements(db, a.id)
    audit.record(db, organization_id=current.org_id, user_id=current.id, action="metric.reviewed",
                 summary=f"{m.label} ({m.period_label}): {body.verification_status}"
                         + (f" {old} → {body.corrected_value}" if body.verification_status == "corrected" else ""),
                 entity_type="metric", entity_id=m.id, application_id=a.id, ip_address=client_ip(request),
                 details={"old_value": old, "new_value": m.effective_value, "note": body.correction_note})
    db.commit()
    return S.metric(m)


@router.get("/jobs/{job_id}")
def get_job(job_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    j = db.get(ProcessingJob, job_id)
    if not j or j.organization_id != current.org_id:
        raise NotFoundError("Job not found.")
    return S.job(j)


HEARTBEAT_SECONDS = 15


def _stream_run(job_id: int | None, extra: dict | None = None) -> StreamingResponse:
    async def body():
        outcome = "idle"
        if job_id is not None:
            task = asyncio.ensure_future(asyncio.to_thread(jobs.run_once, job_id))
            while True:
                done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS)
                if done:
                    break
                yield b" "
            outcome = task.result()
        from app.core.database import SessionLocal

        s2 = SessionLocal()
        s2.info["rls_bypass"] = True
        try:
            j = s2.get(ProcessingJob, job_id) if job_id is not None else None
            payload = {"outcome": outcome, "job": S.job(j) if j else None, **(extra or {})}
        finally:
            s2.close()
        yield json.dumps(payload, default=str).encode()

    return StreamingResponse(body(), media_type="application/json", headers={"cache-control": "no-store"})


@router.post("/assessments/{application_id}/jobs/run-next")
async def run_next_job(application_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    """Serverless coordinator: run the oldest runnable job of this assessment inside this request.

    The browser calls this while it shows processing progress (documents, CAM generation), one bounded step per call,
    until it reports ``"job": null``. With a background backend (thread/Celery) it returns ``"mode": "background"``."""
    a = get_application_for_org(db, application_id, current)
    if settings.JOB_BACKEND != "serverless":
        return {"mode": "background", "outcome": "idle", "job": None}
    if current.role == "guest":
        return {"mode": "serverless", "outcome": "idle", "job": None}
    now = utcnow()
    next_id = db.scalar(select(ProcessingJob.id).where(
        ProcessingJob.application_id == a.id, ProcessingJob.attempts < settings.JOB_MAX_ATTEMPTS,
        (ProcessingJob.status.in_(("queued", "retrying")))
        | ((ProcessingJob.status == "running") & (ProcessingJob.lease_expires_at < now)),
    ).order_by(ProcessingJob.id))
    db.close()
    return _stream_run(next_id, {"mode": "serverless"})


@router.post("/jobs/{job_id}/run")
async def run_job(job_id: int, current: CurrentUser = Depends(require_any), db: Session = Depends(get_db)):
    """Advance one queued job inside this request (serverless deployments have no background worker).

    The work is awaited before the response ends, so nothing outlives the function invocation. While it runs the
    response streams a space every few seconds (valid leading JSON whitespace) so proxies that require a first byte
    within a timeout (Vercel rewrites: 120 s) keep the connection open; the final JSON is the job's state.
    Idempotent: completed jobs return immediately and a job leased by another invocation reports ``busy``."""
    j = db.get(ProcessingJob, job_id)
    if not j or j.organization_id != current.org_id:
        raise NotFoundError("Job not found.")
    if current.role == "guest":
        raise ForbiddenError("The guest demo is read-only.")
    db.close()
    return _stream_run(job_id)
