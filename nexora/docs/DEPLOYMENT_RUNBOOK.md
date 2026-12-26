# Nexora Deployment & Reverse-Proxy Runbook

Scope: Production and staging deployment procedures for **Nexora** (FastAPI backend + React/Vite SPA on `nginx-unprivileged` + Neon PostgreSQL with `pgvector` + Clerk + Cloudflare R2 + Google Gemini).

> **Security rule:** Never commit, paste, or log real secret values, tokens, private keys, or database passwords in tickets, CI logs, or shell transcripts.

---

## 1. Pre-Deployment Checklist (Secret-Free Verification)

Confirm each item is **present and correctly scoped** in your secret manager before rolling out:

| Variable | Production Requirement | Replicas Must Match? |
|---|---|---|
| `APP_ENV` | `production` | Yes |
| `DATABASE_URL` | Neon PostgreSQL DSN (`sslmode=require`, psycopg driver) | Yes |
| `DATABASE_URL_DIRECT` | Optional unpooled Neon DSN recommended for Alembic migrations when `DATABASE_URL` uses PgBouncer/pooling | Migrations |
| `CLERK_ISSUER` | Required, non-placeholder, valid `https://` URL, non-localhost/loopback | Yes |
| `CLERK_AUTHORIZED_PARTIES` | Non-empty; **every** entry valid non-placeholder `https://` origin, non-localhost/loopback | Yes |
| `CORS_ORIGINS` | Non-empty; **every** entry valid non-placeholder `https://` origin, non-localhost/loopback, no `*` | Yes |
| `RATE_LIMIT_BACKEND` | `postgres` (required for multi-replica enforcement) | Yes |
| `RATE_LIMIT_HMAC_SECRET` | Random secret, `>= 32` bytes (256 bits), non-placeholder | **Strictly identical** |
| `RATE_LIMIT_HMAC_KEY_VERSION` | Positive integer matching active secret generation | **Strictly identical** |
| `TRUSTED_PROXY_CIDRS` | Narrow CIDR(s) of your immediate reverse proxy / ingress LB (never `/0`) | Yes |
| `R2_ACCOUNT_ID`, `R2_BUCKET_NAME`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | Cloudflare R2 account ID, bucket name, access key ID, and secret access key (no `R2_ENDPOINT` setting) | Yes |
| `GEMINI_API_KEY` | Production Gemini API key (backend only, never `VITE_*`) | Yes |
| `RAG_MIN_SIMILARITY_SCORE` | Keep at `0.35` unless a completed M4 calibration review approves change | Yes |
| `VITE_API_BASE_URL` | Public build-time arg only (e.g. `https://api.nexora.example.com/api/v1` or `/api/v1`) | Frontend build |
| `VITE_CLERK_PUBLISHABLE_KEY` | Public Clerk publishable key only (never secret key) | Frontend build |

> **Fail-fast guardrail:** In `app_env == "production"`, FastAPI `lifespan()` calls `validate_production_startup(settings)` before starting sweepers or accepting HTTP traffic. Missing/HTTP/localhost `CLERK_ISSUER`, `CLERK_AUTHORIZED_PARTIES`, or `CORS_ORIGINS`, weak HMAC secrets, or wildcard `/0` proxy CIDRs abort startup with secret-free error messages. `development`, `staging`, and `test` keep localhost HTTP compatibility.

---

## 2. Database Backup & Forward Migration (`0006`)

1. **Create a Neon branch/snapshot backup** (or `pg_dump` before changing any schema):
   - Record the Neon branch/restore-point ID and UTC timestamp in the release ticket.
2. **Verify single Alembic head offline** (in `backend/`):
   ```bash
   python -c "import sys; from alembic.config import Config; from alembic.script import ScriptDirectory; heads = ScriptDirectory.from_config(Config('alembic.ini')).get_heads(); print(heads); sys.exit(0 if len(heads) == 1 else 1)"
   ```
3. **Check current DB revision** and confirm forward path to `20261222_0006` (export `DATABASE_URL_DIRECT` when running migrations against a pooled Neon connection string):
   ```bash
   alembic current
   alembic upgrade head
   alembic current
   ```
4. **Local `pgvector` smoke-stack profile (`--profile local-db`, Docker Compose v2.24+):**
   - Generate a local-only HMAC secret (`python -c "import secrets; print(secrets.token_urlsafe(32))"`) and store it in `./backend/.env` with `APP_ENV=staging`, `RATE_LIMIT_BACKEND=postgres`, and `DATABASE_URL=postgresql+psycopg://nexora:nexora-local-dev-only@local-db:5432/nexora` (never commit real secrets).
   - Start `local-db` and apply migrations **before** starting `backend-1`/`backend-2`:
     ```bash
     docker compose --profile local-db up -d local-db
     docker compose --profile local-db run --rm backend-1 alembic upgrade head
     docker compose --profile local-db up --build
     ```
