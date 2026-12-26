# Phase 17 M6 — Final Verification & Release Sign-Off Plan

This plan defines the exact, execution-oriented sequence for verifying **Nexora** across frontend, backend, containers, CI workflows, two-replica deployment, PostgreSQL distributed rate limiting, ingestion claim-release fencing, and external integrations—targeting the **`READY FOR STAGING`** release gate first. Zero repository files are modified during planning.

---

## User Review & Critical Decisions

> [!IMPORTANT]
> Confirmed decisions from clarification will govern M6 execution. Any blocker requiring dependency/lockfile changes, migration edits, or `rag_min_similarity_score` adjustments requires **separate explicit approval** before editing.

- **Confirmed — Execution split:** Run all available local frontend checks inside this container (`node v22.24.0`, `bun 1.4.5`); execute and document backend Python, Docker, CI, `pgvector`, and external service checks on external runner(s) and staging environments where those runtimes/credentials exist. *(Note: host `nginx` in this container is `1.22.1`, which is too old for upstream `zone` + `server ... resolve`; Nginx config tests must run inside the `1.27-alpine` image.)*
- **Confirmed — Target release gate:** **`READY FOR STAGING`** first. `READY FOR PRODUCTION` remains gated on a subsequent production sign-off pass after staging passes with zero unresolved Critical/High defects.
- **Confirmed — `H3` digest & SHA pinning:** Resolve and pin all 5 base-image top-level manifest `@sha256` digests (recording platform support and verified image reference) and all 6 unique GitHub Actions 40-character commit SHAs via an external runner with registry and GitHub access (never fabricated).
- **Confirmed — PostgreSQL test progression:** Execute `EXPLAIN (ANALYZE, BUFFERS)`, Tier A/B1/B2/C/D load tests, pruning/timeout/fail-closed checks, and concurrent ingestion claim-release fencing on the **local `pgvector` Docker profile first**, then repeat against a **staging Neon branch**.
- **Open approvals required only if triggered during execution:**
  - *Audit vulnerabilities:* Any blocking `pip-audit` or `bun audit --audit-level=high` advisory (upgrade vs documented `<= 30 day` exception).
  - *Cross-image build compatibility (`L5`):* Any minimal Dockerfile adjustment if `oven/bun:1.4.5-alpine` → `node:22-alpine` binary copy or `python:3.12-slim` wheels fail to build.
  - *`L8` dev-dependency split:* Remains deferred unless you authorize a separate dependency-restructuring PR after M6.
  - *Final staging → production promotion:* Separate sign-off after staging matrix is all `PASS`.

---

