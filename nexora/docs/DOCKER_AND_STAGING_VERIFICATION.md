# NEXORA — Authenticated Docker & External Staging Verification Procedure

> **Status:** Procedures prepared for execution on an authenticated Docker / staging runner. **None of the commands below have been marked `PASS` until actually executed with redacted output recorded.**  
> **Security rule:** Never paste, commit, or log real passwords, API keys, JWTs, webhook signing secrets, or raw R2 `object_key` values.

---

## Part A — Authenticated Docker Runner Verification Procedure

Use this procedure on a host with authenticated Docker Hub access (or inside GitHub Actions CI) to unblock the checks that hit anonymous Docker Hub `429 Too Many Requests` on the audit VM.

### 0. Prerequisites
- Docker Engine + Buildx + Docker Compose `>= v2.24` (required for `env_file.required: false`).
- Authenticate with Docker Hub (or pull via an authenticated mirror/CI runner):
  ```bash
  docker login
  docker buildx version
  docker compose version
  ```
- Generate a local-only test `backend/.env` (never commit it):
  ```bash
  cp backend/.env.example backend/.env
  # Generate a local-only 32+ byte HMAC secret and set:
  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
  # In backend/.env:
  #   APP_ENV=staging
  #   RATE_LIMIT_BACKEND=postgres
  #   RATE_LIMIT_HMAC_SECRET=<generated-local-only-secret>
  #   DATABASE_URL=postgresql+psycopg://nexora:nexora-local-dev-only@local-db:5432/nexora
  ```

### 1. Docker Image Digest Verification (`H3`)
Verify every pinned top-level multi-arch OCI index digest resolves live and matches the repository files:
```bash
docker buildx imagetools inspect python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
docker buildx imagetools inspect oven/bun:1.4.5-alpine@sha256:da816670775f4c2b4e990b6b1847cf5540dcdc721a42033dd331ce7a88ba6a3b
docker buildx imagetools inspect node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400
docker buildx imagetools inspect nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0
docker buildx imagetools inspect pgvector/pgvector:pg16@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30
```
**Pass criteria:** All 5 manifests resolve cleanly, include `linux/amd64` (and `linux/arm64` if multi-arch required), and match `backend/Dockerfile`, `Dockerfile.frontend`, and `docker-compose.yml`.

### 2. Backend Docker Build (`backend/Dockerfile`)
```bash
docker build -f backend/Dockerfile -t nexora-backend:staging-check ./backend
docker history --no-trunc nexora-backend:staging-check
```
**Pass criteria:** Build exits `0`; all Python wheels (`pymupdf`, `psycopg[binary]`, `pgvector`, `lxml`, `pillow`) install cleanly in `/opt/venv`; zero `.env` files, keys, or build secrets appear in image layers (`docker history` + `docker run --rm --entrypoint ls nexora-backend:staging-check -la /app`).

### 3. Frontend Docker Build (`Dockerfile.frontend`)
```bash
docker build -f Dockerfile.frontend \
  --build-arg VITE_API_BASE_URL=/api/v1 \
  -t nexora-frontend:staging-check .
docker history --no-trunc nexora-frontend:staging-check
```
**Pass criteria:** Build exits `0`; Bun `1.4.5` binary copied from `oven/bun:1.4.5-alpine` runs cleanly on `node:22-alpine` (`L5`); `bun install --frozen-lockfile` and `bun run build` succeed; zero server secrets (`CLERK_SECRET*`, `GEMINI_API_KEY`, `DATABASE_URL`, `RATE_LIMIT_HMAC_SECRET`, `R2_SECRET*`) exist in image history or `/usr/share/nginx/html`.

### 4. Non-Root Container Execution
```bash
docker run --rm --entrypoint id nexora-backend:staging-check
docker run --rm --entrypoint id nexora-frontend:staging-check
```
**Pass criteria:** Backend reports `uid=10001(nexora) gid=10001(nexora)`; frontend reports `uid=101(nginx) gid=101(nginx)`.

