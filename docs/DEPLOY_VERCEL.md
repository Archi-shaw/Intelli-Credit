# Deploying Intelli-Credit on Vercel Hobby + Supabase Free

A free, Docker-free portfolio deployment: two Vercel projects from the same repository and one Supabase Free
project. No Redis, no Celery worker, no paid add-ons. The Docker Compose and Google Cloud files in this repository
are **not** used by this deployment.

```mermaid
flowchart LR
    B([Browser]) -->|"pages + /api/* (same origin)"| W["Vercel project: frontend<br/>Next.js 15 (frontend/)"]
    W -->|"external rewrite /api/*"| A["Vercel project: backend<br/>FastAPI function (backend/app/main.py)"]
    B -->|"signed upload / download URL<br/>(one object, short-lived)"| S[("Supabase Storage<br/>private bucket financial-documents")]
    A -->|"Supavisor pooler :6543<br/>role intellicredit_app (RLS enforced)"| P[("Supabase Postgres 16<br/>pgvector · 35+ tables · RLS")]
    A -->|service-role key, server-side only| S
    C(["Vercel Cron, daily"]) -->|"/api/v1/system/cron/sweep"| A
    B -. "Tesseract.js + PDF.js (scanned pages only)" .-> B
```

| Piece | Free service | Notes |
|---|---|---|
| Frontend | Vercel Hobby, project root `frontend/` | Next.js 15, built natively by Vercel. Proxies `/api/*` to the backend so the session cookie stays first-party. |
| API | Vercel Hobby, project root `backend/` | One Python function (`app/main.py`, FastAPI preset), max 300 s per request, ~95 MB bundle. |
| Database | Supabase Free | PostgreSQL + pgvector, the existing Alembic migrations, row-level security, a non-bypass application role. |
| Files | Supabase Storage (same project) | Private bucket; uploads and downloads use per-object signed URLs. |
| Background work | PostgreSQL `processing_jobs` table | Advanced by the browser and a daily Vercel Cron. No worker process. |
| Rate limiting | PostgreSQL `rate_limit_buckets` + `ic_rate_limit_take()` | Atomic across function instances. No Redis. |

## What changes on Vercel (and why)

