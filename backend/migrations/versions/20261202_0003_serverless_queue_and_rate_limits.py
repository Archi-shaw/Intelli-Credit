"""Serverless deployment support (Vercel + Supabase).

* ``processing_jobs``: stage, idempotency key and a lease (claimed_by / lease_expires_at) so stateless function
  invocations can claim a job atomically and re-claim it if an invocation dies mid-run.
* ``uploaded_documents.ocr_pending_pages``: scanned pages waiting for browser-side OCR (no OCR engine fits in the
  Vercel Python bundle).
* ``rate_limit_buckets`` + ``ic_rate_limit_take()``: an atomic multi-bucket token bucket evaluated inside PostgreSQL,
  so request limits hold across any number of function instances without Redis.
* Supabase hardening: Supabase exposes the ``public`` schema through its Data API to the ``anon`` and
  ``authenticated`` roles. This application never uses the Data API, so those roles lose every privilege on it
  (tables such as ``users`` have no row-level security and must not be reachable with the public anon key).
  The block is a no-op on plain PostgreSQL.

Revision ID: 0003
Revises: 0002
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TAKE_FN = """
CREATE OR REPLACE FUNCTION ic_rate_limit_take(p_keys text[], p_caps double precision[], p_rates double precision[],
                                              p_cost double precision)
RETURNS TABLE(allowed boolean, retry_ms bigint, deny_idx integer, min_remaining integer, min_idx integer)
LANGUAGE plpgsql AS $$
-- Token buckets: p_caps = capacity, p_rates = refill tokens per millisecond. All buckets are refilled and checked;
-- tokens are consumed from every bucket only if every bucket can pay (all-or-nothing). Rows are locked in the order
-- given (callers pass keys sorted) so concurrent calls cannot deadlock. Uses the database clock, so function
-- instances need no clock agreement. p_cost = 0 peeks without consuming.
DECLARE
    n integer := coalesce(array_length(p_keys, 1), 0);
    now_ts timestamptz := clock_timestamp();
    tk double precision[] := '{}';
    cur double precision;
    ts timestamptz;
    wait double precision;
    ok boolean := true;
    r_ms double precision := 0;
    d_idx integer := 0;
    m_rem integer := -1;
    m_idx integer := 1;
    rem integer;
    i integer;
BEGIN
    INSERT INTO rate_limit_buckets AS b (key, tokens, updated_at)
        SELECT u.k, u.c, now_ts FROM unnest(p_keys, p_caps) AS u(k, c)
        ON CONFLICT (key) DO NOTHING;
    FOR i IN 1..n LOOP
        SELECT b.tokens, b.updated_at INTO cur, ts FROM rate_limit_buckets b WHERE b.key = p_keys[i] FOR UPDATE;
        cur := least(p_caps[i], cur + greatest(0, extract(epoch FROM (now_ts - ts)) * 1000) * p_rates[i]);
        tk := tk || cur;
        IF cur < p_cost THEN
            ok := false;
            wait := ceil((p_cost - cur) / p_rates[i]);
            IF wait > r_ms THEN
                r_ms := wait;
                d_idx := i;
            END IF;
        END IF;
    END LOOP;
    FOR i IN 1..n LOOP
        cur := tk[i];
        IF ok THEN
            cur := cur - p_cost;
        END IF;
        UPDATE rate_limit_buckets SET tokens = cur, updated_at = now_ts WHERE key = p_keys[i];
        rem := floor(cur);
        IF m_rem < 0 OR rem < m_rem THEN
            m_rem := rem;
            m_idx := i;
        END IF;
    END LOOP;
    RETURN QUERY SELECT ok, r_ms::bigint, d_idx, greatest(m_rem, 0), m_idx;
END $$;
"""

SUPABASE_HARDENING = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated';
        EXECUTE 'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated';
        EXECUTE 'REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM anon, authenticated';
        EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated';
        EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated';
        EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.add_column("processing_jobs", sa.Column("stage", sa.String(40)))
    op.add_column("processing_jobs", sa.Column("idempotency_key", sa.String(200)))
    op.add_column("processing_jobs", sa.Column("claimed_by", sa.String(100)))
    op.add_column("processing_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.create_index("uq_job_org_idempotency", "processing_jobs", ["organization_id", "idempotency_key"], unique=True,
                    postgresql_where=sa.text("idempotency_key IS NOT NULL"))
    op.create_index("ix_job_status_created", "processing_jobs", ["status", "created_at"])
    op.add_column("uploaded_documents", sa.Column("ocr_pending_pages", postgresql.JSONB()))

    op.create_table(
        "rate_limit_buckets",
        sa.Column("key", sa.String(200), primary_key=True),
        sa.Column("tokens", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_rate_limit_buckets_updated_at", "rate_limit_buckets", ["updated_at"])
    op.execute(TAKE_FN)
    op.execute("REVOKE EXECUTE ON FUNCTION ic_rate_limit_take(text[], double precision[], double precision[], "
               "double precision) FROM PUBLIC")
    op.execute(SUPABASE_HARDENING)


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS ic_rate_limit_take(text[], double precision[], double precision[], double precision)")
    op.drop_index("ix_rate_limit_buckets_updated_at", table_name="rate_limit_buckets")
    op.drop_table("rate_limit_buckets")
    op.drop_column("uploaded_documents", "ocr_pending_pages")
    op.drop_index("ix_job_status_created", table_name="processing_jobs")
    op.drop_index("uq_job_org_idempotency", table_name="processing_jobs")
    for col in ("lease_expires_at", "claimed_by", "idempotency_key", "stage"):
        op.drop_column("processing_jobs", col)