### 5. Nginx Version & Configuration Validation (`>= 1.27.3`)
```bash
docker run --rm --entrypoint nginx nexora-frontend:staging-check -v
docker run --rm \
  -v "$PWD/deploy/nginx/frontend.conf:/etc/nginx/conf.d/default.conf:ro" \
  --entrypoint nginx nexora-frontend:staging-check -t
docker run --rm \
  -v "$PWD/deploy/nginx/reverse-proxy.conf:/etc/nginx/conf.d/default.conf:ro" \
  --entrypoint nginx nexora-frontend:staging-check -t
```
**Pass criteria:** Nginx version is `>= 1.27.3` (expected `1.27.5`), and both configs report `syntax is ok` and `test is successful` (including `zone` + `server ... resolve` in `reverse-proxy.conf`).  
*Note:* Before production rollout, uncomment and customize the `Content-Security-Policy` directive in `deploy/nginx/frontend.conf` (and repeat it inside `location = /index.html` and `location /assets/`).

### 6. Docker Compose Multi-Replica Smoke Stack (`--profile local-db`)
```bash
docker compose config --quiet
docker compose --profile local-db up -d local-db
docker compose --profile local-db run --rm backend-1 alembic upgrade head
docker compose --profile local-db up --build -d
docker compose ps
```
Verify port isolation & health checks:
```bash
docker compose port reverse-proxy 8080   # expect 127.0.0.1:8080
# Confirm ZERO host ports published on backend-1, backend-2, frontend, local-db:
for s in backend-1 backend-2 frontend local-db; do
  docker compose port "$s" 8000 2>/dev/null || echo "$s: no host port (OK)"
done
curl -fsS http://127.0.0.1:8080/healthz
curl -fsSI http://127.0.0.1:8080/
curl -fsS http://127.0.0.1:8080/api/v1/health/live
curl -i http://127.0.0.1:8080/api/v1/health/ready
```
**Pass criteria:** All 5 services reach `healthy` in `docker compose ps`; `/healthz`, `/`, and `/api/v1/health/live` return `200`; `/api/v1/health/ready` returns `503 degraded` (when Clerk/R2/Gemini are unset in local smoke test) hitting **one** replica only (zero proxy retry on `503`). Repeat `/api/v1/health/live` 10× and verify access logs appear on **both** `nexora-backend-1` and `nexora-backend-2`.

### 7. Reverse-Proxy XFF Spoofing Check
Send a request to `http://127.0.0.1:8080/api/v1/health/live` with a spoofed `X-Forwarded-For: 203.0.113.99` header and verify logs/behavior confirm `reverse-proxy` (`172.28.10.2/32`) appends the real peer IP rather than trusting arbitrary untrusted hops. For Tier B2 webhook rate-limit testing, burst with rotating fake `X-Forwarded-For` values from an unconfigured peer and verify the same bucket still enforces `429`.

### 8. Graceful Shutdown & Restart Behavior (`< 35s`)
```bash
docker compose restart backend-1
# Confirm traffic continues succeeding via backend-2, then backend-1 returns healthy
# and resumes receiving traffic once DNS refreshes (valid=10s).
time docker compose stop backend-1
docker compose logs --tail=30 backend-1
docker compose --profile local-db down -v   # clean up local smoke stack
```
**Pass criteria:** `docker compose stop backend-1` completes cleanly in `< 35s` (budget: `15s` Uvicorn drain + `10s` sweeper drain + `10s` margin); logs confirm `Shutdown complete for Nexora API` (no `SIGKILL` / exit `137`).

---

## Part B — Secure External Staging Verification Checklist

Run against an isolated **staging** environment only (never production credentials or production customer data). Record `PASS` / `FAIL` / `BLOCKED` plus **redacted** evidence only.

### 1. Neon PostgreSQL (Staging Branch)
- [ ] Confirm dedicated staging branch created and backup/restore-point ID recorded.
- [ ] Verify `pgvector` extension enabled (`SELECT extversion FROM pg_extension WHERE extname='vector';`).
- [ ] Run `alembic current` and `alembic upgrade head` via **`DATABASE_URL_DIRECT`** (unpooled); confirm revision `20261222_0006 (head)`.
- [ ] Verify runtime connects via pooled **`DATABASE_URL`** (`sslmode=require`).
- [ ] Confirm connection-pool budget fits Neon / PgBouncer ceiling: `replicas × UVICORN_WORKERS × (DB_POOL_SIZE + DB_MAX_OVERFLOW)`.
- [ ] Confirm `rate_limit_tier_state` contains `['A', 'B1', 'B2', 'C', 'D']` and repeat `EXPLAIN (ANALYZE, BUFFERS)` for `rate_limiter_pg.py:472-489` (`1`-key & `2`-key `key_hmacs`) + `test_live_postgres_multiconnection_rate_limit_concurrency`.