## 1. Overview & Verification Topology

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ STAGE 1: Local Container (Available Now)                                   │
│   bun 1.4.5 / node v22.24.0                                                │
│   • Frontend: frozen install, lint, unit tests, prod build, high audit     │
│   • Static boundary check: 6 migrations, lockfiles, threshold=0.35         │
│   • Host nginx (1.22.1) CANNOT validate resolve-enabled reverse-proxy conf │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ STAGE 2: External CI / Build Runner (Docker + Python 3.12 + Registry/GH)   │
│   • Backend: pytest (all M1–M5), ruff check/format, Alembic head, audit    │
│   • Registry & GH lookup: pin 5 base-image digests + 6 Action 40-char SHAs │
│   • Docker builds: backend & frontend images, verify Nginx >= 1.27.3       │
│   • Compose config & 2-replica smoke stack with --profile local-db         │
│   • Local pgvector: EXPLAIN, concurrency, Tier A–D load, 503, claim race   │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ STAGE 3: Staging Neon Branch + Live External Integrations                  │
│   • Repeat Alembic forward check, EXPLAIN, Tier A–D load, claim fencing    │
│   • Clerk auth + production startup validation                             │
│   • Cloudflare R2 upload, retry, outbox orphan deletion                    │
│   • Gemini embeddings (gemini-embedding-2) & generation (helium / 4-neon)  │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ STAGE 4: Verification Matrix & Release Gate Decision                       │
│   PASS / FAIL / BLOCKED / NOT APPLICABLE -> READY FOR STAGING | NOT READY  │
└────────────────────────────────────────────────────────────────────────────┘
```

### Strict Project Boundaries Preserved
- **No migration `0007`**; migrations `0001`–`0006` stay intact unless a verified defect makes a change essential and explicitly approved.
- **No `rag_min_similarity_score` change** (remains `0.35`).
- **No new HTTP endpoints**.
- **No silent edits** to `backend/requirements.txt`, `package.json`, or `bun.lock`; never create `package-lock.json`.
- **No secrets in chat, logs, or commits**; all environment variables are listed by name only.
- **Honest reporting & `BLOCKED` classification:** Every check not actually executed in an environment, every **skipped integration test** (e.g., `@pytest.mark.skipif(...)` when `TEST_DATABASE_URL` is unset), and every **unavailable external service** (e.g., missing Clerk, Cloudflare R2, Gemini, or Neon credentials/connectivity) **must be classified as `BLOCKED` — never `PASS` and never silently omitted as `NOT APPLICABLE`**.

---

## 2. Ordered M6 Execution Sequence & Exact Commands

### Area 1 — Backend Verification *(External Python 3.12 / CI Runner)*
**Prerequisites:** Python 3.12 virtualenv with `backend/requirements.txt` installed plus CI-only `pip-audit`.

```bash
cd backend
python -m pip install -r requirements.txt && pip install pip-audit
ruff check .
ruff format --check .
python -c "import sys; from alembic.config import Config; from alembic.script import ScriptDirectory; heads = ScriptDirectory.from_config(Config('alembic.ini')).get_heads(); print(heads); sys.exit(0 if len(heads) == 1 and heads[0] == '20261222_0006' else 1)"
pytest -rs
pytest tests/test_phase17_m5_packaging.py tests/test_phase17_m2_outbox.py tests/test_phase17_m3_rate_limiting.py tests/test_phase17_m4_rag_eval.py -v -rs
pip-audit -r requirements.txt --strict
```

**Expected evidence:** Zero Ruff lint/format errors; single Alembic head `['20261222_0006']`; full `pytest` suite reports exact `passed`, `skipped`, `failed`, and `error` counts (confirming M5 third-review tests including SQLAlchemy 2.0 `stmt.compile()` assertions on `LEASE_EXPIRES_AT IS NOT NULL` and `FOR UPDATE`, `thread_stop_event` lifespan fakes, canonical `workspace -> document -> job` lock-order test, and rollback test); zero unignored `pip-audit` advisories. **Any test reported as `skipped` (including `test_live_postgres_multiconnection_rate_limit_concurrency` when `TEST_DATABASE_URL` is unset) must be logged as `BLOCKED` with its skip reason in the M6 matrix — never counted as `PASS`.** *(If any genuine failure appears, fix root cause without weakening tests and re-run.)*

---

### Area 2 — Frontend Verification *(Executable in This Container)*
**Prerequisites:** `bun 1.4.5` and `node v22.24.0` (verified present here).

```bash
bun install --frozen-lockfile
bun run lint
bun run test
bun run build
bun audit --audit-level=high
```

**Expected evidence:** Frozen install succeeds with zero diff to `package.json` or `bun.lock`; `tsc --noEmit` exits `0`; `vitest run` passes; `vite build` produces `dist/`; zero unignored `high`/`critical` advisories from `bun audit`. *(If audit flags an issue requiring version changes, stop and request explicit approval before modifying `package.json` or `bun.lock`.)*

---

### Area 3 — Container Builds, `H3` Pinning & CI Workflow Verification *(External Docker + Registry Runner)*
**Prerequisites:** Docker Engine + Buildx, registry read access, GitHub access for resolving tag→SHA mappings.

1. **Resolve immutable base-image top-level manifest digests (`H3`):**
   ```bash
   docker buildx imagetools inspect python:3.12-slim
   docker buildx imagetools inspect oven/bun:1.4.5-alpine
   docker buildx imagetools inspect node:22-alpine
   docker buildx imagetools inspect nginxinc/nginx-unprivileged:1.27-alpine
   docker buildx imagetools inspect pgvector/pgvector:pg16
   ```
   Replace all `# VERIFY-DIGEST-BEFORE-MERGE` tags across `backend/Dockerfile` (both `FROM` lines), `Dockerfile.frontend`, and `docker-compose.yml` with `<image>:<tag>@sha256:<64-char-top-level-manifest-digest>`.

   **Required evidence record per base image (all 5 images — never fabricate):**

   | Source Tag | Top-Level Manifest Digest (`sha256:...`) | Supported Platforms (from `imagetools inspect`) | Verified Pinned Image Reference | Target Files & Lines |
   |---|---|---|---|---|
   | `python:3.12-slim` | _TBD (ext runner)_ | _TBD (confirm `linux/amd64` / `linux/arm64`)_ | `python:3.12-slim@sha256:<digest>` | `backend/Dockerfile` (builder & runtime) |
   | `oven/bun:1.4.5-alpine` | _TBD (ext runner)_ | _TBD (confirm target runner archs)_ | `oven/bun:1.4.5-alpine@sha256:<digest>` | `Dockerfile.frontend` |
   | `node:22-alpine` | _TBD (ext runner)_ | _TBD (confirm target runner archs)_ | `node:22-alpine@sha256:<digest>` | `Dockerfile.frontend` |
   | `nginxinc/nginx-unprivileged:1.27-alpine` | _TBD (ext runner)_ | _TBD (confirm target runner archs)_ | `nginxinc/nginx-unprivileged:1.27-alpine@sha256:<digest>` | `Dockerfile.frontend`, `docker-compose.yml` |
   | `pgvector/pgvector:pg16` | _TBD (ext runner)_ | _TBD (confirm target runner archs)_ | `pgvector/pgvector:pg16@sha256:<digest>` | `docker-compose.yml` |

   *(Pin the **top-level multi-arch manifest/index digest**, not a single-arch child manifest digest, so CI and deployment hosts on different architectures remain reproducible; also record the UTC inspection timestamp and `docker buildx version`.)*

