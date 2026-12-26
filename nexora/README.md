# Nexora

**Your Knowledge. Beyond Limits.**

An AI-powered, multi-tenant, citation-grounded personal and collaborative knowledge management platform built with a **React 19 + Vite + TypeScript** frontend and a **Python 3.12 + FastAPI + Neon PostgreSQL (`pgvector`) + Clerk + Cloudflare R2 + Google Gemini** backend.

---

## Project Status

- **Phases 1–16:** Implemented in workspace (frontend shell, Clerk auth bridge, FastAPI `/api/v1` API, 6 Alembic migrations `20261218_0001`–`20261222_0006`, RBAC & hashed invitations, private Cloudflare R2 presigned uploads, durable ingestion with fenced leases, Gemini Interactions API & `gemini-embedding-2` @ 1,536 dims, Collections CRUD, pre-filtered `pgvector` / FTS / RRF `k=60` hybrid retrieval, citation-grounded Knowledge AI Chat, isolated General AI Chat, Smart Search & tags, Study Tools [summarize / quiz / compare], Knowledge Graph provenance & visualization, and security/consistency hardening).
- **Phase 17 M1–M5:** Implemented in workspace (reliability foundations, durable R2 orphan-deletion outbox, PostgreSQL distributed rate limiting with privacy-preserving HMAC digests, RAG evaluation CLI, non-root Docker images, 2-replica Compose smoke stack, Nginx dynamic DNS reverse proxy, GitHub Actions CI, and operational runbooks).
- **Phase 17 M6 (Final Verification & Release Sign-Off):** **`NOT READY`** — frontend checks (`bun install --frozen-lockfile`, `bun run lint`, `bun run test` 9/9, `bun run build`, `bun audit --audit-level=high`), static boundary/AST checks, and `H3` digest/SHA pinning (`5` Docker image digests + `6` GitHub Action 40-char SHAs) are complete. External Python `3.12` (`ruff`, `alembic`, `pytest`, `pip-audit`), Docker builds/`nginx -t`, Compose 2-replica smoke tests, local `pgvector` checks, staging Neon, and live Clerk/R2/Gemini verification remain **`BLOCKED`**. See [`docs/M6_VERIFICATION_REPORT.md`](docs/M6_VERIFICATION_REPORT.md).

---

## Independent Quick Start

> **Important:** The frontend uses **Bun 1.4.5** and the committed **`bun.lock`** (there is intentionally no `package-lock.json`). Always install with `bun install --frozen-lockfile`.

### 1. Frontend (run from repository root)

```bash
cp .env.example .env.local
bun install --frozen-lockfile
bun run dev        # Dev server on http://localhost:3000
```

Verification commands:

```bash
bun run lint       # TypeScript typecheck (tsc --noEmit)
bun run test       # Vitest unit tests
bun run build      # Production SPA bundle -> dist/
bun audit --audit-level=high
```

### 2. Backend (run from `backend/` — Python 3.12+)

**macOS / Linux:**

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env   # Fill in local/staging values; never commit .env
alembic upgrade head   # Uses DATABASE_URL_DIRECT (head: 20261222_0006)
uvicorn app.main:app --reload --port 8000
```

**Windows PowerShell:**

```powershell
Set-Location backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

Optional numeric overrides (pool sizing, R2 timeouts, per-tier rate limits, webhook max body size) carry safe defaults in `backend/app/core/config.py` and do not need to be duplicated unless tuned. `RAG_MIN_SIMILARITY_SCORE` defaults to `0.35`.

### 3. Containerized 2-Replica Smoke Stack (Docker Compose v2.24+)

```bash
# Configure local-only non-secret/test values in backend/.env first
docker compose --profile local-db up -d local-db
docker compose --profile local-db run --rm backend-1 alembic upgrade head
docker compose --profile local-db up --build -d
docker compose ps
# Reverse proxy listens on http://127.0.0.1:8080 (zero host ports on backends/db)
```

---

## Documentation Index

- [`backend/README.md`](backend/README.md) — Backend setup, migrations, external services, and lease-fenced ingestion
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System architecture, schema, REST `/api/v1` contract, and safeguards
- [`docs/DEPLOYMENT_RUNBOOK.md`](docs/DEPLOYMENT_RUNBOOK.md) — Production deployment, startup guardrails, graceful shutdown, and pinning checklist
- [`docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md`](docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md) — Safe rollback, outbox CLI operations, and dual-key HMAC rotation
- [`docs/M6_VERIFICATION_REPORT.md`](docs/M6_VERIFICATION_REPORT.md) — Latest M6 verification matrix, `H3` pinning evidence, and external-runner runbooks

## Repository Hygiene

- Never commit `.env`, `.env.local`, `backend/.env`, API keys, tokens, or database URLs.
- Exclude `node_modules/`, `dist/`, `.venv/`, `__pycache__/`, caches, and `.aistudio/` when archiving externally.
