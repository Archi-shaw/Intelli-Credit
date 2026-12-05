"""Serverless deployment (Vercel + Supabase): PostgreSQL job queue, PostgreSQL rate limiting, signed direct uploads to
private storage, browser OCR hand-off, personal workspaces and the read-only guest demo.

Supabase Storage is replaced by an in-memory fake that speaks the same REST API (httpx MockTransport); everything
else runs against the real PostgreSQL test database.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
import jwt
import pytest

from tests.conftest import PASSWORD, Api, make_assessment, make_borrower, register, upload

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
FAKE_SUPABASE = "https://fake-project.supabase.co"


# ------------------------------------------------------------------------------------------- fake Supabase Storage

class FakeSupabase:
    """The subset of the Supabase Storage REST API the backend and browser use."""

    def __init__(self, bucket="financial-documents"):
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.upload_tokens: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def _path(self, url_path: str, marker: str) -> str:
        rest = url_path.split(marker, 1)[1]
        assert rest.startswith(self.bucket + "/"), rest
        return unquote(rest[len(self.bucket) + 1:])

    def handler(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path
        self.calls.append((request.method, p))
        service = request.headers.get("authorization") == "Bearer service-key" or request.headers.get("apikey") == "sb_secret_test"
        if p.startswith("/storage/v1/object/upload/sign/"):
            path = self._path(p, "/object/upload/sign/")
            if request.method == "POST":
                assert service
                tok = f"tok-{len(self.upload_tokens) + 1}"
                self.upload_tokens[tok] = path
                return httpx.Response(200, json={"url": f"/object/upload/sign/{self.bucket}/{path}?token={tok}", "token": tok})
            if request.method == "PUT":  # the browser, authorised only by the signed token
                tok = request.url.params.get("token")
                if self.upload_tokens.get(tok) != path:
                    return httpx.Response(400, json={"error": "invalid signature"})
                self.objects[path] = (request.content, request.headers.get("content-type", ""))
                return httpx.Response(200, json={"Key": f"{self.bucket}/{path}"})
        if not service:
            return httpx.Response(401, json={"error": "unauthorized"})
        if p.startswith("/storage/v1/object/sign/"):
            path = self._path(p, "/object/sign/")
            if path not in self.objects:
                return httpx.Response(400, json={"error": "not_found"})
            return httpx.Response(200, json={"signedURL": f"/object/sign/{self.bucket}/{path}?token=signed-dl"})
        if p.startswith("/storage/v1/object/authenticated/"):
            path = self._path(p, "/object/authenticated/")
            if path not in self.objects:
                return httpx.Response(400, json={"error": "not_found"})
            return httpx.Response(200, content=self.objects[path][0])
        if p == f"/storage/v1/object/{self.bucket}" and request.method == "DELETE":
            for prefix in json.loads(request.content)["prefixes"]:
                self.objects.pop(prefix, None)
            return httpx.Response(200, json=[])
        if p.startswith("/storage/v1/object/") and request.method == "POST":
            path = self._path(p, "/storage/v1/object/")
            self.objects[path] = (request.content, request.headers.get("content-type", ""))
            return httpx.Response(200, json={"Key": path})
        if p.startswith("/storage/v1/bucket"):
            return httpx.Response(200, json={"id": self.bucket, "public": False})
        return httpx.Response(404, json={"error": "unexpected call"})

    def browser_put(self, upload_url: str, data: bytes, headers: dict) -> int:
        """What the browser does with the signed upload URL (no service key)."""
        req = httpx.Request("PUT", upload_url, content=data, headers=headers)
        return self.handler(req).status_code


@pytest.fixture
def supabase(monkeypatch):
    from app.core import storage
    from app.core.config import settings

    fake = FakeSupabase()
    backend = storage.SupabaseStorage(FAKE_SUPABASE, "service-key", fake.bucket, transport=httpx.MockTransport(fake.handler))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "supabase")
    storage.set_backend(backend)
    yield fake
    storage.set_backend(None)


def test_new_style_secret_key_is_sent_as_apikey_only():
    from app.core import storage

    seen = []
    b = storage.SupabaseStorage(FAKE_SUPABASE, "sb_secret_test", "financial-documents",
                                transport=httpx.MockTransport(lambda r: seen.append(dict(r.headers)) or httpx.Response(200, json={})))
    b.ping()
    assert seen[0]["apikey"] == "sb_secret_test" and "authorization" not in seen[0]


@pytest.fixture
def serverless(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "JOB_BACKEND", "serverless")
    yield settings


def _png(text_free: bool = True) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (400, 200), "white").save(buf, "PNG")
    return buf.getvalue()


def _scanned_pdf() -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_image(fitz.Rect(50, 50, 450, 250), stream=_png())
    return doc.tobytes()


def _run_next(api: Api, app_id: int) -> dict:
    r = api.post(f"/api/v1/assessments/{app_id}/jobs/run-next")
    assert r.status_code == 200, r.text
    return json.loads(r.content)  # leading heartbeat spaces are valid JSON whitespace


def _drain(api: Api, app_id: int, limit: int = 10) -> list[dict]:
    out = []
    for _ in range(limit):
        res = _run_next(api, app_id)
        if res["job"] is None:
            return out
        out.append(res)
    raise AssertionError("jobs did not drain")


# ---------------------------------------------------------------------------------------------- job queue

def test_serverless_jobs_stay_queued_until_advanced(client, org_a, serverless, synthetic_files):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    r = upload(api, a["id"], synthetic_files["healthy"]["bank_statements"])
    assert r.status_code == 201, r.text
    job = r.json()["job"]
    assert job["status"] == "queued" and job["stage"] == "extraction"  # nothing ran in the background

    res = _run_next(api, a["id"])
    assert res["outcome"] == "completed" and res["job"]["id"] == job["id"] and res["job"]["status"] == "completed"
    assert res["job"]["lease_expires_at"] is None
    assert _run_next(api, a["id"])["job"] is None  # drained
    doc = api.get(f"/api/v1/documents/{r.json()['document']['id']}").json()
    assert doc["processing_status"] == "completed"

    # Running a finished job again is a no-op (idempotent), and other organisations cannot run it.
    again = json.loads(api.post(f"/api/v1/jobs/{job['id']}/run").content)
    assert again["outcome"] == "completed" and again["job"]["attempts"] == 1


def test_job_run_is_org_scoped(client, org_a, org_b, serverless, synthetic_files):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    job = upload(api, a["id"], synthetic_files["healthy"]["gst_returns"]).json()["job"]
    assert org_b["admin"].post(f"/api/v1/jobs/{job['id']}/run").status_code == 404
    assert org_b["admin"].post(f"/api/v1/assessments/{a['id']}/jobs/run-next").status_code == 404
    assert api.get(f"/api/v1/jobs/{job['id']}").json()["status"] == "queued"


def test_concurrent_claims_run_a_job_exactly_once(client, org_a, serverless, synthetic_files, monkeypatch):
    from app.services import jobs

    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    job_id = upload(api, a["id"], synthetic_files["healthy"]["bank_statements"]).json()["job"]["id"]

    calls = []
    real = jobs._HANDLERS["process_document"]

    def slow(db, job):
        calls.append(job.id)
        time.sleep(0.5)
        return real(db, job)

    monkeypatch.setitem(jobs._HANDLERS, "process_document", slow)
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda _: jobs.run_once(job_id), range(6)))
    assert calls == [job_id], calls
    assert outcomes.count("completed") >= 1 and set(outcomes) <= {"completed", "busy"}


def test_expired_lease_is_reclaimed_and_attempts_are_bounded(client, org_a, serverless, synthetic_files):
    from app.core.database import system_session, utcnow
    from app.models import ProcessingJob
    from app.services import jobs

    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    job_id = upload(api, a["id"], synthetic_files["healthy"]["gst_returns"]).json()["job"]["id"]

    def simulate_crash(attempts):
        db = system_session()
        j = db.get(ProcessingJob, job_id)
        j.status, j.attempts, j.lease_expires_at = "running", attempts, utcnow() - timedelta(seconds=5)
        db.commit()
        db.close()

    simulate_crash(1)  # an invocation died mid-run (timeout): the lease expired
    assert jobs.run_once(job_id) == "completed"

    simulate_crash(3)  # the last allowed attempt also died
    db = system_session()
    j = db.get(ProcessingJob, job_id)
    j.status = "running"
    db.commit()
    db.close()
    assert jobs.run_once(job_id) == "failed"
    assert api.get(f"/api/v1/jobs/{job_id}").json()["status"] == "failed"


def test_live_lease_reports_busy(client, org_a, serverless, synthetic_files):
    from app.core.database import system_session, utcnow
    from app.models import ProcessingJob
    from app.services import jobs

    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    job_id = upload(api, a["id"], synthetic_files["healthy"]["gst_returns"]).json()["job"]["id"]
    db = system_session()
    j = db.get(ProcessingJob, job_id)
    j.status, j.attempts, j.lease_expires_at = "running", 1, utcnow() + timedelta(minutes=4)
    db.commit()
    db.close()
    assert jobs.run_once(job_id) == "busy"
    assert _run_next(api, a["id"])["job"] is None  # not runnable while leased


def test_idempotency_key_dedupes_jobs(client, org_a):
    from app.core.database import system_session
    from app.services import jobs

    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    db = system_session()
    j1 = jobs.create_job(db, job_type="generate_cam", organization_id=api.data["organization"]["id"], application_id=a["id"],
                         params={"report_id": 1}, idempotency_key="cam:test")
    db.commit()
    j2 = jobs.create_job(db, job_type="generate_cam", organization_id=api.data["organization"]["id"], application_id=a["id"],
                         params={"report_id": 1}, idempotency_key="cam:test")
    assert j1.id == j2.id
    db.close()


def test_cam_generation_in_serverless_mode(client, org_a, serverless, supabase, synthetic_files):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    for cat in ("financial_statements", "bank_statements", "gst_returns"):
        assert upload(api, a["id"], synthetic_files["healthy"][cat]).status_code == 201
    _drain(api, a["id"])
    for step in ("reconciliation", "risk-assessment", "recommendation"):
        r = api.post(f"/api/v1/assessments/{a['id']}/{step}")
        assert r.status_code in (200, 201), (step, r.text)
    r = api.post(f"/api/v1/assessments/{a['id']}/cam")
    assert r.status_code == 202 and r.json()["job"]["status"] == "queued"
    report_id = r.json()["report"]["id"]
    ran = _drain(api, a["id"])
    assert [x["job"]["job_type"] for x in ran] == ["generate_cam"]
    rep = api.get(f"/api/v1/cam/{report_id}").json()
    assert rep["status"] == "completed"
    # CAM files live in the private bucket; downloads are short-lived signed redirects after the org check.
    for kind in ("pdf", "docx"):
        d = api.get(f"/api/v1/cam/{report_id}/{kind}", follow_redirects=False)
        assert d.status_code == 307, d.text
        loc = d.headers["location"]
        assert loc.startswith(f"{FAKE_SUPABASE}/storage/v1/object/sign/financial-documents/org_") and "token=" in loc
        assert "download=CAM_" in loc
    stored = [p for p in supabase.objects if "/cam/" in p]
    assert len(stored) == 2 and supabase.objects[[p for p in stored if p.endswith(".pdf")][0]][0][:4] == b"%PDF"


# ---------------------------------------------------------------------------------------------- signed uploads

def _signed_upload(api: Api, fake: FakeSupabase, app_id: int, name: str, data: bytes, category="auto"):
    r = api.post(f"/api/v1/assessments/{app_id}/documents/upload-url",
                 json={"filename": name, "size": len(data), "category": category})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["mode"] == "signed" and s["method"] == "PUT"
    assert fake.browser_put(s["upload_url"], data, s["headers"]) == 200
    return s


def test_signed_upload_flow(client, org_a, org_b, serverless, supabase, synthetic_files):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    data = Path(synthetic_files["healthy"]["financial_statements"]).read_bytes()
    s = _signed_upload(api, supabase, a["id"], "statements.pdf", data)
    path = jwt.decode(s["ticket"], options={"verify_signature": False})["path"]
    assert path.startswith(f"org_{api.data['organization']['id']}/app_{a['id']}/uploads/") and path.endswith(".pdf")
    # The service-role key never leaves the server.
    assert "service-key" not in json.dumps(s)

    # A ticket only works for the user, organisation and assessment it was issued to.
    other = make_assessment(api, make_borrower(api, name="Other Co Pvt Ltd", pan="AAACO9876Q", gstin="27AAACO9876Q1Z5")["id"])
    assert api.post(f"/api/v1/assessments/{other['id']}/documents/complete", json={"ticket": s["ticket"]}).status_code == 403
    assert org_b["admin"].post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": s["ticket"]}).status_code == 404
    forged = jwt.encode({**jwt.decode(s["ticket"], options={"verify_signature": False}), "path": "org_999/x.pdf"}, "wrong",
                        algorithm="HS256")
    assert api.post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": forged}).json()["error"]["code"] \
        == "invalid_upload_ticket"

    r = api.post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": s["ticket"]})
    assert r.status_code == 201, r.text
    doc, job = r.json()["document"], r.json()["job"]
    assert job["status"] == "queued"
    # Confirming twice is idempotent (no duplicate document or job).
    r2 = api.post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": s["ticket"]})
    assert r2.status_code == 201 and r2.json()["document"]["id"] == doc["id"] and r2.json()["job"]["id"] == job["id"]
    assert len(api.get(f"/api/v1/assessments/{a['id']}/documents").json()["items"]) == 1

    assert _run_next(api, a["id"])["outcome"] == "completed"
    done = api.get(f"/api/v1/documents/{doc['id']}").json()
    assert done["processing_status"] == "completed" and done["metric_count"] > 0

    # Downloads: signed, short-lived, only after the organisation check.
    d = api.get(f"/api/v1/documents/{doc['id']}/file", follow_redirects=False)
    assert d.status_code == 307 and "download=statements.pdf" in d.headers["location"]
    assert org_b["admin"].get(f"/api/v1/documents/{doc['id']}/file", follow_redirects=False).status_code == 404


def test_signed_upload_rejects_bad_files(client, org_a, serverless, supabase):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    r = api.post(f"/api/v1/assessments/{a['id']}/documents/upload-url", json={"filename": "x.exe", "size": 10})
    assert r.status_code == 422 and r.json()["error"]["code"] == "unsupported_type"
    r = api.post(f"/api/v1/assessments/{a['id']}/documents/upload-url", json={"filename": "big.pdf", "size": 26 * 1024 * 1024})
    assert r.json()["error"]["code"] == "file_too_large"
    assert org_a["reviewer"].post(f"/api/v1/assessments/{a['id']}/documents/upload-url",
                                  json={"filename": "a.pdf", "size": 10}).status_code == 403
    # Content that does not match its extension is rejected *and* removed from the bucket.
    s = _signed_upload(api, supabase, a["id"], "fake.pdf", b"MZ\x90\x00 not a pdf" * 10)
    r = api.post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": s["ticket"]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "type_mismatch"
    assert not [p for p in supabase.objects if "/uploads/" in p]
    # A ticket whose object was never uploaded.
    t = api.post(f"/api/v1/assessments/{a['id']}/documents/upload-url", json={"filename": "a.csv", "size": 10}).json()["ticket"]
    assert api.post(f"/api/v1/assessments/{a['id']}/documents/complete", json={"ticket": t}).json()["error"]["code"] == "upload_missing"


def test_local_storage_reports_multipart_mode(client, org_a):
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    r = api.post(f"/api/v1/assessments/{a['id']}/documents/upload-url", json={"filename": "a.pdf", "size": 10})
    assert r.status_code == 200 and r.json()["mode"] == "multipart"


# ---------------------------------------------------------------------------------------------- browser OCR

@pytest.mark.parametrize("kind", ["image", "pdf"])
def test_scanned_documents_are_handed_to_browser_ocr(client, org_a, serverless, monkeypatch, kind):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OCR_PROVIDER", "none")  # like the Vercel bundle: no server OCR engine
    api = org_a["analyst"]
    a = make_assessment(api, make_borrower(api)["id"])
    name, data = ("scan.png", _png()) if kind == "image" else ("scan.pdf", _scanned_pdf())
    r = api.post(f"/api/v1/assessments/{a['id']}/documents", files={"file": (name, data)},
                 data={"category": "financial_statements"})
    assert r.status_code == 201, r.text
    doc_id = r.json()["document"]["id"]
    _drain(api, a["id"])
    doc = api.get(f"/api/v1/documents/{doc_id}").json()
    assert doc["processing_status"] == "awaiting_ocr" and doc["ocr_pending_pages"] == [1]
    assert api.get(f"/api/v1/assessments/{a['id']}").json()["status"] == "processing"  # still pending, not skipped

    # Only requested pages are accepted; reviewers cannot submit.
    bad = api.post(f"/api/v1/documents/{doc_id}/ocr", json={"pages": [{"page_number": 2, "text": "x"}]})
    assert bad.status_code == 422
    assert org_a["reviewer"].post(f"/api/v1/documents/{doc_id}/ocr", json={"pages": [{"page_number": 1, "text": "x"}]}).status_code == 403

    text = ("BALANCE SHEET AS AT 31 MARCH 2024 (Rs. in lakhs)\nParticulars  31.03.2024  31.03.2023\n"
            "Revenue from operations  4,250.00  3,900.00\nProfit after tax  310.00  280.00\n")
    r = api.post(f"/api/v1/documents/{doc_id}/ocr", json={"pages": [{"page_number": 1, "text": text, "confidence": 91}],
                                                        "engine": "tesseract.js"})
    assert r.status_code == 200, r.text
    assert api.post(f"/api/v1/documents/{doc_id}/ocr", json={"pages": [{"page_number": 1, "text": text}]}).status_code == 409
    _drain(api, a["id"])
    doc = api.get(f"/api/v1/documents/{doc_id}").json()
    assert doc["processing_status"] == "completed" and doc["ocr_used"] and doc["ocr_pending_pages"] == []
    assert doc["ocr_confidence"] == pytest.approx(0.91)
    ext = api.get(f"/api/v1/documents/{doc_id}/extraction?include_text=true").json()
    assert ext["pages"][0]["method"] == "ocr" and "Revenue from operations" in ext["pages"][0]["text"]
    assert ext["pages"][0]["page_number"] == 1  # OCR text stays linked to its source page


# ---------------------------------------------------------------------------------------------- accounts

def test_individual_registration_gets_personal_workspace(client):
    r = client.post("/api/v1/auth/register", json={"email": "solo@example.com", "full_name": "Asha Rao", "password": PASSWORD})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["role"] == "admin" and body["organization"]["name"] == "Asha's workspace"
    assert body["organization"]["is_demo"] is False
    api = Api(client, body["access_token"], body)
    client.cookies.clear()
    r2 = client.post("/api/v1/auth/register", json={"email": "solo2@example.com", "full_name": "Asha Rao", "password": PASSWORD})
    assert r2.json()["organization"]["id"] != body["organization"]["id"]  # never joins another tenant
    client.cookies.clear()
    assert api.get("/api/v1/assessments").json()["items"] == []
    assert api.get("/api/v1/borrowers").json()["items"] == []


def _seed_demo_org(client):
    from app.core.database import system_session
    from app.models import Company, Organization

    db = system_session()
    org = Organization(name="Meridian Demo Bank (Synthetic)", slug="meridian-demo", is_demo=True)
    db.add(org)
    db.flush()
    db.add(Company(organization_id=org.id, name="Synthetic Demo Co", industry="Textiles", business_type="Private Limited", is_synthetic=True))
    db.commit()
    oid = org.id
    db.close()
    return oid


def test_guest_demo_is_read_only(client, org_a):
    assert client.post("/api/v1/auth/guest").json()["error"]["code"] == "guest_unavailable"
    org_id = _seed_demo_org(client)
    r = client.post("/api/v1/auth/guest")
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "guest" and r.json()["organization"]["id"] == org_id
    client.cookies.clear()
    guest = Api(client, r.json()["access_token"], r.json())
    assert guest.get("/api/v1/auth/me").json()["permissions"] == []
    names = [c["name"] for c in guest.get("/api/v1/borrowers").json()["items"]]
    assert names == ["Synthetic Demo Co"]  # only the synthetic demo tenant, never Alpha Bank's data
    blocked = guest.post("/api/v1/borrowers", json={"name": "Nope Pvt Ltd"})
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "guest_read_only"
    assert guest.get("/api/v1/audit-logs").status_code == 403
    assert guest.get("/api/v1/users").status_code == 403
    assert guest.post("/api/v1/auth/logout").status_code == 200


def test_cron_sweep_requires_secret(client, monkeypatch):
    from app.core.config import settings

    assert client.get("/api/v1/system/cron/sweep").status_code == 404  # disabled without CRON_SECRET
    monkeypatch.setattr(settings, "CRON_SECRET", "s3cret-cron")
    assert client.get("/api/v1/system/cron/sweep", headers={"authorization": "Bearer nope"}).status_code == 404
    r = client.get("/api/v1/system/cron/sweep", headers={"authorization": "Bearer s3cret-cron"})
    assert r.status_code == 200 and r.json()["ok"] is True


# ---------------------------------------------------------------------------------------------- rate limiting

def test_postgres_token_bucket_is_atomic_under_concurrency(db_clean):
    from app.core.ratelimit import Bucket, PostgresBackend, parse_limit

    pg = PostgresBackend()
    bucket = [Bucket("ic:test:atomic", parse_limit("25/minute"), "test")]
    with ThreadPoolExecutor(max_workers=12) as pool:
        decisions = list(pool.map(lambda _: pg.check_sync(bucket), range(60)))
    assert sum(d.allowed for d in decisions) == 25
    denied = [d for d in decisions if not d.allowed]
    assert all(d.retry_after_s >= 1 for d in denied)


def test_postgres_multi_bucket_all_or_nothing(db_clean):
    from app.core.ratelimit import Bucket, PostgresBackend, parse_limit

    pg = PostgresBackend()
    small, big = Bucket("ic:t:small", parse_limit("2/minute"), "small"), Bucket("ic:t:big", parse_limit("100/minute"), "big")
    assert pg.check_sync([big, small]).allowed and pg.check_sync([small, big]).allowed
    d = pg.check_sync([small, big])
    assert not d.allowed and d.scope == "small"
    ok = pg.check_sync([Bucket("ic:t:big", parse_limit("100/minute"), "big")])
    assert ok.allowed and ok.remaining == 97  # the denied request did not consume from the big bucket


def test_login_lockout_uses_postgres(client, monkeypatch):
    from app.core.config import settings
    from app.core.security import login_throttle

    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "postgres")
    register(client, "lock@example.com", "Lock Org")
    for _ in range(5):
        r = client.post("/api/v1/auth/login", json={"email": "lock@example.com", "password": "wrong-password-1"})
        assert r.json()["error"]["code"] == "invalid_credentials"
    login_throttle._failures.clear()  # a different instance has no local memory: the lock must come from PostgreSQL
    r = client.post("/api/v1/auth/login", json={"email": "lock@example.com", "password": PASSWORD})
    assert r.status_code == 401 and r.json()["error"]["code"] == "login_locked"


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def two_serverless_instances(db_clean):
    env = {**os.environ, "RATE_LIMIT_ENABLED": "true", "RATE_LIMIT_BACKEND": "postgres", "RATE_LIMIT_USER": "10/minute",
           "RATE_LIMIT_ORG": "1000/minute", "RATE_LIMIT_IP": "8/minute", "RATE_LIMIT_AUTH": "4/minute",
           "RATE_LIMIT_PROCESSING_USER": "3/minute", "JOB_BACKEND": "serverless", "ENVIRONMENT": "development",
           "LOG_LEVEL": "WARNING", "DB_POOL_SIZE": "2", "DB_MAX_OVERFLOW": "2"}
    procs, urls = [], []
    for _ in range(2):
        port = _free_port()
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port),
                                       "--app-dir", BACKEND_DIR], env=env, cwd=BACKEND_DIR,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
        urls.append(f"http://127.0.0.1:{port}")
    try:
        for url in urls:
            for _ in range(150):
                try:
                    if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.2)
            else:
                pytest.fail(f"API instance {url} did not start")
        yield urls
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=10)


def _ip(n: int) -> dict:
    return {"x-forwarded-for": f"203.0.113.{n}"}


def test_postgres_limits_are_shared_across_instances(two_serverless_instances):
    a, b = two_serverless_instances
    r = httpx.post(f"{a}/api/v1/auth/register", headers=_ip(1), json={
        "email": "pg@instances.example", "full_name": "PG Limit", "password": PASSWORD})
    assert r.status_code == 201, r.text
    token = r.json()["access_token"]
    headers = {"authorization": f"Bearer {token}", **_ip(2)}

    with ThreadPoolExecutor(max_workers=16) as pool:
        codes = list(pool.map(lambda i: httpx.get(f"{(a, b)[i % 2]}/api/v1/auth/me", headers=headers, timeout=15).status_code,
                              range(30)))
    assert codes.count(200) == 10 and codes.count(429) == 20, codes
    limited = httpx.get(f"{b}/api/v1/auth/me", headers=headers)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
    assert limited.json()["error"]["details"]["scope"] == "requests per user"

    anon = [httpx.get(f"{(a, b)[i % 2]}/api/v1/borrowers", headers=_ip(3)).status_code for i in range(11)]
    assert anon.count(401) == 8 and anon.count(429) == 3, anon

    logins = [httpx.post(f"{(a, b)[i % 2]}/api/v1/auth/login", headers=_ip(5),
                         json={"email": "nobody@instances.example", "password": "wrong-password-1"}).status_code for i in range(6)]
    assert logins.count(401) == 4 and logins.count(429) == 2, logins

    # Expensive processing endpoints have a stricter per-user bucket (3/minute here).
    t2 = httpx.post(f"{b}/api/v1/auth/register", headers=_ip(6), json={
        "email": "proc@instances.example", "full_name": "Proc User", "password": PASSWORD}).json()["access_token"]
    proc = [httpx.post(f"{(a, b)[i % 2]}/api/v1/assessments/999999/jobs/run-next",
                       headers={"authorization": f"Bearer {t2}", **_ip(7)}).status_code for i in range(5)]
    assert proc.count(404) == 3 and proc.count(429) == 2, proc


def test_unconfigured_vercel_deployment_fails_closed(monkeypatch):
    from app.core import config

    monkeypatch.setattr(config, "ON_VERCEL", True)
    for var in ("JOB_BACKEND", "RATE_LIMIT_BACKEND", "COOKIE_SECURE"):
        monkeypatch.delenv(var, raising=False)
    s = config.Settings(SECRET_KEY="change-me", DATABASE_URL="postgresql://dev@localhost:5433/x",
                        STORAGE_BACKEND="supabase", SUPABASE_URL="", SUPABASE_SERVICE_ROLE_KEY="")
    missing = s.deployment_problems()
    assert len(missing) == 4 and all("=" not in m for m in missing)  # names only, never values
    ok = config.Settings(SECRET_KEY="x" * 40, DATABASE_URL="postgresql://app.ref:pw@aws-0-ap-south-1.pooler.supabase.com:6543/postgres",
                         STORAGE_BACKEND="supabase", SUPABASE_URL="https://ref.supabase.co", SUPABASE_SERVICE_ROLE_KEY="k")
    assert ok.deployment_problems() == [] and ok.prepared_statements is False
    assert ok.JOB_BACKEND == "serverless" and ok.RATE_LIMIT_BACKEND == "postgres" and ok.COOKIE_SECURE is True
