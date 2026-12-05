"""Environment-driven application settings.

Every secret and external integration is configured through environment variables
(or a local ``.env`` file). Missing credentials never prevent the app from starting;
the affected integration simply reports itself as "not configured".
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = BACKEND_DIR.parent
# Vercel sets VERCEL=1 in builds and functions. Serverless-safe defaults are applied there (see _serverless_defaults).
ON_VERCEL = os.environ.get("VERCEL") == "1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(REPO_DIR / ".env"), str(BACKEND_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Core ---
    APP_NAME: str = "Intelli-Credit"
    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    # JWT signing key. JWT_SECRET is accepted as an alias (the name used in the Vercel deployment guide).
    SECRET_KEY: str = Field(default="change-me-in-production-please-use-a-long-random-string",
                            validation_alias=AliasChoices("SECRET_KEY", "JWT_SECRET"))
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 8
    ALLOW_REGISTRATION: bool = False
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"
    # The deployed frontend origin (e.g. https://intelli-credit.vercel.app); added to CORS_ORIGINS.
    FRONTEND_ORIGIN: str = ""
    # Guest access to the synthetic demo organisation (read-only "guest" role, no password).
    GUEST_DEMO_ENABLED: bool = True
    GUEST_SESSION_MINUTES: int = 120
    COOKIE_SECURE: bool = False
    COOKIE_NAME: str = "ic_session"
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: Literal["json", "text"] = "json"
    # --- Rate limiting (see app/core/ratelimit.py) ---
    RATE_LIMIT_ENABLED: bool = True
    # redis/postgres = shared across API instances; memory = per process (single instance / tests only)
    RATE_LIMIT_BACKEND: Literal["redis", "postgres", "memory"] = "redis"
    RATE_LIMIT_REDIS_URL: str = ""  # defaults to REDIS_URL
    RATE_LIMIT_KEY_PREFIX: str = "ic:rl"
    RATE_LIMIT_FAIL_MODE: Literal["local", "open", "closed"] = "local"  # behaviour while the shared store is unreachable
    RATE_LIMIT_BREAKER_SECONDS: int = 5
    RATE_LIMIT_REDIS_TIMEOUT_MS: int = 300  # slower store replies count as an outage (fail mode applies)
    # Limits as "N/period" (period: second, minute, hour, day; e.g. "20/10minute").
    RATE_LIMIT_IP: str = ""  # unauthenticated requests per IP (default: RATE_LIMIT_PER_MINUTE/minute)
    RATE_LIMIT_AUTH: str = ""  # login/registration per IP (default: AUTH_RATE_LIMIT_PER_MINUTE/minute)
    RATE_LIMIT_USER: str = "600/minute"
    RATE_LIMIT_ORG: str = "3000/minute"
    RATE_LIMIT_AI_USER: str = "20/minute"
    RATE_LIMIT_AI_ORG: str = "100/minute"
    RATE_LIMIT_PROCESSING_USER: str = "60/minute"
    RATE_LIMIT_PROCESSING_ORG: str = "300/minute"
    RATE_LIMIT_PER_MINUTE: int = 300  # legacy default for RATE_LIMIT_IP
    # Reverse proxies whose X-Forwarded-For header is trusted (the Next.js frontend proxies /api).
    TRUSTED_PROXIES: str = "127.0.0.1/32,::1/128"
    AUTH_RATE_LIMIT_PER_MINUTE: int = 20  # legacy default for RATE_LIMIT_AUTH

    # --- Database / cache ---
    DATABASE_URL: str = "postgresql+psycopg://intelli:intelli_dev_pw@localhost:5433/intellicredit"
    # Owner/superuser connection used only for migrations and role management. Defaults to DATABASE_URL.
    MIGRATION_DATABASE_URL: str = ""
    # Non-superuser role the API/worker should connect as so PostgreSQL row-level security applies.
    DB_APP_ROLE: str = "intellicredit_app"
    APP_DB_PASSWORD: str = ""  # used only by `python -m app.cli create-app-role`
    REDIS_URL: str = "redis://localhost:6380/0"
    # Connection pool per process. Serverless functions keep it small: each Vercel instance holds its own pool, and
    # Supabase's pooler multiplexes them. DB_POOL_SIZE=0 disables pooling entirely (NullPool).
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_RECYCLE_SECONDS: int = 300
    # Server-side prepared statements must be off behind a transaction-mode pooler (Supabase/Supavisor port 6543,
    # PgBouncer). "auto" disables them when the URL points at port 6543 or a *.pooler.supabase.com host.
    DB_PREPARED_STATEMENTS: Literal["auto", "on", "off"] = "auto"

    # --- Background jobs ---
    #   celery     Redis-backed Celery worker (Docker / VM deployments)
    #   thread     in-process thread pool (local development)
    #   sync       inline after commit (tests, CLI seeding)
    #   serverless jobs stay queued in PostgreSQL; clients advance them with POST /jobs/{id}/run (Vercel)
    JOB_BACKEND: Literal["celery", "thread", "sync", "serverless"] = "thread"
    JOB_MAX_ATTEMPTS: int = 3
    JOB_THREAD_WORKERS: int = 2
    JOB_STALE_MINUTES: int = 30  # running jobs older than this are re-queued on startup
    JOB_LEASE_SECONDS: int = 280  # serverless: a claimed job is re-claimable after this (Vercel Hobby max is 300 s)
    CRON_SECRET: str = ""  # Vercel Cron sends "Authorization: Bearer <CRON_SECRET>" to the sweep endpoint

    # --- Storage: "local" (private directory) or "supabase" (private Supabase Storage bucket) ---
    STORAGE_BACKEND: Literal["local", "supabase"] = "local"
    STORAGE_DIR: str = str(BACKEND_DIR / "storage")
    MAX_UPLOAD_MB: int = 25
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""  # server-side only; never sent to the browser
    SUPABASE_ANON_KEY: str = ""  # optional public key, sent as `apikey` on browser uploads to signed URLs
    SUPABASE_STORAGE_BUCKET: str = "financial-documents"
    SIGNED_URL_TTL_SECONDS: int = 120  # lifetime of signed download links
    UPLOAD_TICKET_MINUTES: int = 30  # how long a signed upload may take before it must be confirmed

    # --- LLM provider ---
    LLM_PROVIDER: Literal["anthropic", "none"] = "none"
    LLM_API_KEY: str = Field(default="", validation_alias=AliasChoices("LLM_API_KEY", "ANTHROPIC_API_KEY"))
    LLM_MODEL: str = "claude-opus-5-5"
    LLM_EFFORT: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    LLM_TIMEOUT_SECONDS: float = 90.0

    # --- Embeddings ---
    EMBEDDING_PROVIDER: Literal["local-hash", "voyage", "sentence-transformers"] = "local-hash"
    EMBEDDING_MODEL: str = "hash-384"
    EMBEDDING_API_KEY: str = Field(default="", validation_alias=AliasChoices("EMBEDDING_API_KEY", "VOYAGE_API_KEY"))

    # --- Research / search provider ---
    SEARCH_PROVIDER: Literal["none", "tavily", "brave", "serpapi"] = "none"
    SEARCH_API_KEY: str = ""
    SEARCH_MAX_RESULTS: int = 6
    # Per-provider keys (each can be connection-tested independently; SEARCH_API_KEY is used for the active
    # SEARCH_PROVIDER when its specific key is blank).
    TAVILY_API_KEY: str = ""
    BRAVE_API_KEY: str = ""
    SERPAPI_API_KEY: str = ""

    # --- OCR ---
    OCR_PROVIDER: Literal["auto", "tesseract", "rapidocr", "none"] = "auto"
    OCR_LANG: str = "eng"
    # When no server OCR engine is installed (Vercel bundle), scanned pages are handed to the browser
    # (PDF.js + Tesseract.js) instead of being skipped; results come back through POST /documents/{id}/ocr.
    CLIENT_OCR_ENABLED: bool = True

    # --- Databricks (optional authorised dataset connector) ---
    DATABRICKS_HOST: str = ""
    DATABRICKS_TOKEN: str = ""
    DATABRICKS_WAREHOUSE_ID: str = ""

    # --- ML challenger (experimental; never used for decisions while trained on synthetic labels) ---
    CHALLENGER_ENABLED: bool = True
    CHALLENGER_MODEL_DIR: str = str(BACKEND_DIR / "models" / "challenger")
    CHALLENGER_MODEL_VERSION: str = ""  # blank = the version named in <CHALLENGER_MODEL_DIR>/LATEST

    # --- Demo ---
    DEMO_MODE: bool = True
    SYNTHETIC_DATA_DIR: str = str(REPO_DIR / "data" / "synthetic")

    @model_validator(mode="before")
    @classmethod
    def _serverless_defaults(cls, data):
        """On Vercel, default to the serverless-compatible backends unless a value is set explicitly."""
        if not ON_VERCEL or not isinstance(data, dict):
            return data
        present = {k.upper() for k in data} | set(os.environ)
        for key, value in {"JOB_BACKEND": "serverless", "RATE_LIMIT_BACKEND": "postgres", "STORAGE_BACKEND": "supabase",
                           "DB_POOL_SIZE": 2, "DB_MAX_OVERFLOW": 3, "STORAGE_DIR": "/tmp/intellicredit-storage",
                           "TRUSTED_PROXIES": "", "COOKIE_SECURE": True}.items():
            if key not in present:
                data[key] = value
        return data

    @field_validator("STORAGE_DIR", "SYNTHETIC_DATA_DIR", "CHALLENGER_MODEL_DIR", mode="before")
    @classmethod
    def _resolve_dir(cls, v, info):
        """Blank means the default location; relative paths are anchored at the repository root."""
        defaults = {"STORAGE_DIR": BACKEND_DIR / "storage", "SYNTHETIC_DATA_DIR": REPO_DIR / "data" / "synthetic",
                    "CHALLENGER_MODEL_DIR": BACKEND_DIR / "models" / "challenger"}
        if v is None or not str(v).strip():
            return str(defaults[info.field_name])
        p = Path(str(v).strip()).expanduser()
        return str(p if p.is_absolute() else (REPO_DIR / p).resolve())

    @field_validator("DATABASE_URL", "MIGRATION_DATABASE_URL")
    @classmethod
    def _normalise_db_url(cls, v: str) -> str:
        # Accept plain postgres URLs and route them through psycopg 3.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+psycopg://" + v[len("postgresql://"):]
        return v

    def production_problems(self) -> list[str]:
        """Settings that must not be left at development defaults in production."""
        problems = []
        if self.ENVIRONMENT == "production":
            if self.SECRET_KEY.startswith("change-me") or len(self.SECRET_KEY) < 32:
                problems.append("SECRET_KEY must be set to a random string of at least 32 characters.")
            if not self.COOKIE_SECURE:
                problems.append("COOKIE_SECURE must be true in production (HTTPS only cookies).")
            if "intelli_dev_pw" in self.DATABASE_URL:
                problems.append("DATABASE_URL still uses the development password.")
            if "*" in self.cors_origin_list:
                problems.append("CORS_ORIGINS must list explicit origins; '*' is not allowed with credentials.")
            if self.STORAGE_BACKEND == "supabase" and not (self.SUPABASE_URL and self.SUPABASE_SERVICE_ROLE_KEY):
                problems.append("STORAGE_BACKEND=supabase requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.")
            if self.JOB_BACKEND in ("thread", "celery") and ON_VERCEL:
                problems.append("JOB_BACKEND must be 'serverless' on Vercel (no background threads or workers).")
            if self.RATE_LIMIT_BACKEND == "memory" and ON_VERCEL:
                problems.append("RATE_LIMIT_BACKEND=memory is per instance; use 'postgres' on Vercel.")
        return problems

    def deployment_problems(self) -> list[str]:
        """Settings missing on a Vercel deployment (names only, never values). Until they are fixed every API route
        except the health check answers 503, so a half-configured deployment can never run on development defaults."""
        if not ON_VERCEL:
            return []
        problems = []
        if self.SECRET_KEY.startswith("change-me") or len(self.SECRET_KEY) < 32:
            problems.append("JWT_SECRET (or SECRET_KEY): set a random string of at least 32 characters")
        if "localhost" in self.DATABASE_URL or "127.0.0.1" in self.DATABASE_URL or "intelli_dev_pw" in self.DATABASE_URL:
            problems.append("DATABASE_URL: set the Supabase pooler URL for the application role")
        if self.STORAGE_BACKEND == "supabase" and not self.SUPABASE_URL:
            problems.append("SUPABASE_URL")
        if self.STORAGE_BACKEND == "supabase" and not self.SUPABASE_SERVICE_ROLE_KEY:
            problems.append("SUPABASE_SERVICE_ROLE_KEY")
        return problems

    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in (self.CORS_ORIGINS + "," + self.FRONTEND_ORIGIN).split(",") if o.strip()]
        return list(dict.fromkeys(origins))

    @property
    def on_vercel(self) -> bool:
        return ON_VERCEL

    @property
    def prepared_statements(self) -> bool:
        if self.DB_PREPARED_STATEMENTS != "auto":
            return self.DB_PREPARED_STATEMENTS == "on"
        url = self.DATABASE_URL
        return not (":6543/" in url or ".pooler.supabase.com" in url)

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024

    @property
    def migration_url(self) -> str:
        return self.MIGRATION_DATABASE_URL or self.DATABASE_URL

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
