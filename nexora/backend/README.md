# Nexora Backend (Python FastAPI)

**Your Knowledge. Beyond Limits.**

This directory holds the **Python FastAPI** backend for Nexora. Google AI Studio runs the React + Vite + TypeScript frontend in Node.js and cannot execute Python directly, so this backend is developed, tested, and run independently (locally via Python 3.12 venv on Windows/macOS/Linux, via Docker Compose, and in GitHub Actions CI, and deployed separately as a container or PaaS service).

> **Current status: Phases 4–16 & Phase 17 M1–M5 implemented; Phase 17 M6 verification is `NOT READY` (external checks pending).** Alembic head is `20261222_0006` (six migrations `0001`–`0006`, no `0007`), covering identity/workspaces/RBAC/invitations, Cloudflare R2 upload lifecycle, ingestion leases & recovery, Knowledge Graph provenance, durable R2 orphan-deletion outbox, and distributed PostgreSQL rate limiting. `RAG_MIN_SIMILARITY_SCORE` stays `0.35`. Live Neon, Clerk, R2, Gemini calls, and `pytest`/`ruff`/`alembic`/`pip-audit` have **not** been executed in this container—see [`../docs/M6_VERIFICATION_REPORT.md`](../docs/M6_VERIFICATION_REPORT.md) for the exact external-runner verification plan.

## Database Migrations (Windows PowerShell — run once Neon credentials are set)

```powershell
# Inspect current migration history (no database required)
alembic history

# Apply all migrations to Neon PostgreSQL (uses DATABASE_URL_DIRECT from backend/.env)
alembic upgrade head

# Verify applied revision
alembic current

# Roll back one revision if needed (WARNING: drops tables created by that revision)
alembic downgrade -1
```

## Run and Test Locally (Windows PowerShell)

Run every command below from the `backend/` folder after activating `.venv`:

```powershell
# Start FastAPI dev server on http://localhost:8000
uvicorn app.main:app --reload --port 8000

# Verify endpoints in a second PowerShell window
Invoke-RestMethod http://localhost:8000/api/v1/health/live
Invoke-RestMethod http://localhost:8000/api/v1/health
# Expect HTTP 503 until DB connects AND Clerk/R2/Gemini env vars pass presence checks
# (note: /ready runs live SELECT 1 only for PostgreSQL; verify Clerk/R2/Gemini separately):
Invoke-WebRequest http://localhost:8000/api/v1/health/ready -SkipHttpErrorCheck | Select-Object StatusCode, Content

# Interactive OpenAPI docs
# Open http://localhost:8000/docs in your browser

# Run automated tests and linter
pytest
ruff check .
```

## Windows PowerShell Setup Commands

Run every command below from the `backend/` folder:

```powershell
# 1. Create a Python 3.12+ virtual environment
python -m venv .venv

# 2. Activate the virtual environment
.\.venv\Scripts\Activate.ps1

# 3. Upgrade pip and install dependencies
python -m pip install --upgrade pip
pip install -r requirements-dev.txt

# 4. Copy the environment template (then fill in your real keys locally)
Copy-Item .env.example .env
```

If PowerShell blocks `Activate.ps1`, run this once for your current user:

```powershell
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
```

## Verified External Service Setup

1. **Neon PostgreSQL + pgvector**: Create a Neon project, copy both the **pooled** (`DATABASE_URL`) and **direct** (`DATABASE_URL_DIRECT`) connection strings, and enable the vector extension:
   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   ```
   We store `gemini-embedding-2` vectors at **`1,536` dimensions** (`vector(1536)`) so standard pgvector HNSW indexes (`USING hnsw (embedding vector_cosine_ops)`) remain within the 2,000-dimension limit.

2. **Clerk Authentication**: Create a Clerk application, copy the **Publishable Key** to root `.env.local` (`VITE_CLERK_PUBLISHABLE_KEY`), and copy the **Secret Key** to `backend/.env` (`CLERK_SECRET_KEY`). FastAPI verifies RS256 JWTs using `clerk-backend-api`'s `authenticate_request()`.

3. **Cloudflare R2 Object Storage**: Create a private bucket named `nexora-documents`, generate an R2 API Token with Read & Write access, and configure **CORS** on the bucket to allow `PUT`/`GET` from your frontend origins (`http://localhost:3000`, `http://localhost:5173`, and your production domain) with `Content-Type` allowed. Use `signature_version="s3v4"` and `region_name="auto"` in `boto3`.

4. **Google Gemini API**: Use the unified `google-genai` SDK (never legacy `google-generativeai`). Active verified model IDs stored in `.env`:
   - `GEMINI_GENERATION_MODEL`: `gemini-helium` (default text generation, RAG Q&A, summaries, quizzes)
   - `GEMINI_COMPLEX_MODEL`: `gemini-4-neon` (optional paid tier upgrade for deep multi-document comparison)
   - `GEMINI_EMBEDDING_MODEL`: `gemini-embedding-2` (`output_dimensionality=1536`)

## Durable Background Ingestion & Lease Fencing

Phase 8 pairs FastAPI `BackgroundTasks` (for immediate post-commit execution) with a **PostgreSQL-backed recovery sweeper** started inside FastAPI `lifespan`:

- Every confirmed upload atomically inserts a `pending` row in `document_processing_jobs` with `source_sha256`, `max_attempts`, and a partial unique active-job constraint per document.
- The recovery sweeper runs on startup and every `INGESTION_RECOVERY_INTERVAL_SECONDS` (default `30s`) using `SELECT ... FOR UPDATE SKIP LOCKED` to claim pending jobs, due retries (`next_retry_at <= NOW()`), and expired-lease jobs without Redis or Celery.
- Claim transactions always commit and close **before** downloading from R2, parsing files, or calling Gemini Embedding 2.
- Each claimed attempt holds a random `lease_token`, monotonic `lease_generation`, and `lease_expires_at` renewed by a daemon heartbeat thread. If renewal fails, the worker aborts and discards uncommitted results.
- Before replacing chunks and marking a document `indexed`, the commit transaction verifies both lease ownership and that `documents.sha256_checksum == job.source_sha256`.
- Manual retries via `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/retry` preserve prior job history by inserting a new `pending` job record with a fresh retry budget.
- If `GEMINI_API_KEY` is unconfigured, jobs fail honestly with `GEMINI_UNCONFIGURED` (zero partial chunks) and can be retried once credentials are added.