2. **Resolve full 40-char commit SHAs for all 6 unique GitHub Actions (`H3`):**
   - `actions/checkout@v4`
   - `actions/setup-python@v5`
   - `actions/setup-node@v4`
   - `oven-sh/setup-bun@v2`
   - `docker/setup-buildx-action@v3`
   - `docker/build-push-action@v6`
   Replace every `# VERIFY-SHA-BEFORE-MERGE` `uses:` line (preserving human-readable `# vX.Y.Z` comments).

3. **Build both production images & check `L5` compatibility:**
   ```bash
   docker build -f backend/Dockerfile -t nexora-backend:m6 ./backend
   docker build -f Dockerfile.frontend --build-arg VITE_API_BASE_URL=/api/v1 -t nexora-frontend:m6 .
   ```
   Verify: Bun binary copied from `oven/bun:1.4.5-alpine` executes cleanly inside `node:22-alpine` (`bun --frozen-lockfile` + `bun run build`); all Python wheels (including `pymupdf`, `psycopg[binary]`, `pgvector`) build/install cleanly on `python:3.12-slim`.

4. **Verify Nginx version (`>= 1.27.3`), config syntax, non-root UIDs, and health probes:**
   ```bash
   docker run --rm --entrypoint id nexora-backend:m6
   docker run --rm --entrypoint id nexora-frontend:m6
   docker run --rm --entrypoint nginx nexora-frontend:m6 -v
   docker run --rm -v "$PWD/deploy/nginx/frontend.conf:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx nexora-frontend:m6 -t
   docker run --rm -v "$PWD/deploy/nginx/reverse-proxy.conf:/etc/nginx/conf.d/default.conf:ro" --entrypoint nginx nexora-frontend:m6 -t
   ```

**Expected evidence:** Non-root UIDs (`10001:10001` backend, `101` frontend); `nginx` version `>= 1.27.3`; both `nginx -t` checks succeed (including `zone` + `server ... resolve`); no secrets baked into image layers (`docker history` check); container healthchecks transition to `healthy`.

---

### Area 4 — Deployment & Two-Replica Smoke Stack *(External Docker Compose v2.24+ Host)*
**Prerequisites:** Validated Compose v2.24+, non-secret local-only values placed in `backend/.env` (never committed).

```bash
docker compose --profile local-db config --quiet
docker compose --profile local-db up -d local-db
docker compose --profile local-db run --rm backend-1 alembic upgrade head
docker compose --profile local-db run --rm backend-1 alembic current
docker compose --profile local-db up --build -d
docker compose ps
```