### 2. Clerk Authentication & Svix Webhooks
- [ ] Confirm `CLERK_SECRET_KEY`, `CLERK_WEBHOOK_SIGNING_SECRET`, `CLERK_ISSUER` (HTTPS, non-localhost), and `CLERK_AUTHORIZED_PARTIES` (exact HTTPS staging origins) are stored in the staging secret manager (never committed or passed to frontend).
- [ ] Confirm frontend built **only** with `VITE_CLERK_PUBLISHABLE_KEY` and `VITE_API_BASE_URL`.
- [ ] Verify unauthenticated `GET /api/v1/users/me` returns `401`.
- [ ] Verify malformed / expired / wrong-`azp` / wrong-`iss` JWT returns `401`.
- [ ] Verify valid staging Clerk session JWT returns `200` on `GET /api/v1/users/me`.
- [ ] Verify invalid Svix signature on `POST /api/v1/webhooks/clerk` returns `401`, oversized payload (`> CLERK_WEBHOOK_MAX_BODY_BYTES`) returns `413`, and replaying the same valid `svix-id` is idempotent (deduplicated via `webhook_events`).
- [ ] Confirm `APP_ENV=production` startup guardrail rejects HTTP/localhost origins, placeholder `CLERK_ISSUER`, weak HMAC secret, wildcard `TRUSTED_PROXY_CIDRS`, and `RATE_LIMIT_BACKEND=memory` using a dry-run container/process (without real secrets).

### 3. Cloudflare R2 (Private Bucket)
- [ ] Confirm bucket is **private** (no public access / `r2.dev` enabled) and CORS allows `PUT`/`GET` only from exact staging origins with `Content-Type` allowed.
- [ ] Verify `POST /api/v1/workspaces/{id}/documents/upload-url` returns a short-lived presigned PUT URL (and zero raw `r2_object_key` in API response).
- [ ] Upload a small synthetic TXT/PDF file via the presigned URL (without Clerk `Authorization` header), confirm via `POST .../confirm`, and verify `GET .../download-url` returns a presigned GET URL with attachment headers.
- [ ] Delete the synthetic document and verify object disappears from R2.
- [ ] Run `python -m app.cli.outbox inspect --limit 50 --json` inside backend container/shell; confirm `0` unexpected `failed_terminal` rows and **zero** raw `object_key` strings in JSON output (`object_key_sha256` only).

### 4. Google Gemini API (`google-genai` Unified SDK)
- [ ] Confirm `GEMINI_API_KEY` exists **only** in backend secret store (never in Vite bundle / browser).
- [ ] Confirm configured models are active (`gemini-helium`, `gemini-4-neon`, `gemini-embedding-2`) and deprecated IDs (`gemini-1.5-*`, `gemini-2.0-*`, `gemini-pro`) are rejected by `Settings`.
- [ ] Run `NEXORA_RUN_LIVE_GEMINI_TESTS=1 pytest tests/test_gemini_sdk_contract.py -v -rs`; confirm zero skips/failures.
- [ ] Verify `gemini-embedding-2` returns L2-normalized **`1,536`**-dimension vectors and `GET /api/v1/ai/status` + `OWNER`-only `POST /api/v1/workspaces/{id}/ai/probe` succeed cleanly.
- [ ] Keep `RAG_MIN_SIMILARITY_SCORE=0.35` unchanged unless a completed M4 calibration report justifies adjustment.

### 5. Application Readiness & Health Endpoints
- [ ] `GET /api/v1/health/live` → HTTP `200` (`status="ok"`).
- [ ] `GET /api/v1/health` → HTTP `200` (`database="connected"`).
- [ ] `GET /api/v1/health/ready` → HTTP `200` (`status="ready"`, DB `connected`, Clerk/R2/Gemini `configured`). Note: `/ready` performs live `SELECT 1` for DB + config presence flags only — it does **not** execute live network probes against Clerk, R2, or Gemini.
- [ ] Temporarily verify degraded contract (in isolated staging replica with DB unreachable or unset flag) returns HTTP `503` without stack trace leakage and **zero** reverse-proxy retry amplification.