| Existing component | On Vercel | Reason |
|---|---|---|
| Celery + Redis workers | `JOB_BACKEND=serverless`: jobs stay `queued` in PostgreSQL; `POST /assessments/{id}/jobs/run-next` runs the oldest runnable job *inside that request* and the open assessment page keeps calling it while work is pending. Claims are an atomic `UPDATE … WHERE status IN (queued, retrying) OR lease expired` with a 280 s lease, so a timed-out invocation is retried (max 3 attempts) and two tabs never run the same job. Each step is idempotent (a document's outputs are rebuilt from scratch; CAM files are replaced). | Functions stop when the response ends: no detached threads, no worker loops. |
| Long requests through the proxy | The job endpoints stream a space every 15 s before the JSON result. | Vercel external rewrites need a first byte within 120 s. |
| Redis rate limiter + login lockout | `RATE_LIMIT_BACKEND=postgres`: the same all-or-nothing token buckets, evaluated in one SQL call with row locks in sorted key order and the database clock. Per IP (public routes), stricter per IP for login/registration/guest, per user, per organisation, and tighter per-user/org buckets for AI and processing endpoints; HTTP 429 with `Retry-After`. | In-memory counters do not work across instances. Cost: one short statement per rate-limited request (health checks and CORS preflights are exempt); stale rows are pruned by the daily cron. |
| Local private storage | `STORAGE_BACKEND=supabase`: browser → signed upload URL → bucket; API confirms with a signed ticket, re-reads the object, validates magic bytes (deleting anything invalid) and records it. Downloads (originals and CAM PDF/DOCX) are `307` redirects to a 120 s signed URL issued after the organisation check. | Vercel request/response bodies are capped at 4.5 MB; the filesystem is ephemeral. |
| RapidOCR / Tesseract (scanned pages) | `CLIENT_OCR_ENABLED=true`: the first pass marks scanned pages `awaiting_ocr`; the browser renders them with PDF.js, recognises them with Tesseract.js and posts the text per page; the normal pipeline re-runs with the text linked to its page numbers. Digital PDF, DOCX, XLSX and CSV extraction is unchanged and server-side. | OpenCV + ONNX Runtime alone exceed what fits next to the rest of the stack in the 500 MB bundle. |
| LightGBM challenger | Scored by a pure-Python reader of the same `model.txt` (TreeSHAP included), verified identical to LightGBM in `tests/test_challenger_textmodel.py`. | Vercel's runtime lacks `libgomp.so.1`, which the LightGBM wheel needs. |
| matplotlib (fonts only) | DejaVu Sans is bundled in `backend/reporting/fonts`. | Saves ~50 MB. |

Runtime dependencies are in `backend/requirements.txt` (what Vercel installs, ~227 MB before Vercel's dependency
optimisation, 95 MB function). Celery, Redis, Uvicorn, server OCR, scikit-learn, LightGBM, matplotlib and pytest are
in `backend/requirements-dev.txt`.

`GET /health/runtime` on the backend renders and parses a PDF, writes a DOCX, parses CSV and scores the challenger
inside the deployed function — use it after every deploy.

## Step 1 — Supabase Free project

1. Sign in at <https://supabase.com/dashboard> and create a project on the **Free** plan. Choose the region
   **South Asia (Mumbai) / ap-south-1** (the Vercel functions run in `bom1`, see `backend/vercel.json`; if you pick
   another region, change `regions` in both `vercel.json` files to the nearest Vercel region). Save the database
   password in your password manager.
2. **Connection strings** — *Connect* button at the top of the project:
   - **Session pooler** (port **5432**, user `postgres.<project-ref>`): used from your computer for migrations and
     seeding. The direct `db.<ref>.supabase.co` host is IPv6-only on the free plan.
   - **Transaction pooler** (port **6543**): used by the Vercel function. Prepared statements are disabled
     automatically for port 6543.
3. **API keys** — *Project Settings → API Keys*: copy the project URL (`https://<ref>.supabase.co`) and a
   **secret** key (`sb_secret_…`) or the legacy **service_role** key. It stays server-side only.
4. Recommended: *Project Settings → Data API* → remove `public` from the exposed schemas (or disable the Data API).
   The app never uses it; migration 0003 additionally revokes every privilege of `anon`/`authenticated` on the
   `public` schema.

## Step 2 — Migrate, create the application role, set up storage, seed (from your computer, no Docker)

Python 3.12 is required locally.

```bash
cd backend && python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

Create `backend/.env` (git-ignored; never commit it) with your values:

```dotenv
# Owner connection for migrations, role management and seeding (Session pooler, port 5432)
MIGRATION_DATABASE_URL=postgresql://postgres.<ref>:<db-password>@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require
# The application role the API uses (row-level security enforced). Pick a new strong password.
DB_APP_ROLE=intellicredit_app
APP_DB_PASSWORD=<new-strong-app-role-password>
DATABASE_URL=postgresql://intellicredit_app.<ref>:<new-strong-app-role-password>@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require
STORAGE_BACKEND=supabase
SUPABASE_URL=https://<ref>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=<secret-or-service-role-key>
DEMO_PASSWORD=<a-private-password-for-the-seeded-demo-users>
```

```bash
cd backend && .venv/bin/alembic upgrade head
```

```bash
cd backend && .venv/bin/python -m app.cli create-app-role
```

```bash
cd backend && .venv/bin/python -m app.cli setup-storage
```

```bash
cd backend && .venv/bin/python -m app.cli seed
```

```bash
cd backend && .venv/bin/python -m app.cli verify-deployment
```

- `alembic upgrade head` creates the 35 application tables, `pgvector`, the RLS policies and append-only triggers
  (0001–0002, unchanged) and migration 0003 (job leases, rate-limit buckets, Supabase hardening).
- `create-app-role` creates `intellicredit_app` — `NOSUPERUSER NOBYPASSRLS`, DML only — so organisation isolation
  is enforced by PostgreSQL itself, not only by the API.
- `setup-storage` creates (or re-locks) the **private** bucket `financial-documents` with a 25 MB per-file limit and
  an allow-list of document MIME types, then round-trips a probe file (upload, download, signed URL, delete).
- `seed` creates the synthetic demo organisations and pushes the three synthetic borrower cases through the real
  pipeline, storing their files in the bucket. Demo data lives only in the demo organisations; new registrations
  get their own empty workspace.
- When you are done, rename `backend/.env` (for example to `backend/.env.supabase`, still git-ignored) so local
  development and tests keep using your local database instead of Supabase.
- `verify-deployment` connects as the application role and checks: no superuser/BYPASSRLS, migration head,
  pgvector, forced RLS, zero tenant rows visible without a tenant context, zero Data API grants, the rate-limit
  function and the bucket.

## Step 3 — Backend project on Vercel (root `backend/`)

1. <https://vercel.com/new> → *Import Git Repository* → connect GitHub if asked → choose **Intelli-Credit**.
2. **Root Directory:** `backend`. Framework preset: **FastAPI** (also pinned in `backend/vercel.json`).
   Build/install commands: leave the defaults.
3. **Environment Variables** (Production):

   | Name | Value |
   |---|---|
   | `ENVIRONMENT` | `production` |
   | `JWT_SECRET` | output of `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` |
   | `DATABASE_URL` | `postgresql://intellicredit_app.<ref>:<app-role-password>@aws-0-ap-south-1.pooler.supabase.com:6543/postgres?sslmode=require` (**Transaction** pooler) |
   | `SUPABASE_URL` | `https://<ref>.supabase.co` |
   | `SUPABASE_SERVICE_ROLE_KEY` | the secret / service_role key |
   | `FRONTEND_ORIGIN` | the frontend URL, e.g. `https://intelli-credit-web.vercel.app` |
   | `CORS_ORIGINS` | the same frontend URL (replaces the localhost defaults) |
   | `ALLOW_REGISTRATION` | `true` |
   | `CRON_SECRET` | another random string (Vercel Cron sends it to the sweep endpoint) |
   | `SUPABASE_STORAGE_BUCKET` | `financial-documents` (default; set only if you renamed it) |
   | `SUPABASE_ANON_KEY` | optional: the publishable/anon key, sent as `apikey` on browser uploads |

   Optional integrations stay off unless you add **both** the provider switch and its key:
   `LLM_PROVIDER=anthropic` + `ANTHROPIC_API_KEY`, `EMBEDDING_PROVIDER=voyage` + `VOYAGE_API_KEY`,
   `SEARCH_PROVIDER=tavily|brave|serpapi` + `TAVILY_API_KEY` / `BRAVE_API_KEY` / `SERPAPI_API_KEY`. These providers
   bill your own accounts.

   Set automatically on Vercel (override only if needed): `JOB_BACKEND=serverless`, `RATE_LIMIT_BACKEND=postgres`,
   `STORAGE_BACKEND=supabase`, `COOKIE_SECURE=true`, `DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=3`.
4. **Deploy.** Until the four required settings exist, every route except `/health` answers
   `503 deployment_not_configured` and `/health` lists what is missing (names only).
5. Check `https://<backend>.vercel.app/ready` (database, migrations `0003`, storage) and
   `https://<backend>.vercel.app/health/runtime`.

## Step 4 — Frontend project on Vercel (root `frontend/`)

1. <https://vercel.com/new> → import the **same** repository again.
2. **Root Directory:** `frontend`. Framework preset: **Next.js** (pinned in `frontend/vercel.json`).
3. Environment variable: `NEXT_PUBLIC_API_BASE_URL` = the backend URL from step 3 (no trailing slash). It is only a
   URL — never put secrets in `NEXT_PUBLIC_` variables.
4. Deploy. If the backend URL changes later, update the variable and **redeploy** the frontend (it is read at
   build time).
5. If you deployed the backend before knowing the frontend URL, set `FRONTEND_ORIGIN`/`CORS_ORIGINS` on the backend
   now and redeploy the backend.

> Already created with the CLI? The projects `intelli-credit-api` (backend) and `intelli-credit-web` (frontend)
> exist in the Hobby account. To get automatic deploys on push, open each project → *Settings → Git* → connect the
> repository, then *Settings → Build and Deployment → Root Directory* = `backend` / `frontend`.

## Step 5 — Test the deployment

| Check | How |
|---|---|
| API up, configured | `/health` has no `missing` list; `/ready` → `ready`, migrations `0003`, storage `ok` |
| Runtime stack | `/health/runtime` → `ok: true` |
| Guest demo | Frontend `/welcome` → *Explore the synthetic demo* → read-only synthetic data; writes return 403 |
| Registration | *Create account* without an organisation → empty personal workspace |
| Full workflow | New borrower → assessment → upload the three files from `data/synthetic/healthy/` → processing completes → reconciliation → risk → recommendation → CAM → download PDF and DOCX |
| Scanned documents | Upload `frontend/e2e/fixtures/scanned_profit_and_loss.pdf` → "Reading scanned pages in your browser" → extraction completes with OCR text on page 1 |
| Isolation | A second account cannot open the first account's assessment URL (404) |
| Database role | `python -m app.cli verify-deployment` (step 2) |
| Rate limiting | ~25 rapid wrong logins from one IP → 429 with `Retry-After` |

The automated suites (backend pytest, Vitest, Playwright) run locally against PostgreSQL; the serverless behaviour
(queue, leases, PostgreSQL limits across two API processes, signed uploads, browser OCR) is covered by
`backend/tests/test_serverless.py` and `frontend/e2e/ocr.spec.ts`.

## Free-tier limits and behaviour

Checked 2026-12-02 against the official pages; re-check before relying on them.

| Limit | Value | Effect here |
|---|---|---|
| Vercel Hobby function duration | 300 s max | One job step per request; 280 s lease. A single very large scanned/long PDF could exceed it → the job is retried, then marked failed with a clear error. Split very large files. |
| Vercel request / response body | 4.5 MB | Files never pass through the function (signed URLs). |
| Vercel Python bundle | 500 MB uncompressed | Runtime set ≈ 227 MB; function 95 MB after Vercel's optimisation. |
| Vercel Hobby cron | once per day | Daily sweep at 03:00 UTC finishes jobs abandoned by closed tabs and prunes limiter rows. |
| Vercel Hobby usage | free allowance, commercial use not allowed | Portfolio use only. If you exceed Hobby limits Vercel pauses the project; it does not bill a Hobby account. |
| Supabase Free database | 500 MB | Document text, chunks and metrics are stored; keep demo volumes small. |
| Supabase Free storage | 1 GB, 50 MB max file (app limit 25 MB) | Delete old assessments to reclaim space. |
| Supabase Free egress | 5 GB / month | Downloads and OCR fetches count. |
| Supabase Free pausing | paused after 1 week without activity | The daily cron touches the database, which normally keeps it active; if it still pauses, *Restore* it in the dashboard (data is kept). While paused, `/ready` reports a database error and the UI shows an error. |
| Cold starts | ≈ 5 s first request, < 0.5 s warm | Measured on the deployed function. |
| Database connections | pool of 2 (+3 overflow) per function instance via Supavisor | Supavisor multiplexes instances onto few PostgreSQL connections. |
| Browser OCR | a few seconds per page, first use downloads ~10 MB of Tesseract assets from jsDelivr | Max 40 scanned pages per document. |

Nothing in this setup enables billing: no paid add-ons, no Vercel Queues/Blob/Marketplace products, no custom
domain. If a free quota is exhausted, the provider pauses or rejects requests; upgrade only by your own choice.

## Data you should and should not upload

This is a free-tier, non-production portfolio deployment. Use the synthetic documents in `data/synthetic/` or your
own synthetic/redacted files. **Do not upload real customers' financial records.**