Verify each behavior:
1. **Replica isolation & host port binding:** Only `reverse-proxy` listens on `127.0.0.1:8080`; `backend-1`, `backend-2`, `frontend`, and `local-db` publish zero host ports.
2. **Environment precedence (`H1`):** Confirm `backend/.env` values propagate into both replicas (`APP_ENV`, `RATE_LIMIT_BACKEND`, `DATABASE_URL`) while topology overrides (`TRUSTED_PROXY_CIDRS=172.28.10.2/32`, `UVICORN_WORKERS=1`, `UVICORN_GRACEFUL_SHUTDOWN_SECONDS=15`) hold.
3. **Proxy headers & trusted-proxy enforcement:** Send requests with spoofed `X-Forwarded-For` from untrusted vs trusted hop; verify `X-Request-ID` propagation and `Host` preservation.
4. **Probe & HTTP `503` non-retry behavior (`H2`):**
   ```bash
   curl -fsS http://127.0.0.1:8080/healthz
   curl -fsSI http://127.0.0.1:8080/
   curl -i http://127.0.0.1:8080/api/v1/health
   curl -i http://127.0.0.1:8080/api/v1/health/live
   curl -i http://127.0.0.1:8080/api/v1/health/ready
   ```
   Confirm `/api/v1/health`, `/api/v1/health/live`, and `/api/v1/health/ready` hit only **one** replica per request (never retried on `503`), and confirm simulated rate-limit DB fail-closed `503` responses on `/api/*` are **not** retried across replicas (check access logs on both `nexora-backend-1` and `nexora-backend-2`).
5. **Replica failure, IP change, and recovery:**
   - Run `docker compose restart backend-1`, confirm requests continue succeeding via `backend-2`, and confirm Nginx dynamic DNS rediscovers `backend-1`'s new IP and resumes dual-replica balancing once healthy.
6. **Graceful shutdown (`SIGTERM`):**
   - Run `docker compose stop backend-1` and inspect logs + elapsed time (`< 35s`): Uvicorn drains HTTP (`<= 15s`), sweepers stop via `thread_stop_event` + `stop_event` (`<= 10s`), `dispose_engine_if_idle(shutting_down=True)` logs clean shutdown (or deferred warning if a blocking worker remains active).

---

### Area 5 — PostgreSQL & Distributed Rate Limiting *(Local `pgvector` First, Then Staging Neon Branch)*
**Prerequisites:** Migrated `local-db` (revision `20261222_0006`), then dedicated **staging Neon branch** with `DATABASE_URL` / `DATABASE_URL_DIRECT` exported outside chat.