5. **Do not create ad-hoc schema edits** outside Alembic. Migrations `0001`–`0006` are immutable.

---

## 3. Rolling Deployment Order

1. **Build/verify containers** from pinned digests and exact lockfiles:
   - Backend: `backend/Dockerfile` (`python:3.12-slim`, non-root UID/GID `10001`).
   - Frontend: `Dockerfile.frontend` (Node 22 + Bun `1.4.5` with `bun install --frozen-lockfile` against `bun.lock`, runtime `nginxinc/nginx-unprivileged:1.27-alpine` UID `101`).
2. **Apply forward migration `0006`** before starting new backend replicas (backward-compatible additive tables).
3. **Roll out backend replicas** one at a time, confirming readiness before draining the next replica:
   - Confirm matching `RATE_LIMIT_HMAC_SECRET` and `RATE_LIMIT_HMAC_KEY_VERSION` across **all** replicas.
   - Wait for `/api/v1/health/live` and `/api/v1/health/ready` (HTTP 200) on each new replica.
4. **Roll out frontend image** (`index.html` is served with `Cache-Control: no-cache, must-revalidate`; `/assets/*` uses `immutable` 1-year caching).
5. **Confirm reverse-proxy routing** and remove old replicas only after in-flight requests drain.

---

## 4. `TRUSTED_PROXY_CIDRS` & `X-Forwarded-For` Configuration

### Local 2-Replica Docker Compose Smoke Stack
- `reverse-proxy` has pinned static IP `172.28.10.2` on `proxy_net` (`172.28.10.0/24`) and is the **only** container publishing a host port (`127.0.0.1:8080:8080`).
- `backend-1`, `backend-2`, `frontend`, and optional `local-db` publish **zero** host ports.
- Set `TRUSTED_PROXY_CIDRS="172.28.10.2/32"`.
- Nginx uses `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` and OSS Nginx `>= 1.27.3` dynamic DNS (`resolver 127.0.0.11 valid=10s ipv6=off;`, `zone backend_pool 64k;`, `server ... resolve;`) so container IP changes after restarts never pin traffic to one replica.

### Cloud Load Balancer / Managed Ingress (Production)
- Set `TRUSTED_PROXY_CIDRS` to the **exact egress CIDR(s)** of your cloud load balancer / ingress controller / private VPC subnet hop (for example, your specific `/24` or `/28` LB subnet — **never** `0.0.0.0/0` or `::/0`).
- Ensure your ingress terminates TLS, preserves/appends `X-Forwarded-For`, sets `X-Forwarded-Proto: https`, and forwards `X-Request-ID`.
- Block direct public ingress to backend replica ports (`8000`) at the firewall/security-group level.

### Worker & Database Connection Sizing
Every Uvicorn worker runs its own `lifespan()` hook (spawning both the recovery sweeper and R2 outbox sweeper) and creates its own SQLAlchemy connection pool:

```text
max_db_connections = replicas × workers × (db_pool_size + db_max_overflow)
```

- With default `db_pool_size=5` and `db_max_overflow=5` (`10` max connections per worker):
  - **Production Dockerfile default (`UVICORN_WORKERS=2`) × `2` replicas** = **`4` worker processes** (4 concurrent recovery + 4 outbox sweepers) and up to **`40` concurrent PostgreSQL connections**. Ensure Neon connection limits or PgBouncer pooling accommodate this ceiling.
  - **Local Compose smoke stack (`UVICORN_WORKERS=1`) × `2` replicas** = **`2` worker processes** and up to **`20` concurrent PostgreSQL connections**.
- Keep `client_max_body_size` in `deploy/nginx/reverse-proxy.conf` (`30m` default) `>= MAX_UPLOAD_SIZE_MB` + multipart overhead (raise it if `MAX_UPLOAD_SIZE_MB` exceeds `25`).

---

## 5. Graceful Shutdown Ordering & Timeout Budget

On `SIGTERM`:

| Time | Component | Action |
|---|---|---|
| `T = 0s` | Container runtime / Compose | Sends `SIGTERM` (`stop_grace_period: 35s`). |
| `T = 0–15s` | Uvicorn (`--timeout-graceful-shutdown 15`) | Stops accepting new connections; drains in-flight HTTP requests. |
| `T = 15s` (or earlier) | FastAPI `lifespan()` `finally` | Sets `thread_stop_event.set()` and `stop_event.set()`. |
| `T = 15–25s` | Background sweepers | Awaits recovery & R2 outbox sweepers for up to `10.0s` (`_SHUTDOWN_TASK_TIMEOUT_SECONDS`). Remaining tasks are cancelled and awaited with `suppress(asyncio.CancelledError)`. |
| `T = 25–30s` | SQLAlchemy engine | Calls `dispose_engine_if_idle(shutting_down=True)` to mark shutdown state (preventing engine recreation) and close pooled DB connections cleanly. If a tracked background worker thread remains active after the `10.0s` sweeper drain, disposal is deferred with a warning rather than racing the active thread. |
| `T = 35s` | Container runtime backstop | Worst-case `SIGKILL` deadline (**10s safety margin** past `15s + 10s = 25s`). |

---

## 6. Smoke Checks After Deploy

```bash
# Reverse-proxy liveness (answered directly by reverse-proxy)
curl -fsS http://127.0.0.1:8080/healthz

# Frontend SPA served through reverse-proxy
curl -fsSI http://127.0.0.1:8080/

# Backend liveness through reverse-proxy (no proxy retry on /api/v1/health or /api/v1/health/)
curl -fsS http://127.0.0.1:8080/api/v1/health/live

# Backend readiness (returns HTTP 200 only when DB, Clerk, R2, and Gemini are all
# configured and DB is reachable; returns HTTP 503 during unconfigured local-db tests)
curl -i http://127.0.0.1:8080/api/v1/health/ready
```

Verify both replicas serve requests (repeat requests and inspect container logs for both `nexora-backend-1` and `nexora-backend-2` without exposing tokens or bodies). Restart one replica (`docker compose restart backend-1`) and verify requests continue succeeding and balancing resumes after health recovers.

---

## 7. PostgreSQL Distributed Rate-Limit Go/No-Go Sign-Off

Complete before enabling production traffic:

| Check | Expected Result | Status (`PASS`/`FAIL`) | Owner | Date (UTC) |
|---|---|---|---|---|
| `RATE_LIMIT_BACKEND=postgres` on all replicas | Identical config across replicas | _TBD_ | _TBD_ | _TBD_ |
| `RATE_LIMIT_HMAC_SECRET` & `key_version` parity | Matching SHA-256 fingerprint (do not print secret) | _TBD_ | _TBD_ | _TBD_ |
| Cross-replica shared window test | Burst across `backend-1` + `backend-2` hits HTTP `429` + `Retry-After` at configured limit | _TBD_ | _TBD_ | _TBD_ |
| Spoofed `X-Forwarded-For` ignored from untrusted source | Direct/untrusted hop cannot bypass IP bucket | _TBD_ | _TBD_ | _TBD_ |
| `429` headers exposed via CORS | `Retry-After`, `X-RateLimit-*` present on allowed origin | _TBD_ | _TBD_ | _TBD_ |
| DB unavailable behavior verified | Fails safe per Phase 17 M3 policy without leaking stack traces | _TBD_ | _TBD_ | _TBD_ |

---

## 8. M6 Pre-Merge Pinning Checklist

No base-image digests or GitHub Action commit SHAs were fabricated. Pins were resolved live from `registry-1.docker.io` and `api.github.com` on `2026-12-24T08:42:38Z` and applied in M6 (confirm via Docker builds on CI runner):

- [x] Pin `python:3.12-slim` in `backend/Dockerfile` (`sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`). *(Export note: absent from `nexora_final_zip.zip`; reconstructed and re-verified in Stage 8 — see `NEXORA_EXECUTION_LOG.md`.)*
- [x] Pin `oven/bun:1.4.5-alpine`, `node:22-alpine`, and `nginxinc/nginx-unprivileged:1.27-alpine` in `Dockerfile.frontend` (confirmed `NGINX_VERSION=1.27.5 >= 1.27.3` via OCI config blob).
- [x] Pin `nginxinc/nginx-unprivileged:1.27-alpine` and `pgvector/pgvector:pg16` in `docker-compose.yml`.
- [x] Pin every `uses:` step in `.github/workflows/backend-ci.yml` and `.github/workflows/frontend-ci.yml` to its verified full 40-char commit SHA with exact semver version comment.
- [ ] Execute local 2-replica Docker Compose smoke test (both `--profile local-db` and Neon staging).