1. **HMAC lookup query plan & `psycopg3` parameter-binding verification:**
   The actual runtime lookup query in `backend/app/core/rate_limiter_pg.py` (lines 472–489, targeting `CHAR(64)` column `key_hmac` and index `ix_rl_key_hits_lookup` on `(tier, key_scope, key_hmac, admitted_at DESC)`) is:
   ```sql
   SELECT COUNT(*), MIN(admitted_at)
   FROM rate_limit_key_hits
   WHERE tier = :tier
     AND key_scope = :scope
     AND key_hmac = ANY(CAST(:key_hmacs AS char(64)[]))
     AND admitted_at > :cutoff
   ```
   **Verified differences between literal diagnostic SQL and runtime SQLAlchemy + `psycopg3` execution (must be accounted for before execution):**

   | Aspect | Literal Diagnostic SQL (`psql`) | Actual Runtime (`rate_limiter_pg.py` + `psycopg[binary]`) | Why It Matters |
   |---|---|---|---|
   | `key_hmacs` parameter | Inline `ARRAY['...','...']` literal | Single bound Python `list[str]` via `CAST(:key_hmacs AS char(64)[])` (`len=1` steady-state; `len=2` during HMAC rotation overlap) | Inline arrays allow constant-folding and skip `psycopg3` array encoding validation |
   | `tier` / `scope` predicates | Inline string literals (`'B1'`, `'user'`) | Bound string parameters `:tier`, `:scope` (`varchar(16)`) | Generic vs custom plan selection can differ under parameterized execution |
   | `cutoff` timestamp | SQL `now() - interval '300 seconds'` | Bound timezone-aware UTC Python `datetime` (`clock_timestamp() - timedelta(seconds=window_seconds)`) | Each tier has its own `window_seconds`; transaction `now()` also differs from `clock_timestamp()` |
   | Driver / prepare path | Raw `psql` parse | SQLAlchemy 2.0 `text()` + `psycopg3` parameter serialization (and potential server-side prepared statements) | Only SQLAlchemy + `psycopg3` proves `list[str]` binds cleanly into `char(64)[]` without cast/type errors |

   **Execution procedure (run with 10k–50k seeded rows across tiers and keys):**
   - *(a) Primary runtime-faithful check via Python / SQLAlchemy + `psycopg3`:* Run `EXPLAIN (ANALYZE, BUFFERS)` prefixed onto the exact parameterized `text(...)` statement with bound `tier`, `scope`, timezone-aware `cutoff`, and **both** a 1-element `key_hmacs` list (steady-state) and a 2-element `key_hmacs` list (dual-key HMAC rotation overlap). Also check generic-plan behavior (`SET LOCAL plan_cache_mode = force_generic_plan` vs `force_custom_plan`).
   - *(b) Secondary SQL check:* Also run `EXPLAIN (ANALYZE, BUFFERS)` on the `global_count` query (`rate_limit_admissions` / `ix_rl_admissions_tier_admitted`) and the `COUNT(DISTINCT key_hmac)` active-keys query (`rate_limit_key_hits` / `ix_rl_key_hits_active_keys`) triggered when `key_count == 0`.
   - Record whether PostgreSQL selects `ix_rl_key_hits_lookup`, buffer hits/reads, execution time (ms), and any sequential-scan reason at low cardinality. *(Note: a standalone `psql` run with inline literals is diagnostic only and does **not** substitute for the `psycopg3` parameterized check.)*
2. **Multi-connection & two-replica concurrency:**
   - **Verified existing test:** `test_live_postgres_multiconnection_rate_limit_concurrency` **exists** in `backend/tests/test_phase17_m3_rate_limiting.py` (lines 743–780), gated by `@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), ...)`.
     - Run it explicitly with `TEST_DATABASE_URL` pointing at a migrated database (`20261222_0006`):
       ```bash
       cd backend && pytest tests/test_phase17_m3_rate_limiting.py -k test_live_postgres_multiconnection_rate_limit_concurrency -v -rs
       ```
     - If `TEST_DATABASE_URL` is unset or the test is skipped, record it as **`BLOCKED`**, never `PASS`.
   - **Verified scope gap of that existing unit test:** It runs in a **single Python process** (`ThreadPoolExecutor(max_workers=6)`, single `create_engine(..., pool_size=8, max_overflow=4)`), submits 12 concurrent Tier B1 requests for one `(uid, ip)` pair against caps `(user=5, ip=5, global=5)`, and asserts `adm_count >= 5` globally across `tier = 'B1'` (not isolated per test run if prior rows remain). It does **not** by itself verify multi-replica behavior, dual-key HMAC overlap, advisory-lock timeouts, or pruning—cover those separately below:
   - Drive concurrent bursts across **both** `backend-1` and `backend-2` sharing one DB and matching `RATE_LIMIT_HMAC_SECRET` / `RATE_LIMIT_HMAC_KEY_VERSION`; verify exact global/per-key cap enforcement with HTTP `429`, `Retry-After`, and `X-RateLimit-*` headers.
3. **Tier A / B1 / B2 / C / D latency, throughput & lock waits:**
   - Benchmark bounded concurrent load per tier (`A`, `B1`, `B2`, `C`, `D`), capturing p50/p95/p99 latency, throughput (req/s), rejected count, and `pg_stat_activity` / `pg_locks` advisory-lock wait observations.
4. **Pruning, timeouts, connection failure & fail-closed HTTP `503`:**
   - Seed expired rows and confirm bounded opportunistic pruning (`rate_limit_prune_batch_size`, interval `rate_limit_prune_interval_seconds`) deletes expired admissions and cascades to `rate_limit_key_hits`.
   - Hold the tier advisory lock beyond `RATE_LIMIT_DB_LOCK_TIMEOUT_MS` and verify clean fail-closed HTTP `503` (never silently allowing or leaking stack traces, and never retried by Nginx).
   - Drop/pause DB connectivity and verify fail-closed HTTP `503` + clean recovery upon reconnect.
5. **Dual-key HMAC rotation smoke test:**
   - Validate overlap deploy (`RATE_LIMIT_HMAC_SECRET_PREVIOUS`, `RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT`, `RATE_LIMIT_HMAC_KEY_VERSION >= 2`) and cleanup deploy per runbook.
6. **Concurrent ingestion claim-release fencing:**
   - Execute real PostgreSQL concurrency test racing:
     1. `_release_unexecuted_claims()` (canonical `workspace -> document -> job` lock order) against concurrent document deletion (`ON DELETE CASCADE`) — confirm zero AB/BA deadlock.
     2. `_release_unexecuted_claims()` against `_finalize_indexed_fenced()` — confirm indexed jobs/docs are never reverted.
     3. Cooperative stop releasing a claim on its final retry attempt (`attempt_count = max_attempts - 1`) — confirm rollback restores retry budget and next replica claims and executes normally.
     4. Stale worker attempting release after another replica stole the lease — confirm rejected release, zero mutation, and monotonic `lease_generation`.
7. **Repeat Steps 1–6 on staging Neon branch** (including pooled `DATABASE_URL` vs unpooled `DATABASE_URL_DIRECT` for `alembic current`/`upgrade head`, verifying `replicas × workers × (db_pool_size + db_max_overflow)` stays within Neon connection limits).

---

### Area 6 — External Integrations *(Staging Credentials Required; Unavailable = `BLOCKED`, Never `PASS`)*

> [!WARNING]
> **Verified `/api/v1/health/ready` limitation (`backend/app/services/health_service.py:46–66`, `backend/app/core/config.py:412–438`):**
> `/api/v1/health/ready` executes a **live `SELECT 1` check ONLY for PostgreSQL** (`check_database_connection()`). For **Clerk (`clerk_auth`)**, **Cloudflare R2 (`cloudflare_r2`)**, and **Google Gemini (`gemini_api`)**, it checks **non-placeholder environment-variable presence flags only** (`is_clerk_configured`, `is_r2_configured`, `is_gemini_configured`).
> An HTTP `200` (`status: "ready"`) from `/api/v1/health/ready` does **NOT** verify live Clerk, Cloudflare R2, or Gemini reachability, credential validity, bucket permissions, or model availability. **Do NOT add new HTTP endpoints**; verify each external service with separate integration checks below.

1. **Readiness endpoint contract check (`/api/v1/health/ready`):**
   - Verify HTTP `503` (`status: "degraded"`) when PostgreSQL is unreachable or any integration env var is missing/placeholder, and HTTP `200` (`status: "ready"`) when PostgreSQL answers `SELECT 1` and Clerk/R2/Gemini env vars pass presence checks. Treat this as a **config + DB check only**.
2. **Clerk authentication, reachability & production startup guardrails (separate check):**
   - Verify `APP_ENV=production` rejects missing/HTTP/localhost/placeholder `CLERK_ISSUER`, `CLERK_AUTHORIZED_PARTIES`, and `CORS_ORIGINS` without leaking secrets; accepts valid HTTPS staging/prod values.
   - Verify real Clerk JWKS/JWT verification against an authenticated API route (confirm valid token succeeds, invalid/expired token returns `401`), plus Svix webhook signature verification if `CLERK_WEBHOOK_SIGNING_SECRET` is configured.
3. **Cloudflare R2 live storage, retries & durable outbox orphan deletion (separate check):**
   - Execute real presigned upload init, upload, checksum verification, download, and deletion against the staging R2 bucket (proving network reachability, auth, and bucket permissions beyond `is_r2_configured`).
   - Verify simulated transient failure schedules retry with exponential backoff; confirm `python -m app.cli.outbox inspect --limit 50 --json` emits only safe fields (never raw `object_key`) and `requeue` / `acknowledge` work strictly on `failed_terminal` rows.
4. **Google Gemini live embeddings & generation (separate check):**
   - Execute a live `gemini-embedding-2` call and verify returned vector length matches `EMBEDDING_DIMENSIONS` (`1536`) and pgvector column schema.
   - Execute a live generation request using configured active models (`gemini-helium` / `gemini-4-neon`; confirm deprecated models are rejected).
5. **Unavailable service rule:** If Neon, Clerk, Cloudflare R2, or Gemini credentials/network access are unavailable, mark that integration's verification row(s) explicitly as **`BLOCKED`** (never `PASS`, never `NOT APPLICABLE`), with owner and unblock requirement.

---

## 3. Required Environment Variables *(Names Only — Never Share Values in Chat)*

| Group | Variable Names |
|---|---|
| **App & Origin Guardrails** | `APP_ENV`, `APP_NAME`, `API_V1_PREFIX`, `CORS_ORIGINS`, `LOG_LEVEL`, `MAX_UPLOAD_SIZE_MB` |
| **PostgreSQL / Neon** | `DATABASE_URL`, `DATABASE_URL_DIRECT`, `TEST_DATABASE_URL`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_SECONDS`, `LOCAL_POSTGRES_USER`, `LOCAL_POSTGRES_PASSWORD`, `LOCAL_POSTGRES_DB` |
| **Reverse Proxy & Workers** | `TRUSTED_PROXY_CIDRS`, `TRUSTED_PROXY_MAX_XFF_HOPS`, `TRUSTED_PROXY_MAX_XFF_BYTES`, `UVICORN_WORKERS`, `UVICORN_GRACEFUL_SHUTDOWN_SECONDS` |
| **Rate Limiting & HMAC** | `RATE_LIMIT_ENABLED`, `RATE_LIMIT_BACKEND`, `RATE_LIMIT_HMAC_SECRET`, `RATE_LIMIT_HMAC_KEY_VERSION`, `RATE_LIMIT_HMAC_SECRET_PREVIOUS`, `RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT`, `RATE_LIMIT_DB_LOCK_TIMEOUT_MS`, `RATE_LIMIT_DB_STATEMENT_TIMEOUT_MS`, `RATE_LIMIT_PRUNE_INTERVAL_SECONDS`, `RATE_LIMIT_PRUNE_BATCH_SIZE` |
| **Clerk** | `CLERK_SECRET_KEY`, `CLERK_WEBHOOK_SIGNING_SECRET`, `CLERK_AUTHORIZED_PARTIES`, `CLERK_ISSUER`, `CLERK_AUDIENCE`, `CLERK_JWT_KEY` |
| **Cloudflare R2 & Outbox** | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_OUTBOX_ENABLED` |
| **Google Gemini** | `GEMINI_API_KEY`, `GEMINI_GENERATION_MODEL`, `GEMINI_COMPLEX_MODEL`, `GEMINI_EMBEDDING_MODEL`, `EMBEDDING_DIMENSIONS` |
| **RAG Threshold (Locked)** | `RAG_MIN_SIMILARITY_SCORE` *(keep `0.35`)* |
| **Frontend Build Args (Public)** | `VITE_API_BASE_URL`, `VITE_CLERK_PUBLISHABLE_KEY` |

---

## 4. Final Verification Matrix Template & Release Verdict Rules

During M6 execution, every row below will be populated with actual command output (no assumptions). **Any skipped integration test or unavailable external service must be marked `BLOCKED`, never `PASS`.**

| Check | Exact Command or Procedure | Result (`PASS`/`FAIL`/`BLOCKED`/`NOT APPLICABLE`) | Evidence | Remediation Required |
|---|---|---|---|---|
| Backend Ruff lint & format | `ruff check . && ruff format --check .` | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Alembic single head (`20261222_0006`) | `ScriptDirectory.get_heads()` + `alembic current` | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Full backend `pytest` (unit + non-live M1–M5) | `pytest -rs` (report `passed`/`skipped`/`failed`) | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Live PG pytest (`test_live_postgres_multiconnection_...`) | `TEST_DATABASE_URL=... pytest ... -k test_live_postgres_... -v -rs` *(skipped = `BLOCKED`)* | _TBD (DB)_ | _TBD_ | _TBD_ |
| Backend `pip-audit` (blocking) | `pip-audit -r requirements.txt --strict` | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Frontend frozen install | `bun install --frozen-lockfile` | _TBD (local)_ | _TBD_ | _TBD_ |
| Frontend lint / test / build | `bun run lint && bun run test && bun run build` | _TBD (local)_ | _TBD_ | _TBD_ |
| Frontend audit (blocking high) | `bun audit --audit-level=high` | _TBD (local)_ | _TBD_ | _TBD_ |
| `H3` base-image digest pinning | `imagetools inspect` (5 images: top-level manifest digest, platforms, verified ref) | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| `H3` GitHub Action SHA pinning | Resolve 6 unique `uses:` tags to 40-char SHAs | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Docker builds & `L5` compat | `docker build` backend + frontend | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Nginx `>= 1.27.3` & `nginx -t` | Inside `nginxinc/nginx-unprivileged` container | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Non-root UIDs & healthchecks | `docker run --entrypoint id` + `docker compose ps` | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Compose config & 2-replica isolation | `docker compose --profile local-db config --quiet` + port check | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Env precedence & proxy headers | Spoofed XFF + `backend/.env` check | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| Replica failover & graceful shutdown | `restart backend-1` + `stop backend-1` timing | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| HTTP `503` non-retry behavior | Probe `/api/v1/health`, `/live`, `/ready`, `/api/*` | _TBD (ext runner)_ | _TBD_ | _TBD_ |
| `EXPLAIN (ANALYZE, BUFFERS)` + `psycopg3` `char(64)[]` | Parameterized SQLAlchemy/`psycopg3` (1-key & 2-key + `plan_cache_mode`); local `pgvector` then Neon | _TBD (DB)_ | _TBD_ | _TBD_ |
| Multi-replica concurrency & Tier A–D load | Concurrent burst harness across `backend-1` + `backend-2` | _TBD (DB)_ | _TBD_ | _TBD_ |
| Pruning, timeouts, fail-closed `503` | Advisory lock hold + DB disconnect test | _TBD (DB)_ | _TBD_ | _TBD_ |
| Dual-key HMAC rotation overlap | Overlap + cleanup deploy check | _TBD (DB)_ | _TBD_ | _TBD_ |
| Ingestion claim-release fencing race | Release vs delete vs finalize vs steal | _TBD (DB)_ | _TBD_ | _TBD_ |
| `/api/v1/health/ready` contract (DB + flags only) | Verify `503` degraded vs `200` ready (does NOT probe Clerk/R2/Gemini) | _TBD (staging)_ | _TBD_ | _TBD_ |
| Clerk live auth & prod startup guardrails | Invalid/HTTPS configs + live JWT/webhook verification *(unavailable = `BLOCKED`)* | _TBD (staging)_ | _TBD_ | _TBD_ |
| Cloudflare R2 live upload, retry, outbox | Live bucket upload/checksum/delete + `app.cli.outbox inspect` *(unavailable = `BLOCKED`)* | _TBD (staging)_ | _TBD_ | _TBD_ |
| Gemini live embeddings & generation | Live `gemini-embedding-2` (1536-d) + active gen models *(unavailable = `BLOCKED`)* | _TBD (staging)_ | _TBD_ | _TBD_ |

### Release Verdict Criteria
- **`PASS` qualification rule:** A row may be marked `PASS` only when actually executed with zero failures and zero skipped assertions in its scope. Any skipped integration test or unavailable external service **must** be marked **`BLOCKED`**, never `PASS`.
- **`READY FOR STAGING`:** All local frontend checks, backend `pytest`/`ruff`/Alembic/`pip-audit`, Docker builds, `H3` digest/SHA pinning (including recorded top-level manifest digests, platform support, and verified refs), Compose 2-replica smoke tests, and local `pgvector` checks (including live `TEST_DATABASE_URL` test and parameterized `psycopg3` `EXPLAIN`) are **`PASS`**. Staging-only live integration rows (Neon branch, Clerk, R2, Gemini) that have not yet run are explicitly tracked as **`BLOCKED`** for the staging verification pass.
- **`READY FOR PRODUCTION`:** *Deferred until after staging gate* — requires every single row above (including staging Neon + live Clerk + live R2 + live Gemini, with **zero `BLOCKED` skipped integration tests or unavailable services**) to be **`PASS`** with zero unresolved Critical/High defects and completed go/no-go sign-off.
- **`NOT READY`:** Any **`FAIL`** in a critical check or any **`BLOCKED`** check required for the target gate.
